"""Starlette routes for the authenticated panel."""

import hashlib
import mimetypes
import platform
import re
import sqlite3
import zoneinfo
from datetime import UTC, datetime, timedelta
from itertools import groupby
from pathlib import Path
from time import perf_counter
from urllib.parse import urlencode

import yaml
from jinja2 import Environment, FileSystemLoader, select_autoescape
from markupsafe import Markup, escape
from starlette.concurrency import run_in_threadpool
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import HTMLResponse, RedirectResponse, Response
from starlette.routing import Route

from lore import __version__
from lore.agents import ADAPTERS, component_status
from lore.agents import context as agent_context
from lore.backup import create_backup, last_backup
from lore.core.context import pinned_cap
from lore.core.panel import PanelData
from lore.core.session_registry import SessionRegistry
from lore.tool_state import read_tool_state

from .actions import PanelActions
from .auth import Credentials, is_token, random_token
from .csrf import SAFE, fields, same_origin, valid_token
from .panel_time import PanelTime
from .session import COOKIE, MAX_AGE, Sessions

_ROOT = Path(__file__).parent
_CSP = (
    "default-src 'self'; img-src 'self' data:; style-src 'self'; script-src 'self'; "
    "frame-ancestors 'none'; base-uri 'none'; form-action 'self'"
)
_LOGIN_COOKIE = "lore_login"
_FORM_BYTES = 2 * 1024 * 1024
_PAGES = {
    "/": ("ana-sayfa", "Ana sayfa"),
    "/arama": ("arama", "Arama"),
    "/projeler": ("projeler", "Projeler"),
    "/proje-detay": ("proje-detay", "Proje"),
    "/dosyalar": ("dosyalar", "Tüm dosyalar"),
    "/kisisel": ("kisisel", "Kişisel hafıza"),
    "/bilgi": ("bilgi", "Bilgi bankası ve kişiler"),
    "/gorevler": ("gorevler", "Görevler ve günlük"),
    "/gelen-kutusu": ("gelen-kutusu", "Gelen kutusu"),
    "/arsiv": ("arsiv", "Arşiv"),
    "/cop-kutusu": ("cop-kutusu", "Çöp kutusu"),
    "/ajanlar": ("ajanlar", "Ajanlar"),
    "/ayarlar": ("ayarlar", "Ayarlar"),
    "/sistem": ("sistem", "Sistem durumu"),
    "/editor": ("editor", "Kayıt"),
}
_SOURCES = {
    "user": ("S", "Siz"),
    "claude-code": ("CC", "Claude Code"),
    "claude": ("CC", "Claude Code"),
    "codex": ("CX", "Codex"),
    "antigravity": ("AG", "Antigravity"),
    "agy": ("AG", "Antigravity"),
}


def url(path, **query):
    params = {key: value for key, value in query.items() if value not in (None, "", [])}
    return path + ("?" + urlencode(params, doseq=True) if params else "")


def highlight(value, query):
    value = value or ""
    words = re.findall(r"[^\W_]+", query)
    if not words:
        return escape(value)
    pattern = "(" + "|".join(map(re.escape, sorted(set(words), key=len, reverse=True))) + ")"
    parts = re.split(pattern, value, flags=re.IGNORECASE)
    return Markup("").join(
        Markup("<mark>{}</mark>").format(part) if index % 2 else escape(part)
        for index, part in enumerate(parts)
    )


def source(value):
    return _SOURCES.get(value.lower().removeprefix("agent:"), (value[:2].upper(), value))


def agent_rows(config, *, include_updates):
    ctx = agent_context(config, Path.home(), explicit_home=False)
    updates = read_tool_state(config.state_dir) if include_updates else {}
    rows = []
    for name, adapter in ADAPTERS.items():
        try:
            parts = [(part, value) for part, value, _ in component_status(adapter(ctx))]
        except OSError:
            parts = []
        update = updates.get(name)
        update = update if isinstance(update, dict) else {}
        result = update.get("result")
        if not isinstance(result, str):
            result = ""
        version = update.get("version")
        rows.append({
            "name": name,
            "parts": parts,
            "configured": any(value != "missing" for _, value in parts),
            "version": version if isinstance(version, str) else "",
            "result": result,
        })
    return rows


class Panel(PanelActions):
    def __init__(self, service):
        self.service = service
        self.data = PanelData(service)
        self.config = service.config
        self.credentials = Credentials(self.config.state_dir)
        self.sessions = Sessions(self.credentials)
        self.session_registry = SessionRegistry(self.config.state_dir)
        self.assets = {}
        for name in ("style.css", "app.js", "htmx.min.js"):
            content = (_ROOT / "static" / name).read_bytes()
            self.assets[name] = content, hashlib.sha256(content).hexdigest()[:16]
        self.env = Environment(
            loader=FileSystemLoader(_ROOT / "templates"),
            autoescape=select_autoescape(),
            trim_blocks=True,
            lstrip_blocks=True,
        )
        self.env.globals.update(asset=self.asset_url, url=url, source=source, version=__version__)
        self.env.filters.update(local_time=self.local_time, highlight=highlight)
        self.init_actions()

    @property
    def clock(self):
        return PanelTime(self.config.time_zone)

    def local_time(self, value, pattern="%d.%m.%Y %H:%M:%S"):
        return self.clock.format(value, pattern)

    def install(self, app, security):
        self.allowed_hosts = frozenset(security.allowed_hosts)
        app.state.panel = self
        app.add_middleware(BaseHTTPMiddleware, dispatch=self.gate)
        app.routes.extend(
            [Route(path, self.page) for path in _PAGES if path not in {"/editor", "/ayarlar"}]
            + [
                Route("/editor", self.page),
                Route("/editor", self.edit_note, methods=["POST"]),
                Route("/editor/onizleme", self.preview_note, methods=["POST"]),
                Route("/editor/indir", self.download),
                Route("/yeni-not", self.new_note, methods=["GET", "POST"]),
                Route("/ayarlar", self.page),
                Route("/ayarlar", self.settings, methods=["POST"]),
                Route("/eylem/{action}", self.action, methods=["POST"]),
                Route("/dosyalar/disari-aktar", self.export),
                Route("/sistem/yedek", self.backup, methods=["POST"]),
                Route("/ajanlar/token-yenile", self.rotate, methods=["POST"]),
                Route("/bildirim", self.toast),
                Route("/arama.html", self.search_alias),
                Route("/giris", self.login, methods=["GET", "POST"]),
                Route("/cikis", self.logout, methods=["POST"]),
                Route("/static/{name}", self.static),
            ]
        )

    def asset_url(self, name):
        return f"/static/{name}?v={self.assets[name][1]}"

    def static(self, request):
        name = request.path_params["name"]
        if name not in self.assets:
            return Response(status_code=404)
        content, revision = self.assets[name]
        return Response(
            content,
            media_type=mimetypes.guess_type(name)[0],
            headers={
                "Cache-Control": (
                    "public, max-age=31536000, immutable"
                    if request.query_params.get("v") == revision
                    else "no-cache"
                ),
                "ETag": f'"{revision}"',
            },
        )

    @staticmethod
    def search_alias(_request):
        return RedirectResponse("/arama", status_code=303)

    async def gate(self, request, call_next):
        path = request.scope["path"]
        if path.rstrip("/") in {"/mcp", "/health"} or path.startswith("/hook/"):
            return await call_next(request)
        if (
            request.headers.getlist("host") != [request.headers.get("host")]
            or request.headers.get("host") not in self.allowed_hosts
        ):
            response = self.error("Geçersiz sunucu adresi", 421)
        elif not same_origin(request):
            response = self.error("Geçersiz istek kaynağı", 403)
        else:
            try:
                response = await self.authorize(request, call_next, path)
            except (OSError, sqlite3.Error):
                response = self.error("Panel şu anda kullanılamıyor", 503)
        response.headers.setdefault("Cache-Control", "no-store")
        response.headers.update(
            {
                "Content-Security-Policy": _CSP,
                "X-Content-Type-Options": "nosniff",
                "Referrer-Policy": "same-origin",
            }
        )
        return response

    async def authorize(self, request, call_next, path):
        if path.startswith("/static/") and request.method in {"GET", "HEAD"}:
            return await call_next(request)
        if path == "/giris":
            return await call_next(request)
        token = request.cookies.get(COOKIE, "")
        session = await run_in_threadpool(
            self.sessions.get,
            token,
            refresh=request.method in {"GET", "HEAD"},
        )
        if session is None:
            response = RedirectResponse("/giris", status_code=303)
            if request.headers.get("hx-request") == "true":
                return Response(status_code=401, headers={"HX-Redirect": "/giris"})
            return response
        request.state.session = session
        if request.method not in SAFE:
            if (
                request.method == "POST" and path != "/cikis"
                and len(request.headers.getlist("origin")) != 1
            ):
                return self.error("Geçersiz istek kaynağı", 403)
            max_fields = 4096 if path == "/ayarlar" else 65
            form = await fields(request, limit=_FORM_BYTES, max_fields=max_fields)
            if (not form and path != "/cikis") or not valid_token(request, form, session.csrf):
                return self.error("Güvenlik doğrulaması başarısız", 403)
            request.state.fields = form
        return await call_next(request)

    def render(self, name, status=200, **context):
        return HTMLResponse(self.env.get_template(name + ".html").render(**context), status)

    def backup(self, request):
        from starlette.responses import FileResponse

        try:
            path = create_backup(self.config)
        except (OSError, ValueError, TypeError):
            return self.error("Yedek oluşturulamadı", 503)
        return FileResponse(path, media_type="application/zip", filename=path.name)

    def error(self, message, status):
        return self.render("giris", status, title=message, error=message, show_form=False)

    async def login(self, request):
        csrf = request.cookies.get(_LOGIN_COOKIE, "")
        recovery = request.query_params.get("kurtarma") == "1"
        error, status, show_form = "", 200, True
        if request.method == "POST":
            if len(request.headers.getlist("origin")) != 1:
                return self.error("Geçersiz istek kaynağı", 403)
            form = await fields(request)
            if not valid_token(request, form, csrf):
                return self.error("Güvenlik doğrulaması başarısız", 403)
            peer = request.client.host if request.client else "unknown"
            state, token = await run_in_threadpool(
                self.sessions.login, peer, form.get("code", ""), request.cookies.get(COOKIE, "")
            )
            if token:
                response = RedirectResponse("/", status_code=303)
                response.set_cookie(
                    COOKIE,
                    token,
                    max_age=MAX_AGE,
                    httponly=True,
                    samesite="strict",
                    secure=request.url.scheme == "https",
                )
                response.delete_cookie(_LOGIN_COOKIE, path="/giris")
                return response
            error, status = {
                "invalid": ("Kod geçersiz veya daha önce kullanılmış.", 401),
                "locked": ("Çok fazla deneme. Daha sonra tekrar deneyin.", 429),
                "setup": ("Giriş hazır değil. Sunucuda lore totp setup çalıştırın.", 503),
            }[state]
            show_form = state == "invalid"
        elif not is_token(csrf):
            csrf = random_token()
        response = self.render(
            "giris", status, title="Giriş", csrf=csrf, error=error, show_form=show_form,
            recovery=recovery,
        )
        response.set_cookie(
            _LOGIN_COOKIE,
            csrf,
            max_age=900,
            path="/giris",
            httponly=True,
            samesite="strict",
            secure=request.url.scheme == "https",
        )
        return response

    def logout(self, request):
        self.sessions.logout(request.cookies[COOKIE])
        response = RedirectResponse("/giris", status_code=303)
        response.delete_cookie(
            COOKIE, httponly=True, samesite="strict", secure=request.url.scheme == "https"
        )
        return response

    def page(self, request):
        context = self.page_context(request, request.url.path)
        screen = context["screen"]
        if screen == "arama" and request.headers.get("hx-request") == "true":
            response = self.render("results", **context)
        else:
            response = self.render(screen, **context)
        if screen == "arama":
            response.headers["Vary"] = "HX-Request"
        return response

    def page_context(
        self, request, path, *, form=None, detail_note=None, editor_form=None, mapping_draft=None,
    ):
        screen, title = _PAGES.get(path, ("yeni-not", "Yeni not"))
        params = request.query_params if form is None else {
            "q": form.get("q", ""), "dizin": form.get("folder", ""),
            "sec": form.get("path", ""),
        }
        search_status = self.service.search_status(include_index=screen == "sistem")
        agents = agent_rows(self.config, include_updates=screen == "ajanlar")
        context = {
            "screen": screen,
            "title": title,
            "config": self.config,
            "search_status": search_status,
            "csrf": request.state.session.csrf,
            "agent_count": sum(row["configured"] for row in agents),
        }
        data = self.data
        if screen == "arama":
            context.update(self.search_context(params))
        counts = data.counts()
        projects = data.projects() if screen in {"ana-sayfa", "projeler", "proje-detay"} else None
        context.update(
            counts=counts,
            project_count=(len(projects) if projects is not None else data.project_count()),
        )
        if screen == "ana-sayfa":
            context.update(
                projects=list(projects.values())[:4],
                recent=data.home_recent(),
                recent_sessions=self.session_registry.recent(limit=5),
                vault_empty=not (counts["total"] or counts["trash"]),
                indexed=self.service.index.note_count(),
                last_sync=data.last_sync,
                time_zone_label=self.clock.label(),
                toast_row=data.latest_agent_save(),
            )
        elif screen == "projeler":
            context["projects"] = projects.values()
        elif screen == "proje-detay":
            name = params.get("proje", "")
            project = projects.get(name) if name else next(iter(projects.values()), None)
            if project:
                name = project["name"]
                registered = []
                for row in self.session_registry.recent(project=name):
                    cwd = Path(row["cwd"])
                    roots = [root for root in project.get("paths", ()) if cwd.is_relative_to(root)]
                    root = max(roots, key=lambda path: len(path.parts), default=None)
                    folder = cwd.relative_to(root) if root is not None else None
                    registered.append({**dict(row), "folder": folder})
                context.update(
                    decisions=data.recent(project=name, kind="decision"),
                    tasks=data.tasks(name),
                    sessions=data.recent(project=name, kind="session"),
                    registered_sessions=registered,
                    session_count=project["session"] + len(registered),
                    notes=data.project_notes(project),
                    summary=data.read_path(project["summary_record"]["path"])
                    if "summary_record" in project
                    else None,
                    last=data.read_path(project["session_record"]["path"])
                    if "session_record" in project
                    else None,
                )
            context.update(project=project, title=name or title)
        elif screen == "dosyalar":
            try:
                folder = (
                    self.service.store.relative_path(params["dizin"]).as_posix()
                    if params.get("dizin")
                    else ""
                )
            except ValueError:
                folder = ""
            offset = (
                int(params["sayfa"]) * 50
                if re.fullmatch(r"[0-9]{1,6}", params.get("sayfa", ""))
                else 0
            )
            rows = data.folder(folder, offset)
            tree, icons = data.tree(folder)
            selected = next((row for row in rows[:50] if row["path"] == params.get("sec")), None)
            if selected:
                context["inbound"] = data.inbound(selected)
                context["folder_paths"] = data.folder_paths()
            context.update(
                selected=selected,
                tree=tree,
                icons=icons,
                folder=folder,
                folder_editable=self.service.store.can_edit_folder(folder),
                rows=rows[:50],
                previous=offset // 50 - 1,
                next_page=offset // 50 + 1 if len(rows) > 50 else 0,
            )
        elif screen in {"kisisel", "ayarlar"}:
            budget = params.get("butce", "")
            budget = int(budget) if re.fullmatch(r"[0-9]{3,5}", budget) else self.config.context_budget
            budget = budget if 500 <= budget <= 32000 else self.config.context_budget
            context.update(budget=budget, cap=pinned_cap(budget))
            if screen == "kisisel":
                pinned, used, omitted = data.pinned(params.get("proje") or None, budget)
                context.update(
                    pinned=pinned,
                    used=used,
                    omitted=omitted,
                    profiles=data.recent(kind="profile"),
                    preferences=[
                        row for row in data.recent(kind="preference") if not row["pinned"]
                    ],
                )
            else:
                zones = zoneinfo.available_timezones()
                zone_groups = {}
                for name in sorted(zones):
                    region, sep, _ = name.partition("/")
                    zone_groups.setdefault(region if sep else "Diğer", []).append(name)
                submitted_zone = form.get("time_zone") if form else None
                saved = self.saved_config
                context.update(
                    totp_enabled=self.credentials.status()[0], saved_config=saved,
                    restart=self.config.search_mode != saved.search_mode,
                    zone_groups=sorted(zone_groups.items()),
                    time_zone=(submitted_zone if submitted_zone == "" or submitted_zone in zones
                               else saved.time_zone or ""),
                    token_present=self.service.panel_token_status()[0],
                    allowed_hosts=sorted(self.allowed_hosts),
                    **self.mapping_context(context["csrf"], saved, mapping_draft),
                )
        elif screen == "bilgi":
            context.update(
                knowledge=data.recent(kind=("knowledge", "solution"), project=""),
                people=data.recent(kind="person"),
                knowledge_count=data.kind_count("knowledge", "solution", project=""),
                people_count=data.kind_count("person"),
            )
        elif screen == "gorevler":
            by_date = params.get("sirala") == "tarih"
            tasks = data.tasks()
            clock = self.clock
            key = "day" if by_date else "project"
            if by_date:
                for task in tasks:
                    task[key] = clock.format(task["updated"], "%Y-%m-%d")
            tasks.sort(key=lambda task: task[key], reverse=by_date)
            groups = [
                {"grouper": clock.format(value, "%d.%m.%Y") if by_date else value,
                 "list": list(rows)}
                for value, rows in groupby(tasks, key=lambda task: task[key])
            ]
            context.update(task_groups=groups, by_date=by_date, daily=data.recent(kind="daily"))
        elif screen in {"gelen-kutusu", "arsiv", "cop-kutusu"}:
            area = {"gelen-kutusu": "review", "arsiv": "archive", "cop-kutusu": ".trash"}[screen]
            query = params.get("q", "")[:120]
            context.update(rows=data.inactive(area, query), q=query)
            if screen == "cop-kutusu":
                context["trash_names"], context["trash_snapshot"] = data.trash_snapshot()
            elif screen == "gelen-kutusu":
                context["destinations"] = data.review_destinations()
        elif screen == "sistem":
            context.update(
                python=platform.python_version(),
                sqlite=sqlite3.sqlite_version,
                watcher_error=bool(self.watcher.last_error or data.last_error),
                indexed=self.service.index.note_count(),
                last_backup=last_backup(self.config),
            )
        elif screen == "ajanlar":
            present, rotated = self.service.panel_token_status()
            context.update(
                agents=agents,
                mcp_address=f"{request.url.scheme}://{request.headers['host']}/mcp",
                token_present=present,
                rotated=datetime.fromtimestamp(rotated, UTC) if rotated is not None else None,
            )
        elif screen == "editor":
            record = detail_note
            if record is None and editor_form is None:
                record = data.read(params.get("id"), params.get("dosya"))
            if record is None and form:
                record = data.read(form.get("id"), form.get("path"))
            row = data.detail(record.path.as_posix()) if record else None
            context.update(
                note=record, row=row, title=record.title if record else title,
                area=self.service.panel_area(record.path) if record else "",
                form_limit=_FORM_BYTES,
                collision=params.get("carpisma") == "1",
                raw_yaml=yaml.safe_dump(record.metadata, allow_unicode=True, sort_keys=False)
                if record else "",
            )
            context.update(self.editor_context(record, editor_form))
        return context

    def search_context(self, params):
        q = params.get("q", "")[:250]
        group_keys = ("project", "type", "source", "status")
        selected = {key: params.getlist(key)[:30] for key in (*group_keys, "tags")}
        groups = {key: selected[key] for key in group_keys}
        groups["status"] = groups["status"] or ["unverified", "verified"]
        if params.get("superseded") == "1":
            groups["status"] = [*groups["status"], "superseded"]
        private = params.get("private") == "1"
        date_filter = params.get("date", "")
        date_from = date_to = None
        error = ""
        started = perf_counter()
        try:
            clock = self.clock
            if date_filter in {"0", "6", "29"}:
                date_to = clock.now().date()
                date_from = date_to - timedelta(days=int(date_filter))
            elif date_filter == "custom":
                date_from, date_to = params.get("from"), params.get("to")
            mode, hits = self.data.search(
                q,
                groups=groups,
                tags=selected["tags"],
                date_from=clock.date_bound(date_from),
                date_to=clock.date_bound(date_to, end=True),
                private=private,
            )
        except (ValueError, OverflowError):
            mode, hits, error = "basic", [], "Tarih aralığını kontrol edin."
        return {
            "q": q,
            "selected": selected,
            "date_filter": date_filter,
            "mode": mode,
            "search_ms": round((perf_counter() - started) * 1000),
            "hits": hits,
            "facets": self.data.facets(),
            "private": private,
            "error": error,
            "superseded": params.get("superseded") == "1",
            "from_date": params.get("from", ""),
            "to_date": params.get("to", ""),
        }
