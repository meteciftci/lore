import io
import json
import os
import re
import tomllib
import zoneinfo
from contextlib import closing
from datetime import UTC, datetime
from html import unescape
from pathlib import Path
from threading import Thread
from time import time
from zipfile import ZipFile

import pytest
from starlette.testclient import TestClient

from lore.auth import token
from lore.config import ProjectMapping, load_config
from lore.core.panel import PanelData
from lore.core.records import serialize
from lore.core.service import Service
from lore.core.store import Store
from lore.server import create_app
from lore.web.actions import row_key
from lore.web.auth import totp_code
from lore.web.folder_picker import FolderPicker
from lore.web.panel_time import PanelTime

ORIGIN = "http://127.0.0.1"


def csrf(response):
    return re.search(r'name="csrf"[^>]* value="([^"]+)"', response.text)[1]


def identity(note):
    return {"id": note.id, "path": str(note.path), "expected_revision": note.revision}


def client_call(client, bearer, method="initialize", **params):
    if method == "initialize":
        params = {"protocolVersion": "2025-03-26", "capabilities": {},
                  "clientInfo": {"name": "offline-test", "version": "1"}}
    return client.post(
        "/mcp", json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params},
        headers={"Authorization": f"Bearer {bearer}",
                 "Accept": "application/json, text/event-stream"},
    )


@pytest.fixture
def vault(tmp_path, monkeypatch, request):
    monkeypatch.delenv("LORE_DATA_ROOT", raising=False)
    monkeypatch.delenv("LORE_STATE_DIR", raising=False)
    path = tmp_path / "config.toml"
    path.write_text("""
data_root = "data"
state_dir = "state"

[server]
host = "127.0.0.1"
allowed_hosts = ["vault.test"]

[search]
mode = "basic"
""")
    if getattr(request, "param", None) == "path aliases":
        monkeypatch.setenv("HOME", str(tmp_path))
        (tmp_path / "target").mkdir()
        (tmp_path / "alias").symlink_to(tmp_path / "target", target_is_directory=True)
        with path.open("a") as file:
            file.write('\n[[projects]]\nname = "aliases"\npaths = ["~/alias", "target"]\n')
    config = load_config(path)
    return config, Store(config.data_root)


@pytest.fixture(params=[False, True], ids=["plain", "htmx"])
def panel(vault, request, tmp_path):
    config, _ = vault
    app = create_app(config)
    home = tmp_path / "home"
    home.mkdir()
    app.state.panel.folder_picker = FolderPicker(home)
    secret, _, _ = app.state.panel.credentials.configure()
    with TestClient(app, base_url=ORIGIN, follow_redirects=False) as client:
        field = csrf(client.get("/giris"))
        assert client.post(
            "/giris", data={"csrf": field, "code": totp_code(secret, int(time()) // 30)},
            headers={"Origin": ORIGIN},
        ).status_code == 303
        field = csrf(client.get("/"))
        hx = request.param
        default_headers = {"Origin": ORIGIN, **({"HX-Request": "true"} if hx else {})}

        def post(path, data=None, **options):
            headers = default_headers | options.pop("headers", {})
            return client.post(path, data={"csrf": field, **(data or {})}, headers=headers, **options)

        yield client, post, app.state.panel, hx


def create(web, title, kind="note", body="", **fields):
    return web.service.panel_create(title, kind, body, **fields)


def create_dated(web, title, kind="note", *, updated, created=None, **fields):
    note = create(web, title, kind, **fields)
    return web.service.panel_edit(
        note.path, note.id, note.revision, note.content,
        updated=updated, created=created or updated,
    )


def destination(response):
    return response.headers.get("hx-redirect") or response.headers["location"]


def test_edit_preview_conflict_and_private_mcp(vault, panel):
    config, store = vault
    client, post, web, hx = panel
    note = create(web, "Test entry", body="starting")
    target = create(web, "A linked note")
    assert target.path.name == "a-linked-note.md"
    assert 'hx-trigger="input changed delay:350ms"' in client.get(
        "/editor", params={"dosya": note.path}
    ).text
    text = (
        '<script>alert(1)</script>\n\n<img src=x onerror="alert(1)">\n\n'
        '[bad](javascript:alert%281%29) [data](data:text/html,unsafe) '
        '[encoded](JaVaScRiPt&#x3a;alert%281%29) ![pixel](https://example.test/pixel) '
        '[[A linked note]] [[x<img src=x onerror=alert(1)>]] [safe](https://example.test)'
    )
    preview = post("/editor/onizleme", identity(note) | {"body": text})
    assert preview.status_code == 200
    assert '<script>' not in preview.text and '<img' not in preview.text
    assert 'href="javascript:' not in preview.text and 'href="data:' not in preview.text
    assert 'href="JaVaScRiPt' not in preview.text and 'src="https:' not in preview.text
    assert 'rel="noopener noreferrer"' in preview.text
    assert "/editor?dosya=" in preview.text and 'class="muted">x&lt;img' in preview.text
    assert store.read(note.path) == note

    fields = {
        "title": "<b>Edited title</b>", "type": "preference", "project": "example",
        "status": "verified", "source": "user", "visibility": "private",
        "created": "2020-01-02T00:00:00Z", "updated": "2020-02-02T00:00:00Z",
        "tags": "one, two", "body": "first line\n" + "Markdown body " * 500,
    }
    saved = post("/editor", identity(note) | fields)
    assert saved.status_code == (204 if hx else 303)
    assert destination(saved).startswith("/editor?")
    stored = store.read(note.path)
    assert stored.content == fields["body"]
    assert stored.metadata["tags"] == ["one", "two"]
    assert {key: stored.metadata[key] for key in fields.keys() - {"tags", "body"}} == {
        key: fields[key] for key in fields.keys() - {"tags", "body"}
    }
    page = client.get(destination(saved)).text
    assert "&lt;b&gt;Edited title&lt;/b&gt;" in page and "<b>Edited title</b>" not in page
    response = client_call(client, token(config.state_dir), "tools/call",
                           name="read", arguments={"ids": stored.id})
    assert response.status_code == 200 and "Markdown body" not in response.text
    assert response.json()["result"]["isError"]

    conflict = post("/editor", identity(note) | fields | {"body": "my text </textarea><script>"})
    assert conflict.status_code == 409
    assert "Kaydedilemedi: not siz düzenlerken değişti" in conflict.text
    assert "my text &lt;/textarea&gt;&lt;script&gt;" in conflict.text
    assert "Diğer sürümü yükle" in conflict.text
    assert "2020" in conflict.text and stored.revision[:12] in conflict.text
    assert store.read(note.path) == stored

    blocked = post("/editor", identity(stored) | fields | {"body": "password: dummy-only-test"})
    assert blocked.status_code == 422 and "Hassas veri filtresi" in blocked.text
    assert "password: dummy-only-test" in blocked.text
    assert store.read(note.path) == stored


def test_editor_metadata_uses_one_grid_and_full_width_title(panel):
    client, _, web, _ = panel
    note = create(web, "Grid", tags=["first", "second"])
    page = client.get("/editor", params={"dosya": note.path}).text
    grid = page.split('<div class="fields">', 1)[1].split("<details", 1)[0]
    cells = re.findall(r'<div class="f([^"]*)">\s*<(?:label[^>]*|span)>([^<]+)', grid)
    assert cells == [
        (" editor-title", "Başlık"), ("", "Tür"), ("", "Proje"), ("", "Doğrulama"),
        ("", "Görünürlük"), ("", "Kaynak"), ("", "Oluşturma"), ("", "Güncelleme"),
        ("", "Etiketler"),
    ]
    for control in ("title", "project", "status", "visibility", "tags"):
        assert re.search(fr'for="note-{control}">[^<]+</label><(?:input|select)\b', grid)
    css = web.assets["style.css"][0].decode()
    assert re.search(r"\.fields \.editor-title\s*{\s*grid-column: 1 / -1;", css)
    assert "grid-template-columns: repeat(4, minmax(0, 1fr))" in css


def test_conflict_diff_is_escaped_bounded_and_preserves_draft(vault, panel):
    _, store = vault
    client, post, web, _ = panel
    note = create(web, "Compare", body="before")
    draft = "draft </textarea><script>draft()</script>"
    fields = identity(note) | {"title": note.title, "type": "note", "source": "user", "body": draft}
    current = store.update(note.path, expected_revision=note.revision, content="<img> current")
    conflict = post("/editor", fields)
    assert conflict.status_code == 409
    assert 'name="recovery" value="diff"' in conflict.text and "Farkı gör" in conflict.text
    assert 'name="recovery" value="copy"' in conflict.text and "Yeni not olarak kaydet" in conflict.text

    assert client.post("/editor", data=fields | {"recovery": "diff"},
                       headers={"Origin": ORIGIN}).status_code == 403
    current = store.update(note.path, expected_revision=current.revision, content="<img> newer")
    comparison = post("/editor", fields | {"recovery": "diff"})
    assert comparison.status_code == 200 and "Taslak farkı" in comparison.text
    assert "-&lt;img&gt; newer" in comparison.text and "+draft &lt;/textarea&gt;" in comparison.text
    assert "<script>draft()" not in comparison.text
    assert re.search(r'<textarea[^>]+>\s*draft &lt;/textarea&gt;', comparison.text)
    assert store.read(note.path) == current

    oversized = post("/editor", fields | {"recovery": "diff", "body": "draft\n" * 1001})
    assert oversized.status_code == 200 and "metin çok uzun" in oversized.text
    assert "Taslak farkı" not in oversized.text and "draft\n" * 1001 in oversized.text
    oversized = post("/editor", fields | {"recovery": "diff", "body": "é" * (65 * 1024)})
    assert "metin çok uzun" in oversized.text
    assert post("/editor", fields | {"recovery": "diff", "body": "x" * (2 * 1024 * 1024)}
                ).status_code == 403
    store.update(note.path, expected_revision=current.revision, content="x" * (2 * 1024 * 1024))
    oversized_file = post("/editor", fields | {"recovery": "diff"})
    assert oversized_file.status_code == 200 and "dosya çok büyük" in oversized_file.text
    assert "draft &lt;/textarea&gt;" in oversized_file.text
    assert 'data-form-limit="2097152"' in oversized_file.text
    assert "Kayıt artık bu konumda bulunmuyor." not in oversized_file.text
    assert re.search(r'href="(/editor\?dosya=[^"]+)">Vazgeç</a>', oversized_file.text)
    assert "Diğer sürümü yükle" in oversized_file.text


def test_conflict_diff_normalizes_textarea_line_endings(panel):
    _, post, web, _ = panel
    note = create(web, "Compare line endings", body="same one\nsame two\nbefore\n")
    form = identity(note) | {"title": note.title, "type": "note", "recovery": "diff"}
    unchanged = post("/editor", form | {"body": "same one\r\nsame two\r\nbefore\r\n"})
    assert "Markdown metinleri aynı." in unchanged.text
    changed = post("/editor", form | {"body": "same one\r\nsame two\r\nafter\r\n"})
    assert "-before\n+after\n" in changed.text
    assert "\n-same" not in changed.text and "\n+same" not in changed.text
    missing_newline = post("/editor", form | {"body": "same one\r\nsame two\r\nbefore"})
    assert "Satır sonu yok" in missing_newline.text


@pytest.mark.parametrize("recovery, status", [("", 409), ("copy", 422)])
def test_oversized_editor_error_reads_are_bounded(vault, panel, monkeypatch, recovery, status):
    _, store = vault
    _, post, web, _ = panel
    note = create(web, "Grown on disk", body="before")
    current = store.update(note.path, expected_revision=note.revision, content="x" * (2 * 1024**2))
    read_bytes = web.service.store.read_bytes
    limits = []

    def tracked_read(path, *, limit=None):
        limits.append(limit)
        return read_bytes(path, limit=limit)

    monkeypatch.setattr(web.service.store, "read_bytes", tracked_read)
    form = identity(note) | {
        "title": "" if recovery == "copy" else note.title,
        "type": "note", "body": "my draft", "recovery": recovery,
    }
    result = post("/editor", form)
    assert limits and all(limit == 2 * 1024**2 for limit in limits)
    assert result.status_code == status and "my draft" in result.text
    assert "dosya çok büyük" in result.text and "Diğer sürümü yükle" in result.text
    assert store.read(note.path) == current


@pytest.mark.parametrize("status", ["verified", "superseded"])
def test_conflict_copy_preserves_draft_as_distinct_note(vault, panel, status):
    _, store = vault
    client, post, web, hx = panel
    note = create(web, "Working draft", body="before")
    current = store.update(note.path, expected_revision=note.revision, content="current")
    form = identity(note) | {
        "title": note.title, "type": "note", "visibility": "private",
        "source": "codex", "status": status, "tags": "draft, preserved",
        "body": "\nMy draft\n\n", "recovery": "copy",
    }
    assert client.post("/editor", data=form, headers={"Origin": ORIGIN}).status_code == 403
    denied = post("/editor", form | {"body": "password: dummy-only-test", "visibility": "normal"})
    assert denied.status_code == 422 and "Hassas veri filtresi" in denied.text
    assert "password: dummy-only-test" in denied.text and "Yeni not olarak kaydet" in denied.text
    assert post("/editor", form | {"body": "x" * (2 * 1024 * 1024)}).status_code == 403
    assert list(store.active_paths()) == [note.path]

    copied = post("/editor", form)
    assert copied.status_code == (204 if hx else 303)
    assert "working-draft-2.md" in destination(copied)
    duplicate = store.read(note.path.with_name("working-draft-2.md"))
    assert duplicate.id != note.id and duplicate.content == form["body"]
    assert duplicate.visibility == "private" and duplicate.metadata["tags"] == ["draft", "preserved"]
    assert duplicate.metadata["status"] == status and duplicate.metadata["source"] == "user"
    assert store.read(note.path) == current


def test_new_note_collision_preferences_and_budget(vault, panel):
    _, store = vault
    client, post, web, hx = panel
    assert client.get("/yeni-not?tur=preference").status_code == 200
    form = {"title": "Fictional rule", "type": "preference", "pinned": "1", "body": "Rule " * 400}
    first = post("/yeni-not", form)
    second = post("/yeni-not", form | {"body": "A shorter preference.", "pinned": ""})
    assert first.status_code == second.status_code == (204 if hx else 303)
    assert "aynı adlı dosya" in client.get(destination(second)).text
    one = store.read("personal/fictional-rule.md")
    two = store.read("personal/fictional-rule-2.md")
    assert one.pinned and not two.pinned and one.content != two.content
    personal = client.get("/kisisel?butce=500").text
    assert " / 200" in personal and "1 sabit kural bütçeye sığmadı" in personal
    assert "Sabitlemeyi kaldır" in personal and "Düzenle" in personal

    unpin = post("/eylem/unpin", identity(one) | {"view": "preference"})
    pin = post("/eylem/pin", identity(two) | {"view": "preference"})
    assert unpin.status_code == pin.status_code == (200 if hx else 303)
    if hx:
        assert 'id="personal-content"' in pin.text
        assert 'id="sidebar-links" hx-swap-oob="true"' in pin.text
    assert store.read(two.path).pinned and not store.read(one.path).pinned
    assert len(web.data.pinned(None, 500)[0]) == 1


def test_row_actions_and_sidebar(vault, panel):
    _, store = vault
    client, post, web, hx = panel
    note = create(web, "Tracked decision", "decision", "tracked detail")
    assert 'hx-post="/eylem/verify"' in client.get("/").text
    response = post("/eylem/verify", identity(note) | {"view": "home"})
    assert response.status_code == (200 if hx else 303)
    if hx:
        assert 'class="rec is-ok"' in response.text and 'hx-swap-oob="true"' in response.text
    verified = store.read(note.path)
    assert verified.metadata["status"] == "verified"
    assert post("/eylem/unverify", identity(verified) | {"view": "editor"}).status_code == (
        204 if hx else 303
    )
    note = store.read(note.path)
    assert note.metadata["status"] == "unverified"
    assert post("/eylem/archive", identity(note) | {"view": "editor"}).status_code == (
        204 if hx else 303
    )
    archive = store.read(Path("archive") / note.path)
    assert web.data.counts()["archive"] == 1 and not web.agent_service.search("tracked")
    assert 'hx-post="/eylem/restore"' in client.get("/arsiv").text
    restored = post("/eylem/restore", identity(archive) | {"view": "archive"})
    assert restored.status_code == (200 if hx else 303)
    if hx:
        assert 'id="archive-count" hx-swap-oob="true">0 kayıt' in restored.text
    assert web.data.counts()["archive"] == 0 and web.agent_service.search("tracked")
    note = store.read(note.path)
    assert post("/eylem/trash", identity(note) | {"view": "editor"}).status_code == 422
    moved = post("/eylem/trash", identity(note) | {"view": "editor", "reason": "Duplicate"})
    assert moved.status_code == (204 if hx else 303)
    trash = next(store.note_paths(Path(".trash")))
    trashed = store.read(trash)
    assert trashed.metadata["forgotten_reason"] == "Duplicate"
    assert web.data.counts()["trash"] == 1 and not web.agent_service.search("tracked")
    restored = post("/eylem/restore", identity(trashed) | {"view": "trash"})
    assert restored.status_code == (200 if hx else 303)
    if hx:
        assert 'Çöp kutusu<span class="count">0' in restored.text
    assert web.data.counts()["trash"] == 0 and store.read(note.path).id == note.id


def test_review_approve_reject_and_bulk(vault, panel):
    _, store = vault
    client, post, web, hx = panel
    note, rejected, other = [
        create(web, title, body="review item", directory="inbox/review")
        for title in ("Review one", "Review two", "Review three")
    ]
    review = client.get("/gelen-kutusu")
    assert 'hx-swap="outerHTML"' in review.text and 'name="destination"' in review.text
    assert not web.agent_service.search("review item")
    approved = post("/eylem/approve", identity(note) | {
        "view": "review", "destination": "knowledge",
    })
    assert approved.status_code == (200 if hx else 303)
    assert store.read(Path("knowledge") / note.path.name).metadata["status"] == "verified"
    assert web.agent_service.search("review item")
    rejected_post = post("/eylem/trash", identity(rejected) | {
        "view": "review", "reason": "Duplicate",
    })
    assert rejected_post.status_code == (200 if hx else 303)
    if hx:
        assert 'Çöp kutusu<span class="count">1' in rejected_post.text
        assert 'class="count attn">1' in rejected_post.text
    bulk = post("/eylem/approve-selected", {
        "view": "review", f"selection-{row_key({'path': str(other.path)})}": other.revision,
    })
    assert bulk.status_code == (204 if hx else 303)
    assert web.data.counts()["review"] == 0
    assert "Gelen kutusu boş" in client.get("/gelen-kutusu").text


def test_permanent_delete_and_exact_bulk_phrase(vault, panel):
    config, store = vault
    client, post, web, hx = panel
    active = create(web, "Keep me", body="audit-excluded-content")
    assert post("/eylem/delete", identity(active) | {"view": "trash"}).status_code == 422
    assert client.get("/eylem/delete", params=identity(active)).status_code == 405
    assert store.read(active.path) == active
    old = [create(web, f"To be deleted {i}", body="audit-excluded-content") for i in range(3)]
    for note in old:
        assert post("/eylem/trash", identity(note) | {
            "view": "editor", "reason": "Duplicate",
        }).status_code in {204, 303}
    trashed = [store.read(path) for path in sorted(store.note_paths(Path(".trash")))]
    page = client.get("/cop-kutusu").text
    assert "Kalıcı olarak silinsin mi?" in page and "3 notu sil" in page
    assert post("/eylem/delete", identity(trashed[0]) | {"view": "archive"}).status_code == 422
    assert post("/eylem/delete", identity(trashed[0]) | {"view": "trash"}).status_code == (
        200 if hx else 303
    )
    web.limits.clear()
    path = "/eylem/empty"
    data = {"view": "trash", "snapshot": web.data.trash_snapshot()[1]}
    for phrase in ("2 notu sil ", "2 NOTU SIL", "3 notu sil"):
        assert post(path, data | {"phrase": phrase}).status_code == 422
    # The rate limiter covers unsuccessful destructive requests too.
    assert post(path, data | {"phrase": "2 notu sil", "snapshot": "stale"}).status_code == 422
    assert len(list(store.note_paths(Path(".trash")))) == 2
    response = post(path, data | {"phrase": "2 notu sil"})
    assert response.status_code == (204 if hx else 303)
    assert not list(store.note_paths(Path(".trash"))) and web.data.counts()["trash"] == 0
    assert all(not web.data.detail(str(note.path)) for note in trashed)
    log = (config.state_dir / "panel-audit.log").read_text()
    entries = [json.loads(line) for line in log.splitlines()]
    assert len(entries) == 3 and {entry["note_id"] for entry in entries} == {
        note.id for note in old
    }
    assert all(set(entry) == {"time", "action", "note_id"} for entry in entries)
    assert all(entry["action"] == "permanent_delete" for entry in entries)
    assert "audit-excluded-content" not in log and "Duplicate" not in log


def test_file_actions_collision_inbound_preview_and_export(vault, panel, tmp_path):
    config, store = vault
    client, post, web, hx = panel
    note = create(web, "Original file", directory="knowledge")
    create(web, "Collision", directory="knowledge")
    other = create(web, "Inbound", body="See [[Original file]] and [[knowledge/original-file.md]].")
    selected = client.get("/dosyalar", params={"dizin": "knowledge", "sec": note.path})
    assert "1 not bu nota bağlanıyor" in selected.text and "Inbound" in selected.text
    rename = {"view": "files", "folder": "knowledge"} | identity(note)
    failure = post("/eylem/rename", rename | {"destination": "collision.md"})
    assert failure.status_code == 409 and "aynı adlı dosya" in failure.text
    assert "collision-2.md" in failure.text
    moved = post("/eylem/rename", rename | {"destination": "new-file.md"})
    assert moved.status_code == (204 if hx else 303)
    new = store.read("knowledge/new-file.md")
    assert new.id == note.id and not (config.data_root / note.path).exists()
    assert post("/eylem/folder", {"view": "files", "destination": "examples"}).status_code == (
        204 if hx else 303
    )
    assert (config.data_root / "examples").is_dir()
    assert post("/eylem/move", identity(new) | {
        "view": "files", "folder": "knowledge", "destination": "examples",
    }).status_code == (204 if hx else 303)
    assert store.read("examples/new-file.md").id == note.id
    assert store.read(other.path) == other

    outside = tmp_path / "outside.md"
    outside.write_text("outside sentinel")
    (config.data_root / "linked.md").symlink_to(outside)
    (config.data_root / "outside").symlink_to(tmp_path, target_is_directory=True)
    (config.data_root / "plain.txt").write_text("not Markdown")
    (config.data_root / "credentials.md").write_text("password: dummy-only-test")
    bearer = token(config.state_dir)
    (config.data_root / "bearer.md").write_text(bearer)
    os.link(config.state_dir / "mcp.token", config.data_root / "linked-token.md")
    for path, fields in (
        ("rename", {"destination": "../../escape.md"}),
        ("rename", {"destination": "sub/escape.md"}),
        ("rename", {"destination": "/tmp/escape.md"}),
        ("move", {"destination": "../outside"}),
        ("move", {"destination": "outside"}),
        ("folder", {"destination": "../escape"}),
        ("folder", {"destination": "escape", "folder": "outside"}),
        ("folder", {"destination": "escape", "folder": "../outside"}),
    ):
        assert post("/eylem/" + path, identity(store.read("examples/new-file.md")) |
                    {"view": "files"} | fields).status_code == 422
    assert outside.read_text() == "outside sentinel"
    assert not (tmp_path / "escape").exists()
    assert client.get("/dosyalar/disari-aktar?path=../../outside.md").status_code == 400
    response = client.get("/dosyalar/disari-aktar")
    assert response.status_code == 200 and response.headers["content-type"] == "application/zip"
    with ZipFile(io.BytesIO(response.content)) as archive:
        assert set(archive.namelist()) == {
            "examples/new-file.md", "inbox/ınbound.md", "knowledge/collision.md",
        }
        assert archive.read("examples/new-file.md") == (config.data_root / "examples/new-file.md").read_bytes()


def test_folder_move_and_rename_updates_both_indexes(vault, panel, tmp_path):
    config, store = vault
    client, post, web, hx = panel
    # Disable the watcher to verify that the request reconciles both paths before returning.
    web.watcher.stop()
    note = create(web, "Folder move note", directory="lore/subfolder", body="Folder move search")
    pointer = create(web, "Pointer", body="[[lore/subfolder/folder-move-note.md]]")
    old_bytes = (config.data_root / note.path).read_bytes()
    hidden = config.data_root / "lore/.hidden"
    hidden.write_text("keep hidden file")
    store.create_folder("lore/empty-child")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "outside.md").write_text("unindexed")
    (hidden.parent / "linked").symlink_to(outside, target_is_directory=True)
    page = client.get("/dosyalar", params={"dizin": "lore"}).text
    assert 'href="#klasoru-tasi"' in page and 'action="/eylem/move-folder"' in page
    assert "Dosya yolu içeren not bağlantıları bozulabilir." in page

    status = 204 if hx else 303
    moved = post("/eylem/move-folder", {
        "view": "files", "folder": "lore", "destination": "projects/lore",
    })
    assert moved.status_code == status
    assert "dizin=projects%2Flore" in destination(moved)
    assert not (config.data_root / "lore").exists()
    moved_path = Path("projects") / note.path
    assert (config.data_root / moved_path).read_bytes() == old_bytes
    assert store.read(moved_path).id == note.id
    assert (config.data_root / "projects/lore/.hidden").read_text() == "keep hidden file"
    assert (config.data_root / "projects/lore/empty-child").is_dir()
    assert (config.data_root / "projects/lore/linked").is_symlink()
    assert store.read(pointer.path) == pointer
    assert web.data.detail(str(note.path)) is None
    assert web.data.detail(str(moved_path))["id"] == note.id
    assert web.data.detail(str(moved_path))["project"] == "lore"
    assert web.data.detail("projects/lore/linked/outside.md") is None
    assert web.agent_service.read(note.id).path == moved_path
    assert "projects/lore/empty-child" in web.data.folder_paths()
    assert "lore/subfolder" not in web.data.folder_paths()
    assert 'href="/dosyalar?dizin=projects%2Flore%2Fempty-child"' in client.get(destination(moved)).text
    assert "/editor?dosya=projects%2Flore" in client.get("/arama?q=Folder+move+search").text

    renamed = post("/eylem/move-folder", {
        "view": "files", "folder": "projects/lore", "destination": "projects/renamed",
    })
    assert renamed.status_code == status
    assert "dizin=projects%2Frenamed" in destination(renamed)
    renamed_path = Path("projects/renamed/subfolder/folder-move-note.md")
    assert web.agent_service.read(note.id).path == renamed_path
    assert web.data.detail(str(moved_path)) is None
    assert web.data.detail(str(renamed_path))["id"] == note.id
    assert "lore" not in web.data.projects()
    assert web.data.projects()["renamed"]["notes"] == 1
    assert web.agent_service.search("Folder move search", project="renamed")[0]["id"] == note.id
    assert not web.agent_service.search("Folder move search", project="lore")
    assert (config.data_root / renamed_path).read_bytes() == old_bytes


def test_move_mcp_note_inherits_project_from_panel_destination(vault, panel):
    config, store = vault
    client, post, web, hx = panel
    web.watcher.stop()
    created = client_call(client, token(config.state_dir), "tools/call", name="create_note",
                          arguments={"title": "Moved decision", "type": "decision",
                                     "content": "Decision for the checkout."})
    assert not created.json()["result"].get("isError")
    note = store.read(web.agent_service.search("checkout")[0]["path"])
    assert note.metadata["project"] is None
    store.create_folder("projects/lore")
    moved = post("/eylem/move", identity(note) | {
        "view": "files", "folder": str(note.path.parent), "destination": "projects/lore",
    })
    assert moved.status_code == (204 if hx else 303)
    assert store.read(Path("projects/lore") / note.path.name).metadata["project"] is None
    assert "Moved decision" in client.get("/proje-detay?proje=lore").text
    assert "Moved decision" in web.agent_service.get_context(project="lore")["context"]


def test_startup_reprojects_project_membership_in_both_indexes(vault):
    config, store = vault
    directory = "projects/lore"
    decision = store.create("Inherited decision", "decision", "Project needle", directory=directory)
    preference = store.create(
        "Inherited preference", "preference", "Project needle", directory=directory, project=" \t",
    )
    fact = store.create("Inherited fact", "fact", "Project needle", directory=directory, project="")
    omitted = store.create("Inherited note", content="Project needle", directory=directory)
    (config.data_root / omitted.path).write_bytes(
        serialize({key: value for key, value in omitted.metadata.items() if key != "project"},
                  omitted.content)
    )
    explicit = store.create(
        "Explicit project", "decision", "Project needle", directory=directory, project="override",
    )
    store.create("Completed task", "task", directory=directory, task_status="done")
    store.create("Superseded summary", "summary", directory=directory, status="superseded")
    service = Service(config)
    panel_data = PanelData(service)
    panel_data.reconcile()
    # Simulate a previous version's rows with current file signatures.
    with closing(service.index._connect()) as db, db:
        db.execute("UPDATE notes SET project = NULL, context_project = NULL WHERE project = 'lore'")
        db.execute("PRAGMA user_version = 0")
    with closing(panel_data._connect()) as db, db:
        db.execute("UPDATE files SET project = '' WHERE project = 'lore'")
        db.execute("PRAGMA user_version = 0")

    app = create_app(config)
    web = app.state.panel
    secret, _, _ = web.credentials.configure()
    with TestClient(app, base_url=ORIGIN, follow_redirects=False) as client:
        field = csrf(client.get("/giris"))
        assert client.post(
            "/giris", data={"csrf": field, "code": totp_code(secret, int(time()) // 30)},
            headers={"Origin": ORIGIN},
        ).status_code == 303
        detail = client.get("/proje-detay?proje=lore").text
        assert 'Kararlar <span class="count">1</span>' in detail
        assert 'Notlar <span class="count">5</span>' in detail
        for title in ("Inherited decision", "Inherited preference", "Inherited fact",
                      "Inherited note", "Completed task", "Superseded summary"):
            assert title in detail
        assert "Explicit project" not in detail
        assert "Explicit project" in client.get("/proje-detay?proje=override").text
        filtered = client.get("/arama", params={"q": "needle", "project": "lore"}).text
        assert "Inherited fact" in filtered and "Explicit project" not in filtered

        agent = web.agent_service
        assert {row["id"] for row in agent.search("needle", project="lore")} == {
            decision.id, preference.id, omitted.id, fact.id,
        }
        assert [row["id"] for row in agent.search("needle", project="override")] == [explicit.id]
        assert {row["name"]: row["note_count"] for row in agent.list_projects()} == {
            "lore": 5, "override": 1,
        }
        context = agent.get_context(project="lore")["context"]
        assert "Inherited decision" in context and "Inherited preference" in context
        assert "Explicit project" not in context
        assert "Inherited decision" not in agent.get_context(project="override")["context"]
        assert "Inherited preference" not in agent.get_context()["context"]


def test_folder_delete_requires_confirmation_and_an_empty_directory(vault, panel):
    config, store = vault
    client, post, web, hx = panel
    web.watcher.stop()
    store.create_folder("work")
    web.service.panel_folder("work", "empty")
    path = config.data_root / "work/empty"
    page = client.get("/dosyalar", params={"dizin": "work/empty"}).text
    assert 'href="#klasoru-sil"' in page and "Klasör silinsin mi?" in page
    assert 'id="klasoru-sil"' in page and 'name="confirm" value="delete"' in page
    assert "work/empty" in web.data.folder_paths()
    form = {"view": "files", "folder": "work/empty"}
    assert post("/eylem/delete-folder", form).status_code == 422

    confirmed = form | {"confirm": "delete"}
    (path / ".hidden").write_text("keep")
    blocked = post("/eylem/delete-folder", confirmed)
    assert blocked.status_code == 409 and "Yalnızca boş klasörler silinebilir." in blocked.text
    assert (path / ".hidden").read_text() == "keep"
    (path / ".hidden").unlink()
    (path / "empty-child").mkdir()
    assert post("/eylem/delete-folder", confirmed).status_code == 409
    (path / "empty-child").rmdir()
    assert "work/empty" in web.data.folder_paths()
    removed = post("/eylem/delete-folder", confirmed)
    assert removed.status_code == (204 if hx else 303)
    assert destination(removed) == "/dosyalar?dizin=work"
    assert not path.exists()
    assert "work/empty" not in web.data.folder_paths()
    assert 'dizin=work%2Fempty' not in client.get(destination(removed)).text


def test_folder_actions_reject_protected_paths_symlinks_and_existing_targets(vault, panel, tmp_path):
    config, store = vault
    client, post, _, _ = panel
    outside = tmp_path / "outside"
    (outside / "empty").mkdir(parents=True)
    (config.data_root / "external").symlink_to(outside, target_is_directory=True)
    for folder in ("source", "source/child", "existing", "empty"):
        store.create_folder(folder)
    (config.data_root / "file").write_text("keep")
    (config.data_root / "broken").symlink_to(outside / "missing")
    for folder in ("", ".", "..", str(config.data_root), "archive", "projects", "daily", "people",
                   "knowledge", "personal", "inbox", "inbox/review", ".trash", "external",
                   "external/empty", "file", "broken"):
        form = {"view": "files", "folder": folder}
        assert post("/eylem/delete-folder", form | {"confirm": "delete"}).status_code == 422, folder
        assert post("/eylem/move-folder", form | {"destination": "new"}).status_code == 422, folder
    for folder in ("projects", "knowledge", "external", "external/empty"):
        page = client.get("/dosyalar", params={"dizin": folder}).text
        assert 'href="#klasoru-sil"' not in page and 'href="#klasoru-tasi"' not in page

    for target, status in (
        ("existing", 409), ("file", 409), ("broken", 409), ("external", 409),
        ("../escape", 422), (str(outside), 422), ("external/new", 422), ("source/child/new", 422),
        ("missing/parent", 422), ("archive", 422), (".trash/empty", 422),
    ):
        response = post("/eylem/move-folder", {
            "view": "files", "folder": "source", "destination": target,
        })
        assert response.status_code == status, target
    assert (config.data_root / "source/child").is_dir()
    assert (config.data_root / "existing").is_dir()
    assert (config.data_root / "file").read_text() == "keep"
    assert (config.data_root / "broken").is_symlink()
    assert (config.data_root / "external").is_symlink()
    assert list(outside.iterdir()) == [outside / "empty"]
    assert not (config.data_root / "new").exists()


@pytest.mark.parametrize("area", ["archive", "inbox/review"])
@pytest.mark.parametrize("operation", ["move-in", "move-out", "delete"])
def test_folder_actions_protect_workflow_subtrees(vault, panel, area, operation):
    config, store = vault
    client, post, web, _ = panel
    protected = f"{area}/batch"
    note = create(web, "Workflow note", directory=protected) if operation != "delete" else None
    if note is None:
        store.create_folder(protected)
    store.create_folder("work")
    endpoint, fields = {
        "move-in": ("move-folder", {"folder": "work", "destination": f"{area}/work"}),
        "move-out": ("move-folder", {"folder": protected, "destination": "knowledge/batch"}),
        "delete": ("delete-folder", {"folder": protected, "confirm": "delete"}),
    }[operation]
    response = post(f"/eylem/{endpoint}", {"view": "files", **fields})
    assert response.status_code == 422 and "yerleşik klasörleri" in response.text
    assert (config.data_root / protected).is_dir()
    assert (config.data_root / "work").is_dir()
    assert not (config.data_root / "knowledge/batch").exists()
    assert not (config.data_root / area / "work").exists()
    if note is not None:
        assert store.read(note.path) == note
        assert not web.agent_service.search("Workflow note")
    page = client.get("/dosyalar", params={"dizin": protected}).text
    assert 'href="#klasoru-tasi"' not in page and 'href="#klasoru-sil"' not in page


@pytest.mark.parametrize(("action", "modal", "message"), [
    ("move-folder", "klasoru-tasi", "Hedefte aynı adlı bir dosya veya klasör var."),
    ("delete-folder", "klasoru-sil", "Yalnızca boş klasörler silinebilir."),
])
def test_folder_operation_error_is_inside_dismissible_modal(vault, panel, action, modal, message):
    config, store = vault
    client, post, _, hx = panel
    store.create_folder("work")
    store.create_folder("taken")
    (config.data_root / "work/.hidden").touch()
    response = post(f"/eylem/{action}", {
        "view": "files", "folder": "work", "destination": "taken", "confirm": "delete",
    })
    assert response.status_code == 409
    if hx:
        assert response.headers.get("hx-retarget") == "#folder-actions"
    dialog = response.text.split(f'id="{modal}"', 1)[1].split('<div class="modal', 1)[0]
    assert message in dialog and 'role="alert"' in dialog
    assert 'href="/dosyalar?dizin=work">Vazgeç</a>' in dialog
    assert 'class="modal show"' not in client.get("/dosyalar?dizin=work").text
    if action == "move-folder":
        assert 'value="taken"' in dialog


def test_top_level_folder_delete_redirects_to_clean_root_url(vault, panel):
    config, store = vault
    _, post, _, hx = panel
    store.create_folder("empty")
    result = post("/eylem/delete-folder", {"view": "files", "folder": "empty", "confirm": "delete"})
    assert result.status_code == (204 if hx else 303)
    assert destination(result) == "/dosyalar"
    assert not (config.data_root / "empty").exists()


def mapping_fields(response):
    return {
        name: unescape(value) for name, value in re.findall(
            r'name="(mapping_draft|project_[0-9]+)" value="([^"]*)"', response.text,
        )
    }


def mapping_action(post, page, action, **fields):
    return post("/ayarlar", {
        "budget": "4000", "mode": "basic", **mapping_fields(page), **fields,
        "mapping_action": action,
    })


def test_settings_validation_and_runtime_budget(vault, panel):
    config, _ = vault
    client, post, web, hx = panel
    folder = web.folder_picker.home / "checkout"
    folder.mkdir()
    page = mapping_action(post, client.get("/ayarlar"), "add")
    picked = mapping_action(post, page, "select:0:checkout")
    assert mapping_fields(picked)["project_0"] == "checkout"
    form = mapping_fields(picked) | {"budget": "500", "mode": "local", "project_0": "examples"}
    for bad in (
        {"budget": "499"}, {"budget": "32001"}, {"budget": "1.0"},
        {"mode": "remote"}, {"project_0": "../name"}, {"project_0": ""},
    ):
        assert post("/ayarlar", form | bad).status_code == 422
    saved = post("/ayarlar", form | {"host": "0.0.0.0", "totp": "off"})
    assert saved.status_code == (204 if hx else 303)
    assert "Yeniden başlatma gerekir" in client.get(destination(saved)).text
    loaded = load_config(config.config_path)
    assert loaded.context_budget == 500 and loaded.search_mode == "local"
    assert loaded.projects == (ProjectMapping("examples", (folder,)),)
    assert loaded.host == config.host and loaded.allowed_hosts == config.allowed_hosts
    assert web.agent_service.config.context_budget == 500
    context = client_call(client, token(config.state_dir), "tools/call", name="get_context",
                          arguments={"cwd": str(folder)})
    assert "Lore context for examples" in context.text
    assert " / 200" in client.get("/kisisel").text


def test_mapping_picker_only_lists_visible_real_directories(panel, tmp_path):
    client, post, web, _ = panel
    home = web.folder_picker.home
    repo = home / "work & code"
    repo.mkdir()
    (repo / ".git").mkdir()
    (repo / "child").mkdir()
    worktree = home / "worktree"
    worktree.mkdir()
    (worktree / ".git").write_text("gitdir: PRIVATE-GIT-CONTENT")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "private-directory").mkdir()
    (home / "link-out").symlink_to(outside, target_is_directory=True)
    (home / "link-in").symlink_to(repo, target_is_directory=True)
    (home / ".hidden").mkdir()
    (home / "secret-file").write_text("PRIVATE-FILE-CONTENT")
    projects = web.config.data_root / "projects"
    (projects / "existing-project").mkdir(parents=True)
    (projects / "not-a-project").write_text("file")

    page = mapping_action(post, client.get("/ayarlar"), "add", budget="7600")
    assert page.status_code == 200
    assert page.text.count('class="chip">Git') == 2
    assert 'value="browse:0:work &amp; code"' in page.text
    assert '<li role="option">existing-project</li>' in page.text
    for secret in ("link-out", "link-in", ".hidden", "secret-file", "private-directory",
                   "not-a-project", "PRIVATE-GIT-CONTENT", "PRIVATE-FILE-CONTENT"):
        assert secret not in page.text
    for path in ("..", "../outside", "work & code/../worktree", "//", str(outside),
                 "link-out", "link-out/private-directory", "link-in", ".hidden", "secret-file"):
        for action in ("browse", "select"):
            rejected = mapping_action(post, page, f"{action}:0:{path}")
            assert rejected.status_code == 422
            assert "private-directory" not in rejected.text

    opened = mapping_action(post, page, "browse:0:work & code", budget="7600")
    assert "Ev dizini" in opened.text and 'aria-current="location">work &amp; code' in opened.text
    assert 'value="browse:0:work &amp; code/child"' in opened.text
    assert 'value="7600"' in opened.text
    picked = mapping_action(post, opened, "select:0:work & code")
    assert mapping_fields(picked)["project_0"] == repo.name
    input_tag = re.search(r'<input type="text" id="project-0"[^>]*>', picked.text)[0]
    assert 'list=' not in input_tag and 'role=' not in input_tag
    assert 'id="project-0-options" role="listbox"' in picked.text
    assert 'aria-labelledby="project-0-label" hidden' in picked.text
    assert 'class="btn sm danger" name="mapping_action" value="remove:0"' in picked.text
    assert f'class="mapping-path" title="{str(repo).replace("&", "&amp;")}"' in picked.text
    assert f'<strong>work &amp; code</strong><span>{home}</span>' in picked.text
    assert '<use href="#i-move"/></svg>Klasörü değiştir' in picked.text
    assert not web.saved_config.projects

    draft = mapping_fields(picked)
    tampered = draft | {"mapping_draft": draft["mapping_draft"].replace(repo.name, "link-out")}
    assert post("/ayarlar", tampered | {"budget": "4000", "mode": "basic"}).status_code == 422
    repo.rename(home / "moved")
    repo.symlink_to(outside, target_is_directory=True)
    assert post("/ayarlar", draft | {"budget": "4000", "mode": "basic"}).status_code == 422
    assert not web.saved_config.projects
    assert client.post(
        "/ayarlar", data={"mapping_action": "add"}, headers={"Origin": ORIGIN},
    ).status_code == 403
    client.cookies.clear()
    response = client.post("/ayarlar", data=draft | {"mapping_action": "add"},
                           headers={"Origin": ORIGIN})
    assert response.status_code == 303 and response.headers["location"] == "/giris"


def test_mapping_save_preserves_unavailable_paths_and_rejects_stale_form(vault, panel, tmp_path):
    config, _ = vault
    client, post, web, hx = panel
    home = web.folder_picker.home
    outside = tmp_path / "outside"
    outside.mkdir()
    missing = home / "missing"
    existing = (ProjectMapping("old", (outside, missing)),)
    with config.config_path.open("a") as file:
        file.write(f'\n[[projects]]\nname = "old"\npaths = [{json.dumps(str(outside))}, '
                   f'{json.dumps(str(missing))}]\n')
    (home / "new").mkdir()

    page = client.get("/ayarlar")
    assert str(outside) in page.text and "Ev dizini dışında" in page.text
    assert str(missing) in page.text and "Dizin bulunamadı veya erişilemiyor" in page.text
    added = mapping_action(post, page, "add")
    picked = mapping_action(post, added, "select:2:new")
    saved = post("/ayarlar", mapping_fields(picked) | {"budget": "4000", "mode": "basic"})
    assert saved.status_code == (204 if hx else 303)
    expected = (*existing, ProjectMapping("new", (home / "new",)))
    assert load_config(config.config_path).projects == expected

    stale = mapping_fields(page) | {"budget": "4000", "mode": "basic"}
    assert post("/ayarlar", stale).status_code == 409
    assert load_config(config.config_path).projects == expected
    page = client.get("/ayarlar")
    removed = mapping_action(post, page, "remove:0")
    saved = post("/ayarlar", mapping_fields(removed) | {"budget": "4000", "mode": "basic"})
    assert saved.status_code == (204 if hx else 303)
    assert load_config(config.config_path).projects == (ProjectMapping("old", (missing,)), expected[1])


def test_mapping_picker_limits_directory_listing(panel, monkeypatch):
    client, post, web, _ = panel
    monkeypatch.setattr("lore.web.folder_picker.LIST_LIMIT", 3)
    for index in range(8):
        (web.folder_picker.home / f"folder-{index}").mkdir()
    page = mapping_action(post, client.get("/ayarlar"), "add")
    assert "Sonraki klasörler" in page.text
    assert len(re.findall(r'value="browse:0:folder-[0-9]+"', page.text)) == 3


def test_settings_preserve_external_project_changes(vault, panel):
    config, _ = vault
    client, post, web, hx = panel
    stale = mapping_fields(client.get("/ayarlar"))
    with config.config_path.open("a") as file:
        file.write('\n[[projects]]\nname = "external"\npaths = ["home/checkout"]\n')
    settings = {"budget": "6000", "mode": "basic"}
    assert post("/ayarlar", settings | stale).status_code == 409

    fresh = mapping_fields(client.get("/ayarlar"))
    assert fresh["project_0"] == "external"
    assert post("/ayarlar", settings | fresh).status_code == (204 if hx else 303)
    loaded = load_config(config.config_path)
    assert loaded.context_budget == 6000
    assert loaded.projects == web.agent_service.config.projects == (
        ProjectMapping("external", (web.folder_picker.home / "checkout",)),
    )


@pytest.mark.parametrize("vault", ["path aliases"], indirect=True)
def test_unrelated_settings_preserve_original_project_paths(vault, panel, tmp_path):
    config, _ = vault
    client, post, _, hx = panel
    page = client.get("/ayarlar")
    data = mapping_fields(page) | {"budget": "6000", "mode": "basic"}
    assert post("/ayarlar", data).status_code == (204 if hx else 303)
    saved = tomllib.loads(config.config_path.read_text())
    assert saved["projects"][0]["paths"] == ["~/alias", "target"]
    other_target = tmp_path / "other"
    other_target.mkdir()
    alias = tmp_path / "alias"
    alias.unlink()
    alias.symlink_to(other_target, target_is_directory=True)
    assert load_config(config.config_path).projects[0].paths == (other_target, tmp_path / "target")


def test_picker_supports_symlinked_home(panel, tmp_path):
    client, post, web, _ = panel
    home = web.folder_picker.home
    checkout = home / "checkout"
    checkout.mkdir()
    home_alias = tmp_path / "home-alias"
    home_alias.symlink_to(home, target_is_directory=True)
    web.folder_picker = FolderPicker(home_alias)
    page = mapping_action(post, client.get("/ayarlar"), "add")
    assert page.status_code == 200
    assert 'value="browse:0:checkout"' in page.text
    picked = mapping_action(post, page, "select:0:checkout")
    assert f'class="mapping-path" title="{checkout}"' in picked.text
    assert not web.folder_picker.status(checkout)


def test_picker_lists_folders_regardless_of_file_scan_order(panel, monkeypatch):
    client, post, web, _ = panel
    home = web.folder_picker.home
    for index in range(5):
        (home / f"ordinary-file-{index}").touch()
    (home / "checkout").mkdir()
    # A deterministic stand-in for a filesystem that yields its files first.
    real_scandir = os.scandir

    class FilesFirst:
        def __init__(self, directory):
            self.entries = real_scandir(directory)

        def __enter__(self):
            return iter(sorted(self.entries, key=lambda entry: entry.is_dir()))

        def __exit__(self, *_):
            self.entries.close()

    monkeypatch.setattr("lore.web.folder_picker.SCAN_LIMIT", 3, raising=False)
    class PickerOS:
        def __getattr__(self, name):
            return getattr(os, name)

        scandir = FilesFirst

    monkeypatch.setattr("lore.web.folder_picker.os", PickerOS())
    page = mapping_action(post, client.get("/ayarlar"), "add")
    assert 'value="browse:0:checkout"' in page.text
    assert "ordinary-file-" not in page.text


def test_picker_pages_visible_directories_in_name_order(panel, monkeypatch):
    client, post, web, _ = panel
    monkeypatch.setattr("lore.web.folder_picker.LIST_LIMIT", 2)
    for name in ("zebra", "gamma", "Beta", "alpha", "delta"):
        (web.folder_picker.home / name).mkdir()

    def folders(page):
        return re.findall(r'value="browse:0:([A-Za-z]+)"', page.text)

    def step(page, direction):
        button = re.search(rf'value="({direction}:0:[^"]+)"', page.text)
        assert button is not None
        relative = re.search(r'name="picker_dir" value="([^"]*)"', page.text)[1]
        return mapping_action(post, page, unescape(button[1]), picker_dir=unescape(relative))

    page = mapping_action(post, client.get("/ayarlar"), "add")
    assert folders(page) == ["alpha", "Beta"]
    second = step(page, "next")
    assert folders(second) == ["delta", "gamma"]
    third = step(second, "next")
    assert folders(third) == ["zebra"]
    assert 'value="next:0:' not in third.text
    assert folders(step(third, "previous")) == ["delta", "gamma"]
    assert folders(step(second, "previous")) == ["alpha", "Beta"]


@pytest.mark.parametrize("folder", ["com.example.app", "service.v1.2", "org.example.api/checkout"])
def test_settings_accept_dotted_folder_paths(panel, folder):
    client, post, web, hx = panel
    selected = web.folder_picker.home / folder
    selected.mkdir(parents=True)
    added = mapping_action(post, client.get("/ayarlar"), "add")
    picked = mapping_action(post, added, f"select:0:{folder}")
    data = mapping_fields(picked) | {"budget": "4000", "mode": "basic"}
    assert post("/ayarlar", data).status_code == (204 if hx else 303)
    assert web.saved_config.projects == (ProjectMapping(selected.name, (selected,)),)


def test_settings_still_reject_real_tokens_in_folder_names(panel):
    client, post, web, _ = panel
    folder = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJmaWN0aW9uIn0.fake"
    (web.folder_picker.home / folder).mkdir()
    added = mapping_action(post, client.get("/ayarlar"), "add")
    picked = mapping_action(post, added, f"select:0:{folder}")
    data = mapping_fields(picked) | {"budget": "4000", "mode": "basic", "project_0": "checkout"}
    assert post("/ayarlar", data).status_code == 422
    assert not web.saved_config.projects


def test_panel_time_zone_setting_persists_and_can_reset(vault, panel):
    config, _ = vault
    client, post, web, hx = panel
    page = client.get("/ayarlar")
    assert '<option value="" selected>Sunucu saat dilimi</option>' in page.text
    assert '<optgroup label="Europe">' in page.text
    assert "data-time-zone-suggestion hidden" in page.text
    form = {"budget": "4000", "mode": "basic", "time_zone": "Europe/Istanbul"}
    assert client.post("/ayarlar", data=form, headers={"Origin": ORIGIN}).status_code == 403

    status = 204 if hx else 303
    assert post("/ayarlar", form).status_code == status
    assert load_config(config.config_path).time_zone == "Europe/Istanbul"
    assert web.config.time_zone == "Europe/Istanbul"
    assert 'value="Europe/Istanbul" selected' in client.get("/ayarlar").text
    assert "tüm saatler Europe/Istanbul, UTC+3" in client.get("/").text

    original = config.config_path.read_bytes()
    invalid = post("/ayarlar", form | {"time_zone": "Mars/Olympus"})
    assert invalid.status_code == 422 and "Saat dilimini kontrol edin." in invalid.text
    assert 'value="Europe/Istanbul" selected' in invalid.text
    assert config.config_path.read_bytes() == original
    assert web.config.time_zone == "Europe/Istanbul"
    assert post("/ayarlar", {key: val for key, val in form.items() if key != "time_zone"}
                ).status_code == status
    assert load_config(config.config_path).time_zone == "Europe/Istanbul"

    assert post("/ayarlar", form | {"time_zone": ""}).status_code == status
    assert load_config(config.config_path).time_zone is None
    assert b"time_zone" not in config.config_path.read_bytes()
    assert '<option value="" selected>' in client.get("/ayarlar").text


def test_panel_stays_usable_without_iana_data(vault, panel, monkeypatch):
    config, _ = vault
    client, post, _, _ = panel
    monkeypatch.setattr(zoneinfo, "available_timezones", lambda: set())
    page = client.get("/ayarlar").text
    assert "Sunucuda IANA saat dilimi verisi bulunamadı." in page
    assert '<option value="" selected>' in page
    assert "<optgroup" not in page
    assert client.get("/").status_code == 200
    form = {"budget": "4000", "mode": "basic", "time_zone": "UTC"}
    assert post("/ayarlar", form).status_code == 422
    assert load_config(config.config_path).time_zone is None


def test_panel_time_zone_is_shared_by_pages_and_keeps_utc_on_disk(vault, panel, monkeypatch):
    config, store = vault
    client, post, web, _ = panel
    form = {"budget": "4000", "mode": "basic", "time_zone": "America/New_York"}
    assert post("/ayarlar", form).status_code in {204, 303}
    summer = datetime(2026, 7, 1, 2, 4, 5, tzinfo=UTC)
    winter = datetime(2026, 1, 1, 2, 4, 5, tzinfo=UTC)
    monkeypatch.setattr(PanelTime, "now", lambda self: summer.astimezone(self.zone))
    fields = {"created": winter.isoformat(), "updated": summer.isoformat()}
    note = create_dated(web, "Time in the editor", "knowledge", **fields)
    create_dated(web, "A task", "task", **fields)
    create_dated(web, "A daily note", "daily", directory="daily", **fields)
    create_dated(web, "A preference", "preference", pinned=True, **fields)
    create_dated(web, "A project session", "session", project="time-test", **fields)
    create_dated(web, "Review note", directory="inbox/review", **fields)
    create_dated(web, "Archived note", directory="archive", archived_at=summer.isoformat(), **fields)
    create_dated(web, "Trashed note", directory=".trash", forgotten_at=summer.isoformat(), **fields)

    local = "30.06.2026 22:04:05"
    for path in (
        "/", "/arama", "/projeler", "/proje-detay?proje=time-test", "/dosyalar?dizin=knowledge",
        "/kisisel", "/bilgi", "/gelen-kutusu", "/arsiv", "/cop-kutusu",
    ):
        assert local in client.get(path).text, path
    tasks = client.get("/gorevler?sirala=tarih").text
    assert '<h3 class="mono">30.06.2026</h3>' in tasks and local in tasks
    assert "<time>30.06.2026</time>" in tasks
    editor = client.get("/editor", params={"dosya": note.path}).text
    assert local in editor and "31.12.2025 21:04:05" in editor
    assert f'name="created" value="{winter.isoformat()}"' in editor

    (config.state_dir / "last-backup").write_text(summer.isoformat())
    assert local in client.get("/sistem").text
    assert "tüm saatler America/New_York, UTC-4" in client.get("/").text
    monkeypatch.setattr(PanelTime, "now", lambda self: winter.astimezone(self.zone))
    assert "tüm saatler America/New_York, UTC-5" in client.get("/").text

    response = client_call(client, token(config.state_dir), "tools/call", name="read",
                           arguments={"ids": note.id})
    assert fields["updated"] in response.text and local not in response.text
    assert store.read(note.path).metadata["updated"] == fields["updated"]

    web.data.agent_saved(note, updated=True)
    saved_at = datetime.fromisoformat(web.data.latest_agent_save()["saved_at"])
    shown = saved_at.astimezone(zoneinfo.ZoneInfo("America/New_York")).strftime("%d.%m.%Y %H:%M:%S")
    assert shown in client.get("/bildirim").text
    token_path = config.state_dir / "mcp.token"
    os.utime(token_path, (summer.timestamp(), summer.timestamp()))
    assert local in client.get("/ajanlar").text


def test_panel_search_calendar_uses_dst_day_bounds(panel, monkeypatch):
    client, post, web, _ = panel
    zone = "America/New_York"
    assert post("/ayarlar", {"budget": "4000", "mode": "basic", "time_zone": zone}).status_code in {
        204, 303,
    }
    # The fall-back day spans 25 hours and is still Nov 1 after midnight UTC.
    now = datetime(2026, 11, 2, 2, tzinfo=UTC)
    monkeypatch.setattr(PanelTime, "now", lambda self: now.astimezone(self.zone))
    for title, updated in (
        ("Before local day", "2026-11-01T03:59:59Z"),
        ("First local second", "2026-11-01T04:00:00Z"),
        ("Last local second", "2026-11-02T04:59:59Z"),
        ("After local day", "2026-11-02T05:00:00Z"),
    ):
        create_dated(web, title, updated=updated)
    for params in ({"date": "0"}, {"date": "custom", "from": "2026-11-01", "to": "2026-11-01"}):
        page = client.get("/arama", params=params).text
        assert "First local second" in page and "Last local second" in page
        assert "Before local day" not in page and "After local day" not in page
    page = client.get("/arama", params={"date": "custom", "from": "", "to": "2026-11-01"}).text
    assert "Before local day" in page and "After local day" not in page


def test_token_rotation_auth_audit_and_rate_limit(vault, panel):
    config, _ = vault
    client, post, _, hx = panel
    old = token(config.state_dir)
    status = client.get("/ajanlar").text
    assert old not in status and ">var<" in status
    assert client_call(client, old).status_code == 200
    assert client.get("/ajanlar/token-yenile").status_code == 405
    assert post("/ajanlar/token-yenile").status_code == 422
    assert token(config.state_dir) == old
    response = post("/ajanlar/token-yenile", {"confirm": "rotate"})
    assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
    new = token(config.state_dir)
    assert new != old and new in response.text and old not in response.text
    assert ("<!DOCTYPE html>" in response.text) != hx
    assert client_call(client, old).status_code == 401
    assert client_call(client, new).status_code == 200
    for page in ("/ajanlar", "/ayarlar", "/", "/editor", "/bildirim"):
        body = client.get(page).text
        assert old not in body and new not in body
    audit = (config.state_dir / "panel-audit.log").read_text()
    assert old not in audit and new not in audit
    event = json.loads(audit)
    assert event["action"] == "token_rotation" and event["note_id"] is None
    for _ in range(6):
        assert post("/ajanlar/token-yenile").status_code == 422
    assert post("/ajanlar/token-yenile", {"confirm": "rotate"}).status_code == 429
    assert token(config.state_dir) == new


def test_creation_toast_only_for_mcp_creation(vault, panel):
    config, _ = vault
    client, post, web, hx = panel
    create(web, "Human note", source="codex")
    assert "Human note" not in client.get("/bildirim").text
    response = client_call(client, token(config.state_dir), "tools/call", name="create_note",
                           arguments={"title": "Agent note", "type": "note", "content": "body",
                                      "source": "codex"})
    assert response.status_code == 200 and not response.json()["result"].get("isError", False)
    toast = client.get("/bildirim").text
    assert "Agent note" in toast and "Codex az önce kaydetti" in toast
    assert 'hx-trigger="every 10s"' in toast and "Ne yazdığını gör" in toast
    note = web.service.store.read("inbox/agent-note.md")
    result = post("/eylem/verify", identity(note) | {"view": "toast"})
    assert result.status_code == (200 if hx else 303)
    assert "Agent note" not in client.get("/bildirim").text


def test_agent_update_toast_is_new_event_and_skips_noop(vault, panel):
    config, store = vault
    client, _, web, _ = panel
    bearer = token(config.state_dir)
    assert not client_call(
        client, bearer, "tools/call", name="create_note",
        arguments={"title": "Agent record", "type": "note", "content": "before", "source": "codex"},
    ).json()["result"].get("isError")
    note = store.read("inbox/agent-record.md")
    # Keep an existing creation event while upgrading a 0.1.0 panel index.
    with closing(web.data._connect()) as db, db:
        db.execute("ALTER TABLE agent_creations DROP COLUMN is_update")
    first_toast = client.get("/bildirim").text
    first_key = re.search(r'data-toast="([^"]+)"', first_toast)[1]
    assert "Codex az önce kaydetti" in first_toast

    update = client_call(client, bearer, "tools/call", name="update_note", arguments={
        "id": note.id, "expected_revision": note.revision, "content": "after",
    })
    assert not update.json()["result"].get("isError")
    toast = client.get("/bildirim").text
    assert "Codex güncelledi" in toast and "Değişikliği gör" in toast and "#gecmis" in toast
    assert "Doğrula" not in toast and first_key not in toast
    updated = store.read(note.path)

    noop = client_call(client, bearer, "tools/call", name="update_note", arguments={
        "id": updated.id, "expected_revision": updated.revision, "content": "after",
    })
    assert not noop.json()["result"].get("isError")
    assert client.get("/bildirim").text == toast
    web.service.panel_edit(updated.path, updated.id, updated.revision, "private", visibility="private")
    assert "Agent record" not in client.get("/bildirim").text


def test_actions_require_authentication_csrf_and_origin(vault, panel):
    config, _ = vault
    client, _, web, hx = panel
    note = create(web, "Guarded")
    form = identity(note) | {"view": "home"}
    csrf_value = csrf(client.get("/"))
    endpoint = "/eylem/verify"
    hx_headers = {"HX-Request": "true"} if hx else {}
    for headers, fields in (
        ({"Origin": ORIGIN}, form),
        ({"Origin": ORIGIN}, form | {"csrf": "wrong"}),
        ({"Origin": "https://evil.test"}, form | {"csrf": csrf_value}),
        ({"Referer": ORIGIN + "/"}, form | {"csrf": csrf_value}),
    ):
        assert client.post(endpoint, data=fields, headers=hx_headers | headers).status_code == 403
    with TestClient(create_app(config), base_url=ORIGIN, follow_redirects=False) as visitor:
        assert visitor.post(endpoint, data=form | {"csrf": csrf_value}, headers=hx_headers |
                            {"Origin": ORIGIN}).status_code == (401 if hx else 303)
        assert visitor.get("/dosyalar/disari-aktar").status_code == 303
    assert web.service.store.read(note.path) == note


def test_external_file_revisions_are_indexed_before_preview(vault, panel):
    config, _ = vault
    client, _, web, _ = panel
    path = config.data_root / "unmanaged.md"
    path.write_bytes(serialize({"id": "external-note", "title": "Watched"}, "Body"))
    web.data.reconcile([Path("unmanaged.md")])
    assert "Watched" in client.get("/editor?id=external-note").text


def snapshot(config):
    return {
        str(path.relative_to(config.data_root)): path.read_bytes()
        for path in sorted(config.data_root.rglob("*")) if path.is_file()
    }


def test_get_never_changes_state(vault, panel):
    config, _ = vault
    client, _, web, _ = panel
    note = create(web, "Stays put")
    trashed = create(web, "Trash me")
    web.service.panel_action(trashed.path, trashed.id, trashed.revision, "trash", reason="Test")
    before, bearer, settings = snapshot(config), token(config.state_dir), config.config_path.read_bytes()
    for path in (
        "/eylem/verify", "/eylem/pin", "/eylem/archive", "/eylem/trash", "/eylem/restore",
        "/eylem/delete", "/eylem/empty", "/eylem/approve", "/eylem/rename", "/eylem/folder",
        "/eylem/move-folder", "/eylem/delete-folder",
        "/ajanlar/token-yenile", "/editor/onizleme",
    ):
        response = client.get(path, params=identity(note) | {
            "view": "trash", "reason": "x", "confirm": "rotate", "phrase": "1 notu sil",
        })
        assert response.status_code == 405, path
    for path in ("/yeni-not", "/editor", "/ayarlar", "/bildirim", "/dosyalar", "/cop-kutusu",
                 "/ajanlar", "/kisisel", "/dosyalar/disari-aktar"):
        assert client.get(path, params={"title": "Created by GET", "budget": "900"}).status_code in {
            200, 400,
        }
    assert snapshot(config) == before and token(config.state_dir) == bearer
    assert config.config_path.read_bytes() == settings
    assert not (config.state_dir / "panel-audit.log").exists()


@pytest.mark.parametrize("path", [
    "/editor", "/editor/onizleme", "/yeni-not", "/eylem/verify", "/eylem/delete", "/eylem/empty",
    "/eylem/folder", "/eylem/move-folder", "/eylem/delete-folder", "/ayarlar", "/ajanlar/token-yenile",
])
def test_every_post_needs_session_csrf_and_origin(vault, panel, path):
    config, store = vault
    client, _, web, hx = panel
    note = create(web, "Doomed")
    trashed = create(web, "Already trashed")
    web.service.panel_action(trashed.path, trashed.id, trashed.revision, "trash", reason="Test")
    trashed = store.read(next(store.note_paths(Path(".trash"))))
    form = identity(trashed) | {
        "view": "trash", "title": "Created by POST", "type": "note", "body": "x", "budget": "900",
        "mode": "basic", "confirm": "rotate", "destination": "made-by-post", "status": "verified",
        "phrase": "1 notu sil", "snapshot": web.data.trash_snapshot()[1], "source": "user",
    }
    before, bearer, settings = snapshot(config), token(config.state_dir), config.config_path.read_bytes()
    good = csrf(client.get("/"))
    extra = {"HX-Request": "true"} if hx else {}
    for headers, data in (
        ({"Origin": ORIGIN}, form),
        ({"Origin": ORIGIN}, form | {"csrf": "x" * 43}),
        ({"Origin": "https://evil.test"}, form | {"csrf": good}),
        ({"Origin": "null"}, form | {"csrf": good}),
        ({}, form | {"csrf": good}),
    ):
        assert client.post(path, data=data, headers=extra | headers).status_code == 403, headers
    assert client.post(path, data=form | {"csrf": good}, headers=extra | {
        "Origin": ORIGIN, "Content-Type": "application/json"}).status_code == 403
    with TestClient(create_app(config), base_url=ORIGIN, follow_redirects=False) as visitor:
        response = visitor.post(path, data=form | {"csrf": good}, headers=extra | {"Origin": ORIGIN})
        assert response.status_code in {303, 401} and "token" not in response.text.lower()
    assert snapshot(config) == before and token(config.state_dir) == bearer
    assert config.config_path.read_bytes() == settings
    assert store.read(note.path) == note and not (config.state_dir / "panel-audit.log").exists()


def test_permanent_delete_never_touches_other_locations(vault, panel):
    config, store = vault
    _, post, web, _ = panel
    active = create(web, "Active")
    archived = create(web, "Archived")
    web.service.panel_action(archived.path, archived.id, archived.revision, "archive")
    archived = store.read(Path("archive") / archived.path)
    for note in (active, archived):
        for action in ("delete", "empty"):
            data = identity(note) | {
                "view": "trash", "phrase": "1 notu sil", "snapshot": web.data.trash_snapshot()[1],
            }
            assert post("/eylem/" + action, data).status_code == 422
    assert (config.data_root / active.path).exists() and (config.data_root / archived.path).exists()
    web.limits.clear()
    trashed = create(web, "In trash")
    web.service.panel_action(trashed.path, trashed.id, trashed.revision, "trash", reason="Test")
    trashed = store.read(next(store.note_paths(Path(".trash"))))
    assert post("/eylem/delete", identity(trashed) | {
        "view": "trash", "expected_revision": "0" * 64,
    }).status_code == 409
    assert post("/eylem/delete", identity(trashed) | {"view": "trash", "id": "other-id"}).status_code in {409, 422}
    assert (config.data_root / trashed.path).exists()
    log = config.state_dir / "panel-audit.log"
    assert not log.exists() or log.read_text() == ""
    assert post("/eylem/delete", identity(trashed) | {"view": "trash"}).status_code in {200, 303}
    assert not (config.data_root / trashed.path).exists()
    assert (config.data_root / active.path).exists() and (config.data_root / archived.path).exists()


def test_symlinked_notes_are_not_followed(vault, panel, tmp_path):
    config, _ = vault
    client, post, web, _ = panel
    outside = tmp_path / "outside.md"
    original = serialize({"id": "outside-note", "title": "Outside"}, "outside body")
    outside.write_bytes(original)
    (config.data_root / "link.md").symlink_to(outside)
    (config.data_root / ".trash").mkdir(exist_ok=True)
    (config.data_root / ".trash" / "trashed-link.md").symlink_to(outside)
    (config.data_root / "dirlink").symlink_to(tmp_path, target_is_directory=True)
    web.data.reconcile()
    assert client.get("/editor", params={"dosya": "link.md"}).status_code in {200, 404}
    assert "outside body" not in client.get("/editor", params={"dosya": "link.md"}).text
    assert "outside body" not in client.get("/editor", params={"dosya": "dirlink/outside.md"}).text
    assert client.get("/editor/indir", params={"dosya": "link.md"}).status_code == 404
    form = {"path": "link.md", "id": "outside-note", "expected_revision": "0" * 64}
    assert post("/editor", form | {"title": "Pwned", "type": "note", "source": "user",
                                   "body": "pwned"}).status_code in {404, 409, 422}
    for action, view in (("verify", "home"), ("trash", "home"), ("delete", "trash"),
                         ("rename", "files"), ("move", "files")):
        post("/eylem/" + action, form | {"view": view, "reason": "x", "destination": "moved.md"})
    for path in ("link.md", "dirlink/outside.md", ".trash/trashed-link.md"):
        post("/eylem/delete", form | {"view": "trash", "path": path})
    post("/eylem/empty", {"view": "trash", "phrase": "1 notu sil",
                          "snapshot": web.data.trash_snapshot()[1]})
    assert outside.read_bytes() == original
    assert (config.data_root / "link.md").is_symlink()
    assert not (config.data_root / "moved.md").exists()
    assert "outside body" not in client.get("/dosyalar/disari-aktar").text


def test_user_text_is_escaped_in_fragments(vault, panel):
    client, post, web, _ = panel
    evil = "<img src=x onerror=alert(1)>"
    note = create(web, evil, "decision", f"{evil} body")
    other = create(web, "Plain")
    for response in (
        post("/eylem/verify", identity(note) | {"view": "home"}),
        post("/eylem/rename", identity(note) | {"view": "files", "destination": "plain.md"}),
        post("/eylem/folder", {"view": "files", "destination": evil}),
        post("/eylem/trash", identity(other) | {"view": "home", "reason": evil + "\x00"}),
        post("/editor", identity(note) | {"title": evil, "type": evil, "source": "user",
                                          "body": evil, "project": "a/b"}),
        post("/yeni-not", {"title": evil, "type": "nope", "body": evil, "project": evil}),
        client.get("/dosyalar", params={"dizin": evil, "sec": evil, "q": evil}),
        client.get("/arsiv", params={"q": evil}),
    ):
        assert "<img" not in response.text and "onerror=alert" not in response.text.replace(
            "onerror=alert(1)&gt;", ""
        ), response.text[:200]


def test_concurrent_reconcile_while_rendering(vault, panel):
    client, _, web, _ = panel
    for index in range(30):
        create(web, f"Concurrent {index}")
    errors = []

    def work(paths):
        for _ in range(6):
            web.data.reconcile(paths)
            if web.data.last_error is not None:
                errors.append(web.data.last_error)

    threads = [Thread(target=work, args=(None,)) for _ in range(4)]
    threads += [Thread(target=work, args=([Path("inbox")],)) for _ in range(2)]
    for thread in threads:
        thread.start()
    for _ in range(10):
        assert client.get("/dosyalar").status_code == 200
    for thread in threads:
        thread.join()
    assert not errors and web.data.last_error is None


def test_settings_change_updates_project_views_without_restart(panel):
    client, post, web, _ = panel
    before = web.data.config.projects
    home = web.folder_picker.home
    (home / "one").mkdir()
    (home / "two").mkdir()
    page = mapping_action(post, client.get("/ayarlar"), "add")
    page = mapping_action(post, page, "select:0:one")
    form = {"budget": "4000", "mode": "basic", "project_0": "examples"}
    assert post("/ayarlar", mapping_fields(page) | form).status_code in {204, 303}
    assert web.data.config is web.service.config and web.data.config.projects != before
    assert web.data.project_count() >= 1
    assert {mapping.name for mapping in web.data.config.projects} == {"examples"}
    page = client.get("/ayarlar")
    page = mapping_action(post, page, "select:0:two")
    saved = post("/ayarlar", mapping_fields(page) | form | {"project_0": "other-project"})
    assert saved.status_code in {204, 303}
    assert {mapping.name for mapping in web.data.config.projects} == {"other-project"}
    assert "other-project" in client.get("/projeler").text


def test_rename_form_shows_inbound_preview(vault, panel):
    client, _, web, _ = panel
    note = create(web, "Target", directory="knowledge")
    create(web, "Pointer", body="See [[Target]].")
    page = client.get("/dosyalar", params={"dizin": "knowledge", "sec": note.path}).text
    rename = page.split('id="yeniden-adlandir"', 1)[1]
    assert "1 not bu nota bağlanıyor" in rename and "Pointer" in rename
    assert "yeniden yazılmaz" in rename and "yeniden yazılmaz" in page.split('id="yeniden-adlandir"')[0]


@pytest.mark.parametrize("bad", ["a\nb", "a\x00b", "a\tb", " lead", "trail ", "x" * 600])
def test_destinations_reject_control_characters(vault, panel, bad):
    config, store = vault
    _, post, web, _ = panel
    note = create(web, "Plain name", directory="knowledge")
    before = snapshot(config)
    form = {"view": "files"} | identity(note)
    for path, data in (
        ("rename", form | {"destination": bad}),
        ("move", form | {"destination": bad}),
        ("folder", {"view": "files", "destination": bad}),
        ("folder", {"view": "files", "destination": "ok", "folder": bad}),
    ):
        assert post("/eylem/" + path, data).status_code == 422, (path, bad)
    assert snapshot(config) == before and store.read(note.path) == note


def test_login_revokes_presented_session(vault):
    config, _ = vault
    app = create_app(config)
    secret, _, _ = app.state.panel.credentials.configure()
    with TestClient(app, base_url=ORIGIN, follow_redirects=False) as client:
        field = csrf(client.get("/giris"))
        first = client.post("/giris", data={"csrf": field, "code": totp_code(
            secret, int(time()) // 30)}, headers={"Origin": ORIGIN})
        old = first.cookies["lore_session"]
        assert client.get("/").status_code == 200
        field = csrf(client.get("/giris"))
        # TOTP replay protection needs a fresh time step.
        code = totp_code(secret, int(time()) // 30 + 1)
        second = client.post("/giris", data={"csrf": field, "code": code},
                             headers={"Origin": ORIGIN, "Cookie": f"lore_session={old}; "
                                      f"lore_login={client.cookies.get('lore_login')}"})
        assert second.status_code == 303 and second.cookies["lore_session"] != old
        client.cookies.clear()
        client.cookies.set("lore_session", old)
        assert client.get("/").status_code == 303
        client.cookies.set("lore_session", second.cookies["lore_session"])
        assert client.get("/").status_code == 200
