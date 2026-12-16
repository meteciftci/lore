"""The shared note, search, and context API."""

import hashlib
import json
import sqlite3
from collections.abc import Callable, Sequence
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Event, Lock

import yaml

from lore.auth import read_token, token, token_status
from lore.config import Config, load_config, save_panel_config

from .context import build_context, project_for
from .embeddings import Embedder, Embeddings, load_embedder, model_key
from .index import Index
from .panel_files import audit, audit_file, export_markdown
from .privacy import PrivacyError, validate_write
from .records import Record, timestamp, validate_note_fields
from .store import ConflictError, Store


def trash_digest(entries):
    return hashlib.sha256(json.dumps(sorted(entries)).encode()).hexdigest()


class Service:
    def __init__(
        self, config: Config | None = None, *, agent: bool = False, reconcile: bool = True
    ):
        self.config = config or load_config()
        self.store = Store(self.config.data_root)
        self.index = Index(self.store, self.config.state_dir)
        self.agent = agent
        self._session_lock = Lock()
        self.panel_lock = Lock()
        self.on_agent_save = None
        self.on_panel_change = None
        self._unindexed_sessions: dict[str, Path] = {}
        self.index_error: Exception | None = None
        self.embeddings: Embeddings | None = None
        if reconcile:
            self._reconcile()

    def start_embeddings(
        self, factory: Callable[[], Embedder] | None = None, *,
        initial_reconcile: Event | None = None,
    ) -> None:
        if self.config.search_mode == "local" and self.embeddings is None:
            self.embeddings = Embeddings(
                self.index, factory or (lambda: load_embedder(self.config.model_cache_dir)),
                initial_reconcile,
            )
            self.embeddings.start()

    def stop_embeddings(self) -> None:
        if self.embeddings:
            self.embeddings.stop()
            self.embeddings = None

    def search_status(self, *, include_index: bool = True) -> dict:
        worker = self.embeddings
        embedding, model, last_error = worker.snapshot() if worker else ("unavailable", None, None)
        status = {
            "mode": "local" if embedding == "ready" else "basic",
            "embedding": embedding,
        }
        if include_index:
            status["index"] = worker.status(model, last_error) if worker else {
                "provider": None, "model": None, "version": None, "dimension": None,
                "notes_indexed": 0, "queue_length": 0, "last_error": None,
            }
        return status

    def _visible(self, record: Record) -> bool:
        return (
            record.visibility == "normal"
            and record.metadata.get("status") != "superseded"
            and record.path.parts[:2] != ("inbox", "review")
        )

    def _reconcile(self, paths: Sequence[Path] | None = None) -> bool:
        try:
            self.index.reconcile(paths)
        except Exception as error:  # noqa: BLE001
            # A committed Markdown write is successful even if its projection fails.
            self.index_error = error
            return False
        self.index_error = None
        return True

    def _indexed_path(self, note_id: str) -> Path | None:
        try:
            return self.index.path_for_id(note_id)
        except (sqlite3.Error, OSError):
            return None

    def _find(
        self,
        note_id: str,
        *,
        expected_revision: str | None = None,
    ) -> tuple[Record, Path | None]:
        original_path = hint = self._indexed_path(note_id)
        for attempt in range(2):
            if hint is not None:
                try:
                    record = self.store.read(hint, check_secrets=self.agent)
                    if record.id == note_id:
                        if self.agent and not self._visible(record):
                            raise KeyError("Note not found.")
                        return record, original_path
                except PrivacyError:
                    raise KeyError("Note not found.") from None
                except (OSError, ValueError, yaml.YAMLError):
                    pass
            if self.agent and hint is None:
                raise KeyError("Note not found.")
            if attempt == 0:
                self._reconcile()
                hint = self._indexed_path(note_id)

        if self.agent:
            raise KeyError("Note not found.")
        for path in self.store.active_paths():
            if path == hint:
                continue
            try:
                record = self.store.read(path)
            except (OSError, ValueError, yaml.YAMLError):
                continue
            if record.id == note_id:
                return record, original_path
        if expected_revision is not None:
            raise ConflictError("The note no longer exists or changed since it was read.")
        raise KeyError(f"Note ID not found: {note_id}")

    def _notify_agent_save(self, record, *, updated=False):
        if self.agent and self.on_agent_save is not None:
            self.on_agent_save(record, updated=updated)

    def _save_new(self, title: str, type: str, content: str, **fields) -> Record:
        record = self.store.create(title, type, content, **fields)
        self._reconcile([record.path])
        self._notify_agent_save(record)
        return record

    def create_note(self, title: str, type: str = "note", content: str = "", **fields) -> Record:
        session_id = fields.get("session_id")
        if type != "session" or session_id is None:
            return self._save_new(title, type, content, **fields)

        validate_note_fields(title=title, session_id=session_id)
        with self._session_lock:
            paths = self.index.session_paths(session_id)
            # A retry can still find a write whose synchronous projection failed.
            pending = self._unindexed_sessions.get(session_id)
            if pending is not None and pending not in paths:
                paths.insert(0, pending)
            created = False
            for path in paths:
                try:
                    current = self.store.read(path, check_secrets=self.agent)
                except (OSError, ValueError, yaml.YAMLError):
                    continue
                if (
                    self._visible(current)
                    and current.metadata.get("type") == "session"
                    and current.metadata.get("session_id") == session_id
                ):
                    record = self.store.update(
                        current.path,
                        expected_revision=current.revision,
                        title=title,
                        content=content,
                        **fields,
                    )
                    break
            else:
                record = self.store.create(title, type, content, **fields)
                created = True
            if self._reconcile([*paths, record.path]):
                self._unindexed_sessions.pop(session_id, None)
            else:
                self._unindexed_sessions[session_id] = record.path
            if created:
                self._notify_agent_save(record)
            elif record.revision != current.revision:
                self._notify_agent_save(record, updated=True)
            return record

    def read(self, ids: str | Sequence[str]) -> Record | list[Record]:
        if isinstance(ids, str):
            return self._find(ids)[0]
        if not ids:
            raise ValueError("At least one note ID is required.")
        return [self._find(note_id)[0] for note_id in ids]

    def update_note(
        self,
        id: str,
        *,
        expected_revision: str,
        content: str | None = None,
        **fields,
    ) -> Record:
        current, indexed_path = self._find(id, expected_revision=expected_revision)
        if current.revision != expected_revision:
            raise ConflictError("The note changed since it was read.")
        record = self.store.update(
            current.path,
            expected_revision=expected_revision,
            content=content,
            **fields,
        )
        self._reconcile([path for path in (indexed_path, record.path) if path is not None])
        if record.revision != current.revision:
            self._notify_agent_save(record, updated=True)
        return record

    def forget(
        self,
        id: str,
        reason: str | None = None,
        *,
        expected_revision: str | None = None,
    ) -> Record:
        if self.agent and (reason is None or not reason.strip()):
            raise ValueError("A reason is required to forget a note.")
        current, indexed_path = self._find(id, expected_revision=expected_revision)
        trashed = self.store.soft_delete(
            current.path,
            expected_revision=expected_revision or current.revision,
            reason=reason,
        )
        self._reconcile([path for path in (indexed_path, current.path) if path is not None])
        return trashed

    def search(self, query: str = "", **filters) -> list[dict]:
        return self.search_result(query, **filters)["hits"]

    def search_result(self, query: str = "", **filters) -> dict:
        worker = self.embeddings
        state, model, _ = worker.snapshot() if worker else ("unavailable", None, None)

        def semantic() -> tuple[str, bytes]:
            return model_key(model), model.embed([query])[0]

        mode, hits = self.index.search_ranked(
            query, current_only=self.agent, semantic=semantic if state == "ready" else None,
            on_vector_error=worker.record_error if worker else None, **filters,
        )
        return {"mode": mode, "hits": hits}

    def list_recent(self, *, days: int | None = None, **filters) -> list[dict]:
        if days is not None:
            if days < 0:
                raise ValueError("Days cannot be negative.")
            try:
                since = datetime.now(UTC) - timedelta(days=days)
            except OverflowError:
                raise ValueError("Days is out of range.") from None
            filters.setdefault("date_from", timestamp(since))
        return self.search(**filters)

    def list_projects(self) -> list[dict]:
        return self.index.list_projects(current_only=self.agent)

    def get_context(
        self, *, project: str | None = None, cwd: str | None = None, token_budget: int | None = None
    ) -> dict:
        config = self.config
        return build_context(
            self.index, project_for(config, project, cwd),
            config.context_budget if token_budget is None else token_budget,
        )

    @staticmethod
    def panel_area(path):
        if path.parts[0].lower() in {"archive", ".trash"}:
            return path.parts[0].lower()
        return "review" if path.parts[:2] == ("inbox", "review") else "active"

    def panel_record(self, path, note_id, revision, *, read_limit=None):
        self._require_panel()
        if not note_id or not revision:
            raise ValueError("A note ID and revision are required.")
        try:
            record = self.store.read(path, limit=read_limit)
        except FileNotFoundError:
            raise ConflictError("The note no longer exists.") from None
        if record.id != note_id or record.revision != revision:
            raise ConflictError("The note changed since it was read.")
        return record

    def _require_panel(self):
        if self.agent:
            raise PermissionError("This operation requires the panel service.")

    def _panel_reconcile(self, *paths):
        self._reconcile(list(dict.fromkeys(paths)))
        if self.on_panel_change:
            self.on_panel_change(list(dict.fromkeys(paths)))

    def panel_create(self, title, kind, body, **metadata):
        self._require_panel()
        self._check_panel_credentials(title, body, *[str(value) for value in metadata.values()])
        record = self.create_note(title, kind, body, **metadata)
        if self.on_panel_change:
            self.on_panel_change([record.path])
        return record

    def panel_edit(self, path, note_id, revision, body, *, read_limit=None, **metadata):
        record = self.panel_record(path, note_id, revision, read_limit=read_limit)
        self._check_panel_credentials(body, *[str(value) for value in metadata.values()])
        result = self.store.update(
            record.path, expected_revision=revision, edit_dates=True, content=body,
            read_limit=read_limit, **metadata,
        )
        self._panel_reconcile(record.path)
        return result

    def panel_action(self, path, note_id, revision, action, *, destination="", reason=""):
        record = self.panel_record(path, note_id, revision)
        area = self.panel_area(record.path)
        options = {
            "active": {"verify", "unverify", "pin", "unpin", "archive", "trash", "rename", "move"},
            "archive": {"restore", "trash"},
            ".trash": {"restore"},
            "review": {"approve", "archive", "trash", "rename"},
        }
        if action not in options[area]:
            raise ValueError("This action is unavailable in the note's current location.")
        if action in {"verify", "unverify", "pin", "unpin"}:
            fields = (
                {"status": "verified" if action == "verify" else "unverified"}
                if action in {"verify", "unverify"} else {"pinned": action == "pin"}
            )
            result = self.store.update(record.path, expected_revision=revision, **fields)
        elif action == "restore":
            result = self.store.restore(record.path, expected_revision=revision)
        elif action == "trash":
            if not reason.strip() or len(reason) > 1000:
                raise ValueError("A reason is required.")
            self._check_panel_credentials(reason)
            result = self.store.soft_delete(record.path, expected_revision=revision, reason=reason)
        else:
            changes = {} if not record.metadata.get("id") else None
            self._check_panel_credentials(destination)
            if action == "archive":
                target = Path("archive") / record.path
                changes = {"archived_at": timestamp()}
            elif action == "rename":
                name = self.store.relative_path(destination)
                if len(name.parts) != 1:
                    raise ValueError("A file name cannot contain directories.")
                target = record.path.with_name(name.name)
            else:
                folder = self.store.relative_path(destination) if destination else Path(".")
                target = folder / record.path.name
                if self.panel_area(target) != "active":
                    raise ValueError("Expected an active destination.")
                if action == "approve":
                    if not destination:
                        raise ValueError("A review destination is required.")
                    self._check_panel_credentials(record.content)
                    changes = {"status": "verified", "updated": timestamp()}
            result = self.store.move(
                record.path, target, expected_revision=revision, metadata_changes=changes,
            )
        self._panel_reconcile(record.path, result.path)
        return result

    def panel_folder(self, parent, name):
        self._require_panel()
        directory = self.store.relative_path(parent) if parent else Path(".")
        relative = self.store.relative_path(name)
        if len(relative.parts) != 1 or self.panel_area(directory / relative) != "active":
            raise ValueError("Expected a folder name inside the data root.")
        self._check_panel_credentials(name)
        created = self.store.create_folder(directory / relative)
        if self.on_panel_change:
            self.on_panel_change([created])
        return created

    def panel_delete_folder(self, path):
        self._require_panel()
        removed = self.store.delete_folder(path)
        self._panel_reconcile(removed)
        return removed.parent

    def panel_move_folder(self, path, destination):
        self._require_panel()
        self._check_panel_credentials(destination)
        source = self.store.relative_path(path)
        target = self.store.move_folder(source, destination)
        self._panel_reconcile(source, target)
        return target

    def trash_snapshot(self):
        self._require_panel()
        records = [self.store.read(path) for path in sorted(self.store.note_paths(Path(".trash")))]
        digest = trash_digest((str(record.path), record.id, record.revision) for record in records)
        return records, digest

    def panel_delete(self, records):
        self._require_panel()
        removed = []

        def on_delete(record):
            removed.append(record.path)
            audit(log, "permanent_delete", record.id)

        try:
            with audit_file(self.config.state_dir) as log:
                self.store.delete_trashed(records, on_delete)
        finally:
            if removed:
                self._panel_reconcile(*removed)

    def _panel_credentials(self):
        try:
            return (read_token(self.config.state_dir).encode(),)
        except (OSError, ValueError):
            return ()

    def _check_panel_credentials(self, *values):
        credentials = self._panel_credentials()
        if any(secret in value.encode() for value in values for secret in credentials):
            raise PrivacyError("Record contains a credential.")

    def panel_export(self):
        self._require_panel()
        return export_markdown(self.store, self._panel_credentials())

    def panel_settings(self, budget, search_mode, projects, *, time_zone, expected_projects):
        self._require_panel()
        for project in projects:
            self._check_panel_credentials(project.name, *map(str, project.paths))
            validate_write(
                project.name, "normal",
                filesystem_path=any(project.name == path.name for path in project.paths),
            )
            for path in project.paths:
                validate_write(str(path), "normal", filesystem_path=True)
        config = replace(
            self.config, context_budget=budget, search_mode=search_mode, projects=projects,
            time_zone=time_zone,
        )
        save_panel_config(config, expected_projects)
        return config

    def panel_token_status(self):
        self._require_panel()
        return token_status(self.config.state_dir)

    def panel_rotate_token(self):
        self._require_panel()
        with audit_file(self.config.state_dir) as log:
            value = token(self.config.state_dir, rotate=True)
            audit(log, "token_rotation")
        return value
