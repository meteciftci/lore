import re
from contextlib import closing
from pathlib import Path
from stat import S_IMODE

import pytest
from starlette.testclient import TestClient

from lore.auth import token
from lore.cli import main
from lore.config import Config
from lore.core.store import Store
from lore.server import create_app
from lore.web.auth import totp_code
from lore.web.routes import _PAGES
from lore.web.session import COOKIE, IDLE, MAX_AGE

NOW = 1_800_000_000
ORIGIN = "http://127.0.0.1"
CSP = (
    "default-src 'self'; img-src 'self' data:; style-src 'self'; script-src 'self'; "
    "frame-ancestors 'none'; base-uri 'none'; form-action 'self'"
)


@pytest.fixture
def config(tmp_path):
    return Config(
        tmp_path / "data",
        tmp_path / "state",
        search_mode="basic",
        allowed_hosts=("192.0.2.20",),
        agents=("codex",),
    )


def app_for(config, now=NOW):
    app = create_app(config)
    app.state.panel.sessions.clock = lambda: now
    return app


def csrf(response):
    return re.search(r'name="csrf"[^>]* value="([^"]+)"', response.text)[1]


def login(client, code, *, headers=None, form_token=None):
    page = client.get("/giris")
    return client.post(
        "/giris",
        data={"code": code, "csrf": form_token or csrf(page)},
        headers={"Origin": str(client.base_url), **(headers or {})},
        follow_redirects=False,
    )


@pytest.fixture
def panel(config):
    app = app_for(config)
    credentials = app.state.panel.credentials
    secret, _, recovery = credentials.configure()
    return app, secret, recovery


def good_code(secret, now=NOW):
    return totp_code(secret, now // 30)


def test_totp_vectors_and_cli(config, monkeypatch, capsys):
    secret = "GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ"
    assert totp_code(secret, 59 // 30) == "287082"
    assert totp_code(secret, 1_111_111_109 // 30) == "081804"
    assert totp_code(secret, 20_000_000_000 // 30) == "353130"
    monkeypatch.setenv("LORE_DATA_ROOT", str(config.data_root))
    monkeypatch.setenv("LORE_STATE_DIR", str(config.state_dir))
    assert main(["totp", "status"]) == 0
    assert "not configured" in capsys.readouterr().out
    assert main(["totp", "setup"]) == 0
    output = capsys.readouterr().out
    codes = re.findall(r"^[A-F0-9-]{26}$", output, re.MULTILINE)
    assert "otpauth://totp/Lore:Panel?" in output and len(set(codes)) == 8
    auth_file = config.state_dir / "panel-auth.sqlite3"
    assert S_IMODE(auth_file.stat().st_mode) == 0o600
    assert all(code.encode() not in auth_file.read_bytes() for code in codes)
    with pytest.raises(SystemExit):
        main(["totp", "setup"])
    with pytest.raises(SystemExit):
        main(["totp", "reset"])
    assert main(["totp", "status"]) == 0
    assert "Recovery codes remaining: 8" in capsys.readouterr().out


@pytest.mark.parametrize("offset", [-1, 0, 1])
def test_good_totp_window_and_replay(panel, offset):
    app, secret, _ = panel
    code = totp_code(secret, NOW // 30 + offset)
    with TestClient(app, base_url=ORIGIN) as client:
        assert login(client, code).status_code == 303
        assert client.get("/").status_code == 200
        assert login(client, code).status_code == 401


def test_bad_code_and_recovery_once(panel):
    app, secret, recovery = panel
    with TestClient(app, base_url=ORIGIN) as client:
        assert login(client, "not a code").status_code == 401
        assert login(client, totp_code(secret, NOW // 30 + 2)).status_code == 401
        assert login(client, recovery[0].lower()).status_code == 303
        assert login(client, recovery[0]).status_code == 401


def test_login_code_entry_and_recovery_markup(panel):
    app, _, recovery = panel
    with TestClient(app, base_url=ORIGIN) as client:
        response = client.get("/giris")
        markup = response.text
        assert response.headers["content-security-policy"] == CSP
        assert "<script>" not in markup and "style=" not in markup
        assert 'action="/giris" method="post"' in markup
        assert re.findall(r'<input[^>]* name="([^"]+)"', markup) == ["csrf", "code"]
        code = re.search(r'<input id="code"[^>]+>', markup)[0]
        for attribute in (
            'type="text"', 'maxlength="6"', 'pattern="[0-9]{6}"',
            'autocomplete="one-time-code"', 'inputmode="numeric"', "required", "autofocus", "data-otp",
        ):
            assert attribute in code
        assert 'placeholder=' not in code
        assert re.search(r'data-otp-cells hidden aria-hidden="true">(?:<span></span>){6}</div>', markup)
        assert 'data-otp-timer' not in markup
        assert '<button class="btn primary" type="submit">Doğrula</button>' in markup

        recovery_path = "/giris?kurtarma=1"
        assert f'href="{recovery_path}">Kurtarma kodu kullan</a>' in markup
        response = client.get(recovery_path)
        assert f'action="{recovery_path}" method="post"' in response.text
        assert 'href="/giris">Doğrulama kodu kullan</a>' in response.text
        assert re.findall(r'<input[^>]* name="([^"]+)"', response.text) == ["csrf", "code"]
        assert 'maxlength="26"' in response.text and "data-otp" not in response.text

        invalid = client.post(recovery_path, data={"code": "invalid", "csrf": csrf(response)},
                              headers={"Origin": ORIGIN})
        assert invalid.status_code == 401
        assert 'role="alert"' in invalid.text and "Kod geçersiz" in invalid.text
        assert f'action="{recovery_path}" method="post"' in invalid.text
        valid = client.post(recovery_path, data={"code": recovery[0], "csrf": csrf(invalid)},
                            headers={"Origin": ORIGIN}, follow_redirects=False)
        assert valid.status_code == 303


def test_settings_tab_fragments_and_shared_form(panel):
    app, secret, _ = panel
    with TestClient(app, base_url=ORIGIN) as client:
        assert login(client, good_code(secret)).status_code == 303
        markup = client.get("/ayarlar").text
    tabs = re.search(r'<nav[^>]+ data-tablist[^>]*>(.*?)</nav>', markup, re.DOTALL)[1]
    sections = ["genel", "arama", "hafiza", "butce", "projeler", "guvenlik", "veri"]
    assert re.findall(r'href="#tab-([^"]+)"', tabs) == sections
    form = re.search(r'<form[^>]+ action="/ayarlar"[^>]*>(.*?)</form>', markup, re.DOTALL)[1]
    assert re.findall(r'<section id="tab-([^"]+)" class="card">', form) == sections
    for section in sections:
        assert f'id="settings-{section}" href="#tab-{section}"' in tabs
        assert f'<h2 id="{section}">' in form
    for name in ("csrf", "mode", "budget", "mapping_draft"):
        assert f'name="{name}"' in form
    assert "Kaydet</button>" in form.rsplit("</section>", 1)[1]


def test_locks_after_five_failures_and_recovers(panel):
    app, secret, _ = panel
    with TestClient(app, base_url=ORIGIN) as client:
        for _ in range(4):
            assert login(client, "bad").status_code == 401
        lockout = login(client, "bad")
        assert lockout.status_code == 429
        assert "Daha sonra tekrar deneyin." in lockout.text
        assert login(client, good_code(secret)).status_code == 429
        app.state.panel.sessions.clock = lambda: NOW + 301
        assert login(client, good_code(secret, NOW + 301)).status_code == 303


def test_global_limit_is_shared_across_addresses(panel):
    app, secret, _ = panel
    with TestClient(app, base_url=ORIGIN) as client:
        for number in range(20):
            with closing(
                TestClient(app, base_url=ORIGIN, client=(f"192.0.2.{number + 1}", 5000))
            ) as peer:
                assert login(peer, "bad").status_code == (429 if number == 19 else 401)
        assert login(client, good_code(secret)).status_code == 429


def test_host_origin_and_csrf_precede_lockout(panel):
    app, secret, _ = panel
    with TestClient(app, base_url=ORIGIN) as client:
        for _ in range(6):
            assert login(client, "bad", headers={"Host": "evil.test"}).status_code == 421
            assert login(client, "bad", headers={"Host": "["}).status_code == 421
            assert login(client, "bad", headers={"Origin": "http://evil.test"}).status_code == 403
            assert login(client, "bad", headers={"Origin": "http://192.0.2.20"}).status_code == 403
            assert login(client, "bad", form_token="invalid").status_code == 403
        assert login(client, good_code(secret)).status_code == 303


@pytest.mark.parametrize("scheme", ["http", "https"])
def test_cookie_flags_logout_and_csrf(panel, scheme):
    app, secret, _ = panel
    origin = f"{scheme}://127.0.0.1"
    with TestClient(app, base_url=origin) as client:
        response = login(client, good_code(secret))
        cookie = next(
            value
            for value in response.headers.get_list("set-cookie")
            if value.startswith(COOKIE + "=")
        )
        assert "HttpOnly" in cookie and "SameSite=strict" in cookie and "Path=/" in cookie
        assert ("Secure" in cookie) == (scheme == "https")
        assert len(client.cookies[COOKIE]) == 43
        view = client.get("/")
        assert view.headers["cache-control"] == "no-store"
        field = csrf(view)
        assert (
            client.post(
                "/cikis",
                data={"csrf": field},
                headers={
                    "Origin": "http://evil.test",
                },
            ).status_code
            == 403
        )
        assert client.post("/cikis", data={"csrf": field}).status_code == 403
        assert (
            client.post(
                "/cikis",
                data={"csrf": "bad"},
                headers={
                    "Origin": origin,
                },
            ).status_code
            == 403
        )
        assert client.get("/").status_code == 200
        response = client.post(
            "/cikis",
            headers={
                "Referer": origin + "/",
                "X-CSRF-Token": field,
            },
            follow_redirects=False,
        )
        assert response.status_code == 303
        assert response.headers["location"] == "/giris"
        assert client.get("/", follow_redirects=False).status_code == 303


def test_sessions_persist_slide_expire_and_reset(config, panel):
    app, secret, recovery = panel
    with TestClient(app, base_url=ORIGIN) as client:
        assert login(client, good_code(secret)).status_code == 303
        cookie = client.cookies[COOKIE]
        assert cookie.encode() not in app.state.panel.credentials.path.read_bytes()
    restarted = app_for(config, NOW + IDLE - 1)
    with TestClient(restarted, base_url=ORIGIN, cookies={COOKIE: cookie}) as client:
        assert client.get("/").status_code == 200
        restarted.state.panel.sessions.clock = lambda: NOW + IDLE + 1
        assert client.get("/").status_code == 200
        restarted.state.panel.sessions.clock = lambda: NOW + 2 * IDLE + 2
        assert client.get("/", follow_redirects=False).status_code == 303
        assert login(client, recovery[0]).status_code == 303
        restarted.state.panel.credentials.configure(reset=True)
        assert client.get("/", follow_redirects=False).status_code == 303
        assert login(client, recovery[1]).status_code == 401


def test_hard_expiry(panel):
    app, secret, _ = panel
    with TestClient(app, base_url=ORIGIN) as client:
        assert login(client, good_code(secret)).status_code == 303
        for elapsed in range(IDLE - 1, MAX_AGE, IDLE - 1):
            app.state.panel.sessions.clock = lambda elapsed=elapsed: NOW + elapsed
            assert client.get("/").status_code == 200
        app.state.panel.sessions.clock = lambda: NOW + MAX_AGE
        assert client.get("/", follow_redirects=False).status_code == 303


def test_anonymous_routes_and_static(panel):
    app, _, _ = panel
    with TestClient(app, base_url=ORIGIN) as client:
        for path in [*_PAGES, "/arama.html", "/style.css", "/unknown"]:
            response = client.get(path, follow_redirects=False)
            assert response.status_code == 303 and response.headers["location"] == "/giris"
            assert response.headers["content-security-policy"] == CSP
        assert (
            client.post("/cikis", headers={"Origin": ORIGIN}, follow_redirects=False).status_code
            == 303
        )
        assert client.get("/giris").status_code == 200
        for name in ("style.css", "app.js", "htmx.min.js"):
            response = client.get(app.state.panel.asset_url(name))
            assert response.status_code == 200
            assert "immutable" in response.headers["cache-control"]
            assert response.headers["x-content-type-options"] == "nosniff"
        assert client.get("/static/base.html").status_code == 404
        assert client.get("/static/app.js", headers={"Host": "bad.test"}).status_code == 421
        assert client.get("/health").json()["status"] == "ok"
        assert client.get("/mcp").status_code == 401


def seed(store):
    actual_project = store.root / "projects" / "acme"
    actual_project.mkdir(parents=True)
    (actual_project / "tasks.md").write_text("- [ ] Markdown task\n- [x] Done in Markdown\n")
    (store.root / "empty-custom-folder").mkdir()
    malicious = store.create(
        "<script>alert(1)</script>",
        content="# A heading\n\n<script>alert(2)</script> **bold** and [[New decision]]",
    )
    store.create(
        "Hidden lunar wire",
        "knowledge",
        "private lunar record",
        visibility="private",
        status="verified",
        directory="knowledge",
    )
    replacement = store.create(
        "New decision", "decision", "Lunar decision", project="acme", status="verified"
    )
    store.create(
        "Old decision",
        "decision",
        "Lunar decision",
        project="acme",
        status="superseded",
        superseded_by=replacement.id,
    )
    store.create("Real session", "session", "Latest lunar session", project="acme")
    store.create("Overview", "summary", "Lunar overview", project="acme")
    store.create("Open task", "task", project="acme")
    store.create("Finished task", "task", project="acme", task_status="done")
    store.create("Remember this", "preference", "Rule " * 50, pinned=True)
    store.create("User profile", "profile", "Lunar user")
    store.create("A person", "person", "Lunar person")
    store.create("A journal", "daily", "Lunar journal", directory="daily")
    store.create("Review me", content="External lunar record", directory="inbox/review")
    store.create("An archive", directory=Path("archive") / "notes")
    store.soft_delete(store.create("A discarded note").path)
    return malicious


@pytest.mark.parametrize("seeded", [False, True])
def test_screens_empty_and_seeded(config, seeded):
    malicious = seed(Store(config.data_root)) if seeded else None
    app = app_for(config)
    secret, _, _ = app.state.panel.credentials.configure()
    checks = {
        "/": "Son hafıza",
        "/arama": 'id="results"',
        "/projeler": "Projeler",
        "/proje-detay": "Proje",
        "/dosyalar": "Tüm dosyalar",
        "/kisisel": "Sabitlenmiş kurallar",
        "/bilgi": "Kişiler",
        "/gorevler": "Açık görevler",
        "/gelen-kutusu": "Gelen kutusu",
        "/arsiv": "Arşiv",
        "/cop-kutusu": "Çöp kutusu",
        "/ajanlar": "Son güncelleme",
        "/ayarlar": "Bağlam bütçesi",
        "/sistem": "İndeks",
        "/editor": "Kayıt",
    }
    with TestClient(app, base_url=ORIGIN) as client:
        assert login(client, good_code(secret)).status_code == 303
        html = {}
        for path, expected in checks.items():
            params = {"id": malicious.id} if path == "/editor" and malicious else None
            response = client.get(path, params=params)
            assert response.status_code == 200, path
            assert response.headers["content-security-policy"] == CSP
            assert response.headers["referrer-policy"] == "same-origin"
            assert expected in response.text
            assert "style=" not in response.text and "<script>" not in response.text
            # The MCP address is displayed as literal connection information, never loaded.
            markup = response.text.replace(f"<code>{ORIGIN}/mcp</code>", "")
            assert not re.search(r"https?://", markup), path
            html[path] = response.text
        home = html["/"].split('<div class="split"><div>', 1)[1]
        recent, sidebar = home.split('</div><div class="stack">', 1)
        assert '<div class="section-h"><h2>Son hafıza</h2>' in recent
        assert 'aria-label="Durum işaretleri"' not in recent
        assert '<header class="section-h"><h2 id="home-projects">Projeler</h2>' in sidebar
        if seeded:
            assert '<div class="recs">' in recent
            assert re.search(r'<article [^>]*class="rec [^>]+>.*?class="st st-',
                             recent, flags=re.DOTALL)
            assert re.search(r'<div class="recs">\s*<article class="rec project-rec">', sidebar)
        pair = html["/gorevler"].split('<div class="grid g2 panel-pair">', 1)[1]
        for heading in ("g-h", "d-h"):
            assert re.search(
                rf'<section class="card"[^>]* aria-labelledby="{heading}">'
                rf'<header class="section-h"><h2 id="{heading}">', pair
            )
        if not seeded:
            assert "Lore’a hoş geldiniz" in html["/"]
            assert "Gelen kutusu boş" in html["/gelen-kutusu"]
            assert "<legend>Etiket</legend>" not in html["/arama"]
            return
        for path, expected in {
            "/proje-detay": "Latest lunar session",
            "/gorevler": "Open task",
            "/gelen-kutusu": "Review me",
            "/arsiv": "An archive",
            "/cop-kutusu": "a-discarded-note.md",
            "/kisisel": "Rule Rule",
            "/bilgi": "A person",
        }.items():
            assert expected in html[path], path
        assert "Finished task" not in html["/gorevler"]
        assert "Markdown task" in html["/gorevler"] and "Done in Markdown" not in html["/gorevler"]
        assert "empty-custom-folder" in html["/dosyalar"]
        assert "tasks" in client.get("/arama?q=Markdown&type=task").text
        assert "Son oturum" in html["/projeler"]
        assert "&lt;script&gt;alert(1)&lt;/script&gt;" in html["/editor"]
        assert "&lt;script&gt;alert(2)&lt;/script&gt;" in html["/editor"]
        assert "<h1>A heading</h1>" in html["/editor"] and "<b>bold</b>" in html["/editor"]
        assert re.search(
            r'<a class="wiki" href="/editor\?dosya=[^"]+" rel="noopener noreferrer">New decision</a>', html["/editor"]
        )
        assert " / 800" in client.get("/kisisel?butce=2000").text
        assert " / 1500" in html["/kisisel"]
        assert "özel · ajanlar görmez" in html["/bilgi"]
        home_rows = html["/"].split('<div class="recs">', 1)[1]
        assert re.search(
            r'<article id="[^"]+" class="rec is-sup">.*?Old decision.*?'
            r"Yerine geçen → New decision",
            home_rows,
            re.DOTALL,
        )

        params = {"q": "lunar", "private": 1, "superseded": 1}
        full = client.get("/arama", params=params)
        fragment = client.get(
            "/arama", params=params, headers={"HX-Request": "true", "HX-Target": "results"}
        )

        def without_elapsed(markup):
            return re.sub(r'(<span class="mono">)\d+ ms</span>', r"\g<1>… ms</span>", markup)

        assert without_elapsed(fragment.text.strip()) in without_elapsed(full.text)
        assert re.search(r"temel \(FTS5\) · <span class=\"mono\">\d+ ms</span>", fragment.text)
        assert 'name="source" value=""' not in fragment.text
        assert "<legend>Etiket</legend>" not in fragment.text
        assert "Hidden" in fragment.text and "özel · ajanlar görmez" in fragment.text
        assert "Old decision" in fragment.text and "Yerine geçen" in fragment.text
        private_row = re.search(
            r'<article id="[^"]+" class="rec is-priv">.*?</article>', fragment.text, re.DOTALL
        )[0]
        assert "özel · ajanlar görmez" in private_row and 'class="st st-ok"' not in private_row
        escaped = client.get("/arama?q=alert").text
        assert "&lt;script&gt;" in escaped and "<script>alert" not in escaped

        mcp = client.post(
            "/mcp",
            headers={
                "Authorization": "Bearer " + token(config.state_dir),
                "Accept": "application/json, text/event-stream",
            },
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "search", "arguments": {"query": "lunar"}},
            },
        )
        assert mcp.status_code == 200
        hits = mcp.json()["result"]["structuredContent"]["hits"]
        assert hits and all(
            "Hidden" not in hit["title"] and "Old decision" not in hit["title"] for hit in hits
        )


def test_agent_cards_read_integration_files_and_reload_snapshot(config, tmp_path, monkeypatch):
    import json
    import subprocess

    from lore.agents import command, context
    from lore.tool_state import STATE_FILE

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    monkeypatch.delenv("CODEX_HOME", raising=False)
    token(config.state_dir)
    ctx = context(config, tmp_path)
    assert command("install", "claude", ctx)[0] == 0

    def unexpected(*args, **kwargs):
        pytest.fail("Agent panel started a subprocess")

    monkeypatch.setattr(subprocess, "Popen", unexpected)
    app = app_for(config)
    secret, _, _ = app.state.panel.credentials.configure()

    def card(page, name):
        return page.split(f'aria-labelledby="agent-{name}">', 1)[1].split("</section>", 1)[0]

    with TestClient(app, base_url=ORIGIN) as client:
        assert login(client, good_code(secret)).status_code == 303
        page = client.get("/ajanlar").text
        assert 'Ajanlar<span class="count">1</span>' in page
        assert "MCP çalışıyor · 1 ajan" in page
        assert all(f'id="agent-{name}"' in page for name in ("claude", "codex", "agy"))
        claude = card(page, "claude")
        for part in ("MCP", "Oturum kancası", "Talimatlar"):
            assert f"<dt>{part}</dt><dd>Kurulu</dd>" in claude
        assert "<dt>MCP</dt><dd>Kurulu değil</dd>" in card(page, "codex")
        assert "<dt>Sürüm</dt><dd>Bilinmiyor</dd>" in claude
        assert "Aşama" not in page and "Bağlantıyı test et" not in page

        state = config.state_dir / STATE_FILE
        state.write_text(json.dumps({
            "claude": {
                "version": "2.0.1", "result": "updated",
                "output": "output is never included in the panel",
            },
        }))
        state.chmod(0o600)
        assert 'href="/ajanlar"' in page and "Yeniden tara" in page
        refreshed = client.get("/ajanlar").text
        assert "<dt>Sürüm</dt><dd>2.0.1</dd>" in card(refreshed, "claude")
        assert "<dt>Son güncelleme</dt><dd>Güncellendi</dd>" in card(refreshed, "claude")
        assert "output is never included in the panel" not in refreshed

        assert command("uninstall", "claude", ctx)[0] == 0
        assert 'Ajanlar<span class="count">0</span>' in client.get("/").text


def test_session_ledgers_show_hook_activity_and_written_notes(config, tmp_path):
    from dataclasses import replace
    from datetime import UTC, datetime

    from lore.config import ProjectMapping

    workspace = tmp_path / "workspace"
    config = replace(config, projects=(ProjectMapping("Demo", (workspace,)),),
                     time_zone="Europe/Istanbul")
    app = app_for(config)
    credentials, _, _ = app.state.panel.credentials.configure()
    service = app.state.lore
    service.create_note("Written session", "session", "Finished.", project="Demo")
    secret = token(config.state_dir)
    registry = app.state.panel.session_registry
    start = datetime(2026, 12, 16, 10, 11, tzinfo=UTC)
    registry.record(config, "codex", "mapped", str(workspace / "relative-folder"), start)
    registry.record(config, "codex", "mapped", str(workspace / "relative-folder"),
                    start.replace(minute=21))
    with TestClient(app, base_url=ORIGIN) as client:
        payload = {"agent": "agy", "cwd": str(tmp_path / "unmapped"), "session_id": "unmapped-id"}
        assert client.post("/hook/session-start", json=payload).status_code == 401
        assert client.post("/hook/session-start", json=payload,
                           headers={"Authorization": f"Bearer {secret}"}).status_code == 200
        assert login(client, good_code(credentials)).status_code == 303

        project = client.get("/proje-detay?proje=Demo").text
        ledger = project.partition('id="oturumlar"')[2]
        assert 'Oturumlar <span class="count">2</span>' in project
        assert ledger.index("relative-folder") < ledger.index("Written session")
        assert "Codex" in ledger and "Antigravity" not in ledger
        assert "16.12.2026 13:11" in ledger and "16.12.2026 13:21" in ledger
        assert str(workspace) not in ledger

        home = client.get("/").text.partition('id="home-sessions"')[2]
        assert "Son oturumlar" in home and "Projesiz" in home
        assert "Antigravity" in home and "Codex" in home
        assert "mapped" not in home and "unmapped-id" not in home
