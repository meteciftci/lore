"""Maintain a disposable SQLite projection of active Markdown records."""

import hashlib
import json
import os
import re
import sqlite3
import unicodedata
from collections.abc import Callable, Iterable, Iterator
from contextlib import closing, nullcontext
from datetime import UTC, date, datetime
from pathlib import Path
from threading import Lock

import yaml

from lore.config import Config

from .privacy import validate_record_write
from .records import Record, parse, timestamp
from .store import Store, UnsafePathError

_TURKISH = str.maketrans("çÇğĞıİöÖşŞüÜ", "ccggiioossuu")
_WORD = re.compile(r"[^\W_]+")
_TURKISH_SUFFIX = re.compile(
    r"(?:lar(?:dan|da|in|i|a)?|ler(?:den|de|in|i|e)?|daki|deki|dan|den|tan|ten|nin|nun)$"
)
_AGENT_VISIBLE = "notes.status <> 'superseded' AND notes.path NOT GLOB 'inbox/review/*'"
_INDEX_WRITES = Lock()
_INDEX_SCHEMA = Lock()
_PROJECT_PROJECTION_VERSION = 1
_STAGE_TWO_COLUMNS = {
    "pinned": "INTEGER NOT NULL DEFAULT 0",
    "session_id": "TEXT",
    "context_kind": "TEXT",
    "context_project": "TEXT",
}
_CONTEXT_INDEXES = (
    "CREATE INDEX IF NOT EXISTS notes_session ON notes(session_id) WHERE type = 'session'",
    "CREATE INDEX IF NOT EXISTS notes_pinned ON notes(updated DESC, seq DESC) WHERE pinned = 1",
    (
        "CREATE INDEX IF NOT EXISTS notes_context ON notes(context_kind, context_project, "
        "updated DESC, seq DESC) WHERE pinned = 0"
    ),
)
_SCHEMA = """
BEGIN;
CREATE TABLE IF NOT EXISTS notes (
    seq INTEGER PRIMARY KEY,
    path TEXT NOT NULL UNIQUE,
    id TEXT NOT NULL,
    title TEXT NOT NULL,
    type TEXT NOT NULL,
    project TEXT,
    status TEXT NOT NULL,
    pinned INTEGER NOT NULL DEFAULT 0,
    session_id TEXT,
    context_kind TEXT,
    context_project TEXT,
    tags TEXT NOT NULL,
    folded_tags TEXT NOT NULL,
    created TEXT,
    updated TEXT NOT NULL,
    mtime_ns INTEGER NOT NULL,
    ctime_ns INTEGER NOT NULL,
    size INTEGER NOT NULL,
    revision TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS notes_id ON notes(id);
CREATE INDEX IF NOT EXISTS notes_updated ON notes(updated DESC, path);
CREATE VIRTUAL TABLE IF NOT EXISTS notes_fts USING fts5(
    title UNINDEXED, path UNINDEXED, tags UNINDEXED, body UNINDEXED, folded,
    tokenize='unicode61 remove_diacritics 0'
);
"""
_EMBEDDING_SCHEMA = """
CREATE TABLE IF NOT EXISTS embedding_model (id INTEGER PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS embedding_notes (path TEXT PRIMARY KEY, revision TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS embedding_chunks (
    path TEXT NOT NULL, chunk_index INTEGER NOT NULL, note_id TEXT NOT NULL,
    heading TEXT NOT NULL, digest BLOB NOT NULL, vector BLOB NOT NULL,
    PRIMARY KEY (path, chunk_index)
) WITHOUT ROWID;
CREATE TRIGGER IF NOT EXISTS notes_delete_embeddings AFTER DELETE ON notes BEGIN
    DELETE FROM embedding_chunks WHERE path = old.path;
    DELETE FROM embedding_notes WHERE path = old.path;
END;
CREATE TRIGGER IF NOT EXISTS notes_hide_embeddings AFTER UPDATE OF status ON notes
WHEN new.status = 'superseded' BEGIN
    DELETE FROM embedding_chunks WHERE path = old.path;
    DELETE FROM embedding_notes WHERE path = old.path;
END;
"""
_SCHEMA += ";\n".join(_CONTEXT_INDEXES) + ";\n" + _EMBEDDING_SCHEMA + "COMMIT;"


def fold(text: str) -> str:
    return unicodedata.normalize("NFC", text).translate(_TURKISH).lower().replace("\u0307", "")


def _prefix_terms(terms: list[str]) -> list[str]:
    prefixes = []
    for term in terms:
        stem = _TURKISH_SUFFIX.sub("", term)
        prefixes.append(stem if len(stem) >= 4 else term)
    return prefixes


def reciprocal_rank(*rankings: Iterable[str], k: int = 60) -> list[str]:
    scores: dict[str, float] = {}
    for ranking in rankings:
        for rank, path in enumerate(dict.fromkeys(ranking), 1):
            scores[path] = scores.get(path, 0.0) + 1 / (k + rank)
    return sorted(scores, key=scores.__getitem__, reverse=True)


def _excerpt(body: str, terms: set[str], prefixes: Iterable[str]) -> str:
    if not terms:
        return body[:160]
    prefixes = tuple(term for term in prefixes if len(term) >= 4)
    for word in _WORD.finditer(body):
        token = fold(word[0])
        if token in terms or token.startswith(prefixes):
            start = max(word.start() - 40, 0)
            return body[start : start + 160]
    return body[:160]


def _signature(stat: os.stat_result) -> tuple[int, int, int]:
    return stat.st_mtime_ns, stat.st_ctime_ns, stat.st_size


def _in_review(path: str) -> bool:
    return path.startswith("inbox/review/")


def _context_fields(record: Record) -> tuple[str | None, str | None]:
    parts = record.path.parts
    in_project = len(parts) >= 3 and parts[0] == "projects"
    project = record.metadata.get("project")
    if not project or not project.strip():
        project = parts[1] if in_project else None
    if not record.has_frontmatter or _in_review(record.path.as_posix()):
        return None, project
    kind = record.metadata.get("type") or "note"
    if in_project and len(parts) == 3:
        kind = {"overview.md": "summary", "tasks.md": "task"}.get(parts[2], kind)
    if kind == "task" and record.metadata.get("task_status") in ("done", "completed", "closed"):
        kind = "completed_task"
    return kind, project


def _date_bound(value: str | date, *, end: bool = False) -> str:
    if isinstance(value, datetime):
        if value.tzinfo is None:
            raise ValueError("Date-time filters must include a time zone.")
        return timestamp(value)
    if isinstance(value, date) or len(value) == 10:
        day = value if isinstance(value, date) else date.fromisoformat(value)
        return day.isoformat() + ("T23:59:59Z" if end else "T00:00:00Z")
    instant = datetime.fromisoformat(value)
    if instant.tzinfo is None:
        raise ValueError("Date-time filters must include a time zone.")
    return timestamp(instant)


class Index:
    def __init__(self, store: Store, state_dir: str | Path):
        self.store = store
        self.path = Config(store.root, Path(state_dir)).state_dir / "index.sqlite3"
        self.on_reconcile: Callable[[], None] | None = None

    def _connect(self) -> sqlite3.Connection:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(self.path)
        connection.row_factory = sqlite3.Row
        try:
            with _INDEX_SCHEMA:
                if connection.execute("PRAGMA journal_mode").fetchone()[0] != "wal":
                    connection.execute("PRAGMA journal_mode=WAL")
                columns = {row["name"] for row in connection.execute("PRAGMA table_info(notes)")}
                if not columns:
                    connection.executescript(_SCHEMA)
                elif not _STAGE_TWO_COLUMNS.keys() <= columns:
                    connection.execute("BEGIN IMMEDIATE")
                    with connection:
                        columns = {
                            row["name"] for row in connection.execute("PRAGMA table_info(notes)")
                        }
                        for name, definition in _STAGE_TWO_COLUMNS.items():
                            if name not in columns:
                                connection.execute(f"ALTER TABLE notes ADD {name} {definition}")
                        for statement in _CONTEXT_INDEXES:
                            connection.execute(statement)
                        # Reproject existing metadata during reconciliation.
                        connection.execute("UPDATE notes SET ctime_ns = -1, revision = ''")
                if columns and not connection.execute(
                    "SELECT 1 FROM sqlite_master WHERE name = 'embedding_model'"
                ).fetchone():
                    connection.executescript("BEGIN;\n" + _EMBEDDING_SCHEMA + "COMMIT;")
                if connection.execute("PRAGMA user_version").fetchone()[0] < (
                    _PROJECT_PROJECTION_VERSION
                ):
                    connection.execute("BEGIN IMMEDIATE")
                    with connection:
                        if connection.execute("PRAGMA user_version").fetchone()[0] < (
                            _PROJECT_PROJECTION_VERSION
                        ):
                            connection.execute(
                                "UPDATE notes SET ctime_ns = -1, revision = '' "
                                "WHERE path GLOB 'projects/*/*' OR project IS NOT NULL"
                            )
                            connection.execute(f"PRAGMA user_version = {_PROJECT_PROJECTION_VERSION}")
        except BaseException:
            connection.close()
            raise
        return connection

    def rebuild(self) -> int:
        with _INDEX_WRITES, closing(self._connect()) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute("DELETE FROM notes_fts")
            connection.execute("DELETE FROM notes")
            connection.execute("DELETE FROM embedding_model")
            self._reconcile(connection, None, verify_hashes=True, atomic=True)
            count = connection.execute("SELECT count(*) FROM notes").fetchone()[0]
        if self.on_reconcile:
            self.on_reconcile()
        return count

    def reconcile(self, paths: Iterable[str | Path] | None = None) -> list[str]:
        with _INDEX_WRITES, closing(self._connect()) as connection:
            warnings = []
            prefixes = None
            if paths is not None:
                prefixes = set()
                for path in paths:
                    try:
                        prefixes.add(self.store.relative_path(path))
                    except UnsafePathError as error:
                        warnings.append(f"{path}: {error}")
            # On Windows ctime can represent creation time, so verify bytes there even
            # if an editor has preserved mtime and size.
            warnings.extend(
                self._reconcile(
                    connection, prefixes, verify_hashes=prefixes is not None or os.name == "nt"
                )
            )
        if self.on_reconcile:
            self.on_reconcile()
        return warnings

    def _reconcile(self, connection, prefixes, *, verify_hashes: bool, atomic=False) -> list[str]:
        warnings = []
        columns = "path, seq, mtime_ns, ctime_ns, size, revision, updated"
        if prefixes is None:
            rows = connection.execute(f"SELECT {columns} FROM notes")
            current = {row["path"]: row for row in rows}
            candidates = self.store.active_paths()
        else:
            current = {}
            candidate_paths = set()
            for prefix in prefixes:
                name = prefix.as_posix()
                rows = connection.execute(
                    f"SELECT {columns} FROM notes WHERE path = ? OR (path >= ? AND path < ?)",
                    (name, name + "/", name + "0"),
                )
                current.update((row["path"], row) for row in rows)
                try:
                    candidate_paths.update(self.store.active_paths(prefix))
                except UnsafePathError as error:
                    warnings.append(f"{prefix}: {error}")
            candidates = iter(candidate_paths)

        changes = []
        for path in candidates:
            name = path.as_posix()
            old = current.pop(name, None)
            try:
                old_signature = (old["mtime_ns"], old["ctime_ns"], old["size"]) if old else None
                if (
                    old_signature
                    and not verify_hashes
                    and _signature(self.store.note_path(path).stat()) == old_signature
                ):
                    continue
                data, stat = self.store.read_bytes(path)
                signature = _signature(stat)
                revision = hashlib.sha256(data).hexdigest()
                if old and revision == old["revision"]:
                    if signature != old_signature:
                        updated = old["updated"]
                        if signature[0] != old["mtime_ns"]:
                            updated = self._updated(
                                parse(data, path, revision=revision),
                                signature[0],
                            )
                        changes.append(("stat", old["seq"], (*signature, updated)))
                else:
                    record = parse(data, path, revision=revision)
                    if record.visibility == "normal":
                        validate_record_write(data.decode("utf-8"), record.visibility)
                        changes.append(("note", old["seq"] if old else None, (record, stat)))
                    elif old:
                        changes.append(("delete", old["seq"], None))
            except UnsafePathError as error:
                warnings.append(f"{path}: {error}")
                if old:
                    changes.append(("delete", old["seq"], None))
            except (
                FileNotFoundError,
                IsADirectoryError,
                NotADirectoryError,
                ValueError,
                yaml.YAMLError,
            ):
                if old:
                    changes.append(("delete", old["seq"], None))
            if len(changes) >= 250:
                self._apply(connection, changes, atomic=atomic)
                changes.clear()

        changes.extend(("delete", row["seq"], None) for row in current.values())
        for start in range(0, len(changes), 250):
            self._apply(connection, changes[start : start + 250], atomic=atomic)
        return warnings

    def _apply(self, connection, changes, *, atomic: bool) -> None:
        with nullcontext() if atomic else connection:
            for action, seq, value in changes:
                if action == "stat":
                    connection.execute(
                        "UPDATE notes SET mtime_ns=?, ctime_ns=?, size=?, updated=? WHERE seq=?",
                        (*value, seq),
                    )
                    continue
                if seq is not None:
                    connection.execute("DELETE FROM notes_fts WHERE rowid = ?", (seq,))
                if action == "delete":
                    connection.execute("DELETE FROM notes WHERE seq = ?", (seq,))
                if action == "note":
                    record, stat = value
                    self._insert(connection, record, stat, seq)

    @staticmethod
    def _updated(record: Record, mtime_ns: int) -> str:
        value = record.metadata.get("updated")
        if isinstance(value, str):
            try:
                instant = datetime.fromisoformat(value)
                if instant.tzinfo is not None:
                    return timestamp(instant)
            except ValueError:
                pass
        return timestamp(datetime.fromtimestamp(mtime_ns // 1_000_000_000, UTC))

    def _insert(
        self, connection: sqlite3.Connection, record: Record, stat: os.stat_result,
        seq: int | None,
    ) -> None:
        metadata = record.metadata
        context_kind, project = _context_fields(record)
        tags = metadata.get("tags") or []
        created = metadata.get("created")
        path = record.path.as_posix()
        columns = (
            "path", "id", "title", "type", "project", "status", "pinned", "tags", "folded_tags",
            "created", "updated", "mtime_ns", "ctime_ns", "size", "revision", "session_id",
            "context_kind", "context_project",
        )
        assignments = ", ".join(f"{column} = excluded.{column}" for column in columns[1:])
        cursor = connection.execute(
            f"INSERT INTO notes ({', '.join(columns)}) VALUES ({', '.join('?' for _ in columns)}) "
            f"ON CONFLICT(path) DO UPDATE SET {assignments}",
            (
                path,
                record.id,
                record.title,
                metadata.get("type") or "note",
                project,
                metadata.get("status", "unverified"),
                record.pinned,
                json.dumps(tags, ensure_ascii=False),
                json.dumps([fold(tag) for tag in tags], ensure_ascii=False),
                str(created) if created is not None else None,
                self._updated(record, stat.st_mtime_ns),
                *_signature(stat),
                record.revision,
                metadata.get("session_id"),
                context_kind,
                project,
            ),
        )
        original = (record.title, path, " ".join(tags), record.content)
        connection.execute(
            "INSERT INTO notes_fts(rowid, title, path, tags, body, folded) VALUES (?, ?, ?, ?, ?, ?)",
            (seq if seq is not None else cursor.lastrowid, *original, fold("\n".join(original))),
        )

    def path_for_id(self, note_id: str) -> Path | None:
        with closing(self._connect()) as connection:
            row = connection.execute(
                "SELECT path FROM notes WHERE id = ? ORDER BY path LIMIT 1",
                (note_id,),
            ).fetchone()
        return Path(row["path"]) if row else None

    def session_paths(self, session_id: str) -> list[Path]:
        with closing(self._connect()) as connection:
            return [
                Path(row["path"])
                for row in connection.execute(
                    """
                    SELECT path FROM notes
                    WHERE type = 'session' AND session_id = ? AND status <> 'superseded'
                      AND path NOT GLOB 'inbox/review/*'
                    ORDER BY updated DESC, seq DESC
                """,
                    (session_id,),
                )
            ]

    def _current(self, row: sqlite3.Row) -> bool:
        if _in_review(row["path"]):
            return False
        try:
            stat = self.store.note_path(row["path"]).stat()
        except (OSError, UnsafePathError):
            return False
        return _signature(stat) == (row["mtime_ns"], row["ctime_ns"], row["size"])

    def context_notes(self, project: str | None, kind: str) -> Iterator[sqlite3.Row]:
        if kind == "pinned":
            conditions = "pinned = 1 AND context_kind IS NOT NULL"
            params = []
        else:
            conditions = "pinned = 0 AND context_kind = ?"
            params = [kind]
        if project is None:
            conditions += " AND context_project IS NULL"
        elif kind in ("pinned", "preference"):
            conditions += " AND (context_project = ? OR context_project IS NULL)"
            params.append(project)
        else:
            conditions += " AND context_project = ?"
            params.append(project)
        with closing(self._connect()) as connection:
            for row in connection.execute(
                f"""
                SELECT notes.id, notes.title, notes.status, notes.path, notes.mtime_ns,
                       notes.ctime_ns, notes.size, notes_fts.body
                FROM notes JOIN notes_fts ON notes_fts.rowid = notes.seq
                WHERE {conditions} AND notes.status <> 'superseded'
                ORDER BY notes.updated DESC, notes.seq DESC
            """,
                params,
            ):
                if self._current(row):
                    yield row

    def search(self, query: str = "", **filters) -> list[dict]:
        return self.search_ranked(query, **filters)[1]

    def search_ranked(
        self,
        query: str = "",
        *,
        project: str | None = None,
        type: str | None = None,
        status: str | None = None,
        pinned: bool | None = None,
        tags: Iterable[str] = (),
        date_from: str | date | None = None,
        date_to: str | date | None = None,
        limit: int = 20,
        current_only: bool = False,
        expand_terms: bool = True,
        semantic: Callable[[], tuple[str, bytes]] | None = None,
        on_vector_error: Callable[[Exception], None] | None = None,
        panel_filters: dict | None = None,
    ) -> tuple[str, list[dict]]:
        if limit < 0:
            raise ValueError("Search limit cannot be negative.")
        terms = _WORD.findall(fold(query))
        if query.strip() and not terms:
            return "basic", []
        where = ["1"]
        params = []
        for column, value in (
            ("project", project),
            ("type", type),
            ("status", status),
            ("pinned", pinned),
        ):
            if value is not None:
                where.append(f"notes.{column} = ?")
                params.append(value)
        if current_only:
            where.append(_AGENT_VISIBLE)
        elif status is None and panel_filters is None:
            where.append("notes.status <> 'superseded'")
        for column, values in (panel_filters or {}).items():
            if column not in {"path", "project", "type", "status"}:
                raise ValueError("Unknown search filter.")
            where.append("coalesce(notes.project, '') "
                         "IN (SELECT value FROM json_each(?))"
                         if column == "project"
                         else f"notes.{column} IN (SELECT value FROM json_each(?))")
            params.append(json.dumps(values))
        for tag in [tags] if isinstance(tags, str) else tags:
            where.append("? IN (SELECT value FROM json_each(notes.folded_tags))")
            params.append(fold(tag))
        for value, end in ((date_from, False), (date_to, True)):
            if value is not None:
                where.append("notes.updated <= ?" if end else "notes.updated >= ?")
                try:
                    params.append(_date_bound(value, end=end))
                except ValueError:
                    raise ValueError(
                        "Date filters require ISO dates or zoned timestamps."
                    ) from None
        if limit == 0:
            return "basic", []
        conditions = " AND ".join(where)
        mode = "basic"
        with closing(self._connect()) as db:
            vectors = None
            if semantic is not None and terms:
                try:
                    vectors = self._vector_hits(
                        db, semantic, conditions, params, max(60, limit), current_only,
                    )
                except Exception as error:  # noqa: BLE001
                    if on_vector_error:
                        on_vector_error(error)
                if vectors is not None:
                    mode = "local"
            keywords = self._keyword_hits(
                db, terms, conditions, params, max(60, limit) if mode == "local" else limit,
                current_only, expand_terms,
            )
            merged = (vectors or {}) | keywords
            order = reciprocal_rank(keywords, vectors) if vectors else list(keywords)
            if panel_filters is not None and not current_only:
                rows = db.execute(
                    """SELECT notes.*, notes_fts.body FROM notes
                       JOIN notes_fts ON notes_fts.rowid = notes.seq
                       WHERE notes.seq IN (SELECT value FROM json_each(?))""",
                    (json.dumps([row["seq"] for row in merged.values()]),),
                )
                by_path = {row["path"]: row for row in rows}
                return mode, [
                    self._hit(by_path[path], terms, False, expand_terms)
                    for path in order if path in by_path
                    and by_path[path]["revision"] == merged[path]["revision"]
                ][:limit]
            hits = []
            for path in order:
                candidate = merged[path]
                row = db.execute(
                    f"""SELECT notes.*, {"notes_fts.body" if terms or current_only else "NULL AS body"}
                        FROM notes LEFT JOIN notes_fts ON notes_fts.rowid = notes.seq
                        WHERE notes.seq = ? AND notes.path = ? AND notes.revision = ?
                          AND {conditions}""",
                    [candidate["seq"], path, candidate["revision"], *params],
                ).fetchone()
                if row is not None and (not current_only or self._current(row)):
                    hits.append(self._hit(row, terms, current_only, expand_terms))
                if len(hits) == limit:
                    break
        return mode, hits

    def _keyword_hits(self, db, terms, conditions, params, limit, current_only, expand_terms):
        exact = " AND ".join(f'"{term}"' for term in terms)
        matches = [exact]
        if expand_terms and any(len(term) >= 4 for term in terms):
            matches.append(" AND ".join(
                f'"{prefix}"*' if len(prefix) >= 4 else f'"{prefix}"'
                for prefix in _prefix_terms(terms)
            ))
        hits = {}
        for match in matches:
            source = (
                "notes_fts CROSS JOIN notes ON notes.seq = notes_fts.rowid" if match else "notes"
            )
            sql = f"""
                SELECT notes.seq, notes.path, notes.revision, notes.mtime_ns, notes.ctime_ns,
                       notes.size FROM {source}
                WHERE {conditions} {"AND notes_fts MATCH ?" if match else ""}
                ORDER BY {"notes_fts.rank, " if match else ""}notes.updated DESC, notes.path
            """
            for row in db.execute(sql, [*params, match] if match else params):
                if row["path"] in hits or (current_only and not self._current(row)):
                    continue
                hits[row["path"]] = row
                if len(hits) == limit:
                    return hits
        return hits

    def _vector_hits(self, db, semantic, conditions, params, limit, current_only):
        from .embeddings import load_extension

        key, query_vector = semantic()
        load_extension(db)
        # Group before limiting so a long note cannot crowd out other notes.
        # The revision join excludes vectors left over from edits.
        sql = f"""
            WITH best AS (
                SELECT chunks.path, min(vec_distance_cosine(chunks.vector, ?)) AS distance
                FROM embedding_chunks AS chunks
                CROSS JOIN embedding_notes AS indexed ON indexed.path = chunks.path
                CROSS JOIN notes ON notes.path = indexed.path AND notes.revision = indexed.revision
                WHERE {conditions}
                GROUP BY chunks.path
            )
            SELECT notes.seq, notes.path, notes.revision, notes.mtime_ns, notes.ctime_ns, notes.size
            FROM best JOIN notes ON notes.path = best.path
            ORDER BY best.distance, notes.path
        """
        hits = {}
        db.execute("BEGIN")
        try:
            metadata = db.execute("SELECT value FROM embedding_model WHERE id = 1").fetchone()
            if metadata is None or metadata[0] != key:
                return None
            for row in db.execute(sql, (query_vector, *params)):
                # A file can change visibility before the watcher reconciles it.
                if current_only and not self._current(row):
                    continue
                hits[row["path"]] = row
                if len(hits) == limit:
                    break
        finally:
            db.rollback()
        return hits

    @staticmethod
    def _hit(row, terms, current_only, expand_terms) -> dict:
        hit = {field: row[field] for field in (
            "id", "title", "path", "type", "project", "status", "created", "updated", "revision",
        )}
        hit["pinned"] = bool(row["pinned"])
        body = row["body"]
        hit["snippet"] = (
            _excerpt(body, set(terms), _prefix_terms(terms) if expand_terms else ())
            if body is not None else None
        )
        if current_only and body and hit["snippet"] == body:
            hit["snippet"] = body[:-1] + "…"
        hit["tags"] = json.loads(row["tags"])
        hit["visibility"] = "normal"
        return hit

    def list_projects(self, *, current_only: bool = False) -> list[dict]:
        with closing(self._connect()) as connection:
            if current_only:
                counts = {}
                for row in connection.execute("""
                    SELECT project, path, mtime_ns, ctime_ns, size FROM notes
                    WHERE project IS NOT NULL AND project <> '' AND status <> 'superseded'
                    ORDER BY project
                """):
                    if self._current(row):
                        counts[row["project"]] = counts.get(row["project"], 0) + 1
                return [
                    {"id": project, "name": project, "note_count": count}
                    for project, count in counts.items()
                ]
            return [
                {"id": row["project"], "name": row["project"], "note_count": row["note_count"]}
                for row in connection.execute("""
                    SELECT project, count(*) AS note_count FROM notes
                    WHERE project IS NOT NULL AND project <> '' AND status <> 'superseded'
                    GROUP BY project ORDER BY project
                """)
            ]

    def note_count(self) -> int:
        with closing(self._connect()) as db:
            return db.execute("SELECT count(*) FROM notes").fetchone()[0]
