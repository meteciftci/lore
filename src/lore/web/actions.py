"""Authenticated panel form handlers and targeted HTML responses."""

import hashlib
import re
from collections import OrderedDict
from dataclasses import replace
from datetime import UTC, datetime
from difflib import unified_diff
from pathlib import Path
from time import monotonic
from urllib.parse import quote, urlencode

from starlette.responses import RedirectResponse, Response, StreamingResponse

from lore.config import ProjectSettingsConflict, TimeZoneError, read_panel_projects
from lore.core.privacy import PrivacyError
from lore.core.store import (
    ConflictError,
    FolderNotEmptyError,
    NoteTooLargeError,
    ProtectedFolderError,
    UnsafePathError,
)

from .auth import random_token
from .folder_picker import FolderPicker, project_suggestions
from .mapping_form import MappingForm
from .preview import render_preview

_FORMS = {
    "home": "/", "toast": "/", "review": "/gelen-kutusu", "archive": "/arsiv",
    "trash": "/cop-kutusu", "files": "/dosyalar", "preference": "/kisisel",
    "editor": "/editor",
}
_DESTRUCTIVE = {"trash", "delete", "empty", "rotate"}
_FOLDER_ACTIONS = {"move-folder", "delete-folder"}
_EDITOR_FIELDS = ("title", "type", "project", "status", "visibility", "source", "created",
                  "updated", "tags", "body")
_TYPES = ("note", "decision", "summary", "task", "session", "preference", "profile",
          "knowledge", "solution", "person", "daily")
_DIFF_BYTES = 128 * 1024
_DIFF_LINES = 1000
_DIFF_FILE_BYTES = 2 * 1024 * 1024
_ERRORS = {
    "privacy": "Hassas veri filtresi: olası parola, anahtar veya token. Kayıt kaydedilmedi.",
    "collision": "Bu klasörde aynı adlı dosya var.",
    "folder_collision": "Hedefte aynı adlı bir dosya veya klasör var.",
    "folder_not_empty": "Yalnızca boş klasörler silinebilir. Gizli dosyalar da içeriğe dahildir.",
    "protected_folder": "Lore’un yerleşik klasörleri ve iş akışı klasörleri taşınamaz veya silinemez.",
    "folder_io": "Klasör işlemi tamamlanamadı.",
    "invalid": "Girilen değerleri kontrol edin.",
    "conflict": "Kayıt siz düzenlerken değişti. Sayfayı yeniden yükleyin.",
    "missing": "Kayıt bulunamadı.",
    "limited": "Çok fazla işlem. Daha sonra tekrar deneyin.",
}


def _url(path, **params):
    query = urlencode({key: val for key, val in params.items() if val})
    return path + ("?" + query if query else "")


def _redirect(path, request=None):
    if request is not None and _is_hx(request):
        return Response(status_code=204, headers={"HX-Redirect": path})
    return RedirectResponse(path, status_code=303)


def row_key(row):
    return "record-" + hashlib.sha256(row["path"].encode()).hexdigest()[:20]


def _filename(value):
    return value.rsplit("/", 1)[-1]


def _is_hx(request):
    return request.headers.get("hx-request") == "true"


def _valid_text(value, limit=200, *, required=False):
    if len(value) > limit or any(ord(char) < 32 or ord(char) == 127 for char in value):
        raise ValueError
    if required and not value.strip():
        raise ValueError
    return value.strip()


def _path_text(value):
    if value != value.strip():
        raise ValueError
    return _valid_text(value, 512)


def _date(value):
    if not value:
        return None
    parsed = datetime.fromisoformat(value)
    if not parsed.tzinfo:
        raise ValueError
    return parsed.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _draft_diff(current, draft):
    if any(len(text) > _DIFF_BYTES or len(text.encode()) > _DIFF_BYTES
           for text in (current, draft)):
        return None
    before, after = (
        text.replace("\r\n", "\n").replace("\r", "\n").splitlines(keepends=True)
        for text in (current, draft)
    )
    if max(len(before), len(after)) > _DIFF_LINES:
        return None
    return "".join(
        line if line.endswith("\n") else line + "\n\\ Satır sonu yok\n"
        for line in unified_diff(before, after, "Dosyadaki sürüm", "Taslağınız", lineterm="\n")
    )


class PanelActions:
    def init_actions(self):
        self.limits = OrderedDict()
        self.saved_config = self.config
        self.folder_picker = FolderPicker(Path.home())
        self.mapping_form = MappingForm(random_token().encode())
        self.env.globals.update(row_key=row_key, note_types=_TYPES, filename=_filename)

    def _limited(self, request, action):
        if action not in _DESTRUCTIVE:
            return False
        now = monotonic()
        key = request.state.session.csrf
        attempts = [attempt for attempt in self.limits.get(key, []) if attempt > now - 60]
        if len(attempts) >= 8:
            return True
        self.limits[key] = [*attempts, now]
        self.limits.move_to_end(key)
        if len(self.limits) > 1024:
            self.limits.popitem(last=False)
        return False

    def editor_context(self, note, form=None):
        values = {
            **note.metadata,
            "title": note.title,
            "type": note.metadata.get("type") or "note",
            "source": note.metadata.get("source") or "user",
            "status": note.metadata.get("status", "unverified"),
            "visibility": note.visibility,
            "body": note.content,
            "tags": ", ".join(note.metadata.get("tags") or []),
            "expected_revision": note.revision,
        } if note else {}
        if form is not None:
            values.update({key: form.get(key, "") for key in _EDITOR_FIELDS})
            values.update({key: form.get(key, "") for key in ("path", "id", "expected_revision")})
        preview = render_preview(
            replace(note, content=values["body"]), self.data.link_targets
        ) if note else ""
        return {"values": values, "preview": preview}

    def _editor_response(self, request, note, form, *, error="", conflict=False, diff=None,
                         oversized_path=None, status=200):
        context = self.page_context(request, "/editor", detail_note=note, editor_form=form)
        context.update(error=error, conflict=conflict, diff=diff, oversized_path=oversized_path)
        return self.render("editor-form" if _is_hx(request) else "editor", status, **context)

    def _latest_editor_note(self, note_id, path):
        if not note_id:
            return None, None
        oversized_path = None
        # Try the submitted location first, then look up notes that moved.
        for candidate in (path, None):
            candidate = candidate if candidate is not None else self.data.path_for_id(note_id)
            if not candidate or candidate == oversized_path:
                continue
            try:
                latest = self.data.read_path(candidate, limit=_DIFF_FILE_BYTES)
            except NoteTooLargeError:
                oversized_path = candidate
            else:
                if latest and latest.id == note_id:
                    return latest, None
        return None, oversized_path

    def edit_note(self, request):
        form = request.state.fields
        path, note_id = form.get("path", ""), form.get("id", "")
        revision = form.get("expected_revision", "")
        recovery = form.get("recovery")
        if recovery == "diff":
            latest, oversized_path = self._latest_editor_note(note_id, path)
            diff = _draft_diff(latest.content, form.get("body", "")) if latest else None
            error = "" if diff is not None or oversized_path else (
                "Farkı göstermek için metin çok uzun." if latest
                else "Karşılaştırılacak sürüm bulunamadı."
            )
            return self._editor_response(
                request, latest, form, conflict=True, diff=diff, error=error,
                oversized_path=oversized_path,
            )
        try:
            with self.service.panel_lock:
                metadata = {
                    key: _valid_text(form[key], 300, required=key in {"title", "type", "source"})
                    for key in _EDITOR_FIELDS if key in form and key not in {
                        "body", "tags", "created", "updated",
                    }
                }
                if not metadata.get("title") or not metadata.get("type"):
                    raise ValueError
                if metadata.get("project") == "":
                    metadata["project"] = None
                elif metadata.get("project") and len(
                    self.service.store.relative_path(metadata["project"]).parts
                ) != 1:
                    raise ValueError
                if "tags" in form:
                    metadata["tags"] = [
                        _valid_text(tag, 100) for tag in form["tags"].split(",") if tag.strip()
                    ]
                body = form.get("body", "")
                if recovery == "copy":
                    note = self.service.panel_create(
                        metadata["title"], metadata["type"], body,
                        project=metadata.get("project"), tags=metadata.get("tags", []),
                        visibility=metadata.get("visibility", "normal"),
                        status=metadata.get("status", "unverified"),
                    )
                else:
                    for key in ("created", "updated"):
                        if form.get(key):
                            metadata[key] = _date(form[key])
                    note = self.service.panel_edit(
                        path, note_id, revision, body, read_limit=_DIFF_FILE_BYTES, **metadata,
                    )
        except (ConflictError, PrivacyError, ValueError, OSError) as exc:
            latest, oversized_path = self._latest_editor_note(note_id, path)
            if isinstance(exc, (ConflictError, NoteTooLargeError)):
                return self._editor_response(
                    request, latest, form, conflict=True, oversized_path=oversized_path, status=409,
                )
            error = ("Not kaydedilemedi." if isinstance(exc, OSError)
                     else _ERRORS["privacy" if isinstance(exc, PrivacyError) else "invalid"])
            return self._editor_response(
                request, latest, form, error=error,
                conflict=recovery == "copy" or bool(oversized_path),
                oversized_path=oversized_path, status=422,
            )
        return _redirect(_url("/editor", dosya=note.path, carpisma="1" if note.collision else ""),
                         request)

    def preview_note(self, request):
        form = request.state.fields
        note = self.data.read_path(form.get("path", ""))
        if note is None or note.id != form.get("id"):
            return Response(status_code=404)
        return self.render("preview", preview=render_preview(
            replace(note, content=form.get("body", "")), self.data.link_targets,
        ))

    def new_note(self, request):
        params = request.query_params
        if request.method == "GET":
            context = self.page_context(request, "/yeni-not")
            context["values"] = {
                "type": params.get("tur", "note"), "project": params.get("proje", ""),
                "folder": params.get("dizin", ""), "pinned": params.get("sabit", ""),
            }
            return self.render("yeni-not", **context)
        form = request.state.fields
        values = {key: form.get(key, "") for key in (
            "title", "type", "project", "body", "folder", "pinned",
        )}
        try:
            title = _valid_text(values["title"], 300, required=True)
            kind = values["type"]
            project = _valid_text(values["project"], 100)
            if kind not in _TYPES or project and len(
                self.service.store.relative_path(project).parts
            ) != 1:
                raise ValueError
            folder = self.service.store.relative_path(values["folder"]) if values["folder"] else None
            if folder and self.service.panel_area(folder / "note.md") != "active":
                raise ValueError
            pinned = values["pinned"] == "1"
            if pinned and kind != "preference":
                raise ValueError
            with self.service.panel_lock:
                note = self.service.panel_create(
                    title, kind, values["body"], project=project or None, directory=folder,
                    pinned=pinned,
                )
        except (PrivacyError, ValueError) as exc:
            context = self.page_context(request, "/yeni-not")
            error = _ERRORS["privacy" if isinstance(exc, PrivacyError) else "invalid"]
            return self.render("yeni-not", 422, **context, values=values, error=error)
        return _redirect(_url("/editor", dosya=note.path, carpisma="1" if note.collision else ""),
                         request)

    def action(self, request):
        form = request.state.fields
        view, action = form.get("view", ""), request.path_params["action"]
        if view not in _FORMS:
            return Response(status_code=400)
        path, note_id = form.get("path", ""), form.get("id", "")
        revision = form.get("expected_revision", "")
        try:
            for key in ("destination", "folder"):
                _path_text(form.get(key, ""))
            with self.service.panel_lock:
                if self._limited(request, action):
                    return self._action_error(request, view, action, 429, "limited")
                if action == "delete" and view == "trash":
                    record = self.service.panel_record(path, note_id, revision)
                    self.service.panel_delete([record])
                elif action == "empty" and view == "trash":
                    records, digest = self.service.trash_snapshot()
                    if (
                        not records or form.get("phrase") != f"{len(records)} notu sil"
                        or digest != form.get("snapshot")
                    ):
                        raise ValueError
                    self.service.panel_delete(records)
                elif action == "approve-selected" and view == "review":
                    selected = {key.removeprefix("selection-"): value
                                for key, value in form.items() if key.startswith("selection-")}
                    if not selected:
                        raise ValueError
                    rows = [row for row in self.data.inactive("review", "") if row_key(row) in selected]
                    if len(rows) != len(selected):
                        raise ConflictError
                    for row in rows:
                        self.service.panel_record(row["path"], row["id"], selected[row_key(row)])
                    for row in rows:
                        self.service.panel_action(
                            row["path"], row["id"], selected[row_key(row)],
                            "approve", destination="knowledge",
                        )
                    return _redirect("/gelen-kutusu", request)
                elif action == "folder" and view == "files":
                    folder = self.service.panel_folder(form.get("folder", ""),
                                                       form.get("destination", ""))
                    return _redirect(_url("/dosyalar", dizin=folder), request)
                elif view == "files" and action in _FOLDER_ACTIONS:
                    source = form.get("folder", "")
                    if action == "move-folder":
                        folder = self.service.panel_move_folder(source, form.get("destination", ""))
                    else:
                        if form.get("confirm") != "delete":
                            raise ValueError
                        folder = self.service.panel_delete_folder(source)
                    return _redirect(
                        _url("/dosyalar", dizin=folder if folder != Path(".") else ""),
                        request,
                    )
                else:
                    result = self.service.panel_action(
                        path, note_id, revision, action, destination=form.get("destination", ""),
                        reason=form.get("reason", ""),
                    )
        except PrivacyError:
            return self._action_error(request, view, action, 422, "privacy")
        except ConflictError:
            return self._action_error(request, view, action, 409, "conflict")
        except FolderNotEmptyError:
            return self._action_error(request, view, action, 409, "folder_not_empty")
        except FileExistsError:
            key = "folder_collision" if action == "move-folder" else "collision"
            return self._action_error(request, view, action, 409, key)
        except ProtectedFolderError:
            return self._action_error(request, view, action, 422, "protected_folder")
        except (UnsafePathError, ValueError, FileNotFoundError, NotADirectoryError):
            return self._action_error(request, view, action, 422, "invalid")
        except OSError:
            if action in _FOLDER_ACTIONS:
                return self._action_error(request, view, action, 422, "folder_io")
            raise
        if action == "empty":
            return _redirect("/cop-kutusu", request)
        if view == "editor":
            if _is_hx(request):
                return Response(status_code=204, headers={
                    "HX-Redirect": _url("/editor", dosya=result.path),
                })
            return _redirect(_url("/editor", dosya=result.path))
        if view == "files" and action in {"rename", "move"}:
            folder = result.path.parent.as_posix()
            return _redirect(_url("/dosyalar", dizin="" if folder == "." else folder,
                                  sec=result.path), request)
        if _is_hx(request):
            context = self.page_context(request, _FORMS[view], form=form)
            row = self.data.detail(path)
            rendered = row if row and (
                view not in {"preference", "files"} or action == "verify"
            ) else None
            return self.render(
                "action-result", **context, row=rendered, view=view,
                previous_path=path, action=action,
            )
        return _redirect(self._return_location(view, form))

    def _return_location(self, view, form):
        return _url(_FORMS[view], q=form.get("q") if view == "archive" else "",
                    dizin=form.get("folder") if view == "files" else "")

    def _action_error(self, request, view, action, status, key):
        form = request.state.fields
        context = self.page_context(request, _FORMS[view], form=form)
        error = _ERRORS[key]
        folder_dialog = action in _FOLDER_ACTIONS and context.get("folder_editable")
        context.update(attempted=action, submitted=form)
        context["folder_error" if folder_dialog else "error"] = error
        if view == "files" and key == "collision":
            destination = form.get("destination", "")
            if action == "move":
                destination = _filename(form.get("path", ""))
            candidate = Path(destination)
            context["alternative_name"] = f"{candidate.stem}-2{candidate.suffix}"
        if _is_hx(request):
            fragment = "folder-actions" if folder_dialog else "action-error"
            response = self.render(fragment, status, **context)
            response.headers.update({"HX-Retarget": f"#{fragment}", "HX-Reswap": "outerHTML"})
            return response
        return self.render(context["screen"], status, **context)

    def toast(self, request):
        return self.render(
            "toast", row=self.data.latest_agent_save(), csrf=request.state.session.csrf,
        )

    def export(self, request):
        if request.query_params:
            return Response(status_code=400)
        return StreamingResponse(self.service.panel_export(), media_type="application/zip", headers={
            "Content-Disposition": 'attachment; filename="lore-markdown.zip"',
        })

    def download(self, request):
        note = self.data.read_path(request.query_params.get("dosya", ""))
        if note is None:
            return Response(status_code=404)
        return Response(self.service.store.read_bytes(note.path)[0], media_type="text/markdown",
                        headers={"Content-Disposition":
                                 f"attachment; filename*=UTF-8''{quote(note.path.name)}"})

    def mapping_context(self, csrf, saved, draft=None):
        warning = ""
        if draft is None:
            try:
                settings = read_panel_projects(saved)
                draft = self.mapping_form.rows(settings.mappings), self.mapping_form.revision(settings)
            except (ValueError, RuntimeError):
                draft = self.mapping_form.rows(saved.projects), ""
                warning = "Yapılandırma dosyasındaki proje eşleştirmeleri okunamadı."
        rows, revision = draft
        return {
            "mapping_warning": warning,
            "mapping_rows": [
                (name, path, self.folder_picker.status(path) if path is not None else "")
                for name, path in rows
            ],
            "mapping_draft": self.mapping_form.encode(csrf, rows, revision),
            "project_suggestions": sorted(
                set(project_suggestions(self.config.data_root)) | self.data.project_names(),
                key=lambda name: (name.casefold(), name),
            ),
        }

    def _validate_project_name(self, name):
        name = _valid_text(name, 100, required=True)
        if self.service.store.relative_path(name).parts != (name,):
            raise ValueError
        return name

    def _mapping_action(self, rows, action, picker_dir):
        command, _, value = action.partition(":")
        if action == "add":
            if len(rows) >= 100:
                raise ValueError
            rows.append(("", None))
            return dict(index=len(rows) - 1, **self.folder_picker.browse(""))
        if action == "cancel":
            return None
        row, _, relative = value.partition(":")
        if not re.fullmatch(r"[0-9]{1,4}", row) or int(row) >= len(rows):
            raise ValueError
        index = int(row)
        if command == "remove":
            rows.pop(index)
        elif command == "browse":
            return dict(index=index, **self.folder_picker.browse(relative))
        elif command in {"previous", "next"}:
            if not relative:
                raise ValueError
            cursor = {"before" if command == "previous" else "after": relative}
            return dict(index=index, **self.folder_picker.browse(picker_dir, **cursor))
        elif command == "select":
            path = self.folder_picker.select(relative)
            name, previous = rows[index]
            if not name.strip() or (previous is not None and name == previous.name):
                name = path.name
            rows[index] = name, path
        else:
            raise ValueError
        return None

    def settings(self, request):
        form = request.state.fields
        action = form.get("mapping_action")
        draft = None
        try:
            if "mapping_draft" in form:
                draft = self.mapping_form.decode(request.state.session.csrf, form)
            if action is not None:
                if draft is None:
                    raise ValueError
                picker = self._mapping_action(draft[0], action, form.get("picker_dir", ""))
                context = self.page_context(request, "/ayarlar", form=form, mapping_draft=draft)
                return self.render("ayarlar", **context, submitted=form, picker=picker)

            budget_value = form.get("budget", "")
            if not re.fullmatch(r"[0-9]{3,5}", budget_value):
                raise ValueError
            with self.service.panel_lock:
                saved = self.saved_config
                current = read_panel_projects(saved)
                projects = current.mappings
                if draft is not None:
                    rows, revision = draft
                    if revision != self.mapping_form.revision(current):
                        raise ProjectSettingsConflict
                    projects = self.mapping_form.projects(
                        rows, projects, self.folder_picker, self._validate_project_name,
                    )
                time_zone = form.get("time_zone", saved.time_zone) or None
                zone_changed = time_zone != saved.time_zone
                projects_changed = projects != current.mappings
                config = self.service.panel_settings(
                    int(budget_value), form.get("mode", ""), projects, time_zone=time_zone,
                    expected_projects=current,
                )
                self.saved_config = config
                # The running embedding worker keeps its startup mode until restart.
                live = replace(config, search_mode=self.config.search_mode)
                self.config = self.service.config = self.agent_service.config = live
        except ProjectSettingsConflict:
            context = self.page_context(request, "/ayarlar", form=form, mapping_draft=draft)
            return self.render(
                "ayarlar", 409, **context, submitted=form,
                error="Ayarlar değişti. Sayfayı yeniden yükleyin.",
            )
        except (ValueError, RuntimeError, KeyError) as exc:
            if isinstance(exc, TimeZoneError):
                error = "Saat dilimini kontrol edin."
            elif action is not None:
                error = "Dizin açılamadı veya eşleştirme değiştirilemedi."
            else:
                error = "Bütçe, arama modu veya proje eşleştirmelerini kontrol edin."
        except OSError:
            if action is None:
                raise
            error = "Dizin açılamadı veya hizmet kullanıcısının erişim izni yok."
        else:
            section = "genel" if zone_changed else "tab-projeler" if projects_changed else "butce"
            return _redirect(f"/ayarlar#{section}", request)
        context = self.page_context(request, "/ayarlar", form=form, mapping_draft=draft)
        return self.render("ayarlar", 422, **context, submitted=form, error=error)

    def rotate(self, request):
        with self.service.panel_lock:
            if self._limited(request, "rotate"):
                return self._rotation_error(request, 429, "limited")
            if request.state.fields.get("confirm") != "rotate":
                return self._rotation_error(request, 422, "invalid")
            value = self.service.panel_rotate_token()
        fragment = "token-rotation" if _is_hx(request) else "ajanlar"
        return self.render(fragment, **self.page_context(request, "/ajanlar"), new_token=value)


    def _rotation_error(self, request, status, key):
        if _is_hx(request):
            response = self.render("action-error", status, error=_ERRORS[key])
            response.headers.update({"HX-Retarget": "#action-error", "HX-Reswap": "outerHTML"})
            return response
        return self.render("ajanlar", status, **self.page_context(request, "/ajanlar"),
                           error=_ERRORS[key])
