import os
import re
import sqlite3
from pathlib import Path
from threading import Event

import pytest
from watchdog.events import FileMovedEvent

from lore.config import Config
from lore.core.index import fold
from lore.core.service import Service
from lore.core.store import Store
from lore.core.watcher import Watcher


def test_plain_markdown_is_searchable_and_untouched(service):
    path = service.store.root / "knowledge" / "field-report.md"
    data = b"# Field report\r\nBright lantern.\r\n"
    path.write_bytes(data)
    Watcher(service.index).reconcile()
    (hit,) = service.search("lantern")
    assert hit["path"] == "knowledge/field-report.md"
    record = service.read(hit["id"])
    assert not record.has_frontmatter
    assert record.content == data.decode()
    assert path.read_bytes() == data
    assert service.index.rebuild() == 1
    assert path.read_bytes() == data
    changed = service.update_note(record.id, expected_revision=record.revision, content="New lamp")
    assert changed.has_frontmatter
    assert changed.metadata["id"] == changed.id


def test_startup_reconciles_outside_edit_rename_move_and_delete(service):
    original = service.create_note("Invented event", content="original")
    absolute = service.store.root / original.path
    stat = absolute.stat()
    absolute.write_bytes(absolute.read_bytes().replace(b"original", b"modified"))
    os.utime(absolute, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    restarted = Service(service.config)
    assert not restarted.search("original")
    (updated,) = restarted.search("modified")
    assert updated["revision"] != original.revision

    renamed = absolute.rename(absolute.with_name("renamed-event.md"))
    restarted.index.reconcile()
    assert restarted.search("modified")[0]["path"] == "inbox/renamed-event.md"
    moved = renamed.rename(service.store.root / "daily" / "relocated.md")
    restarted.index.reconcile([Path("inbox"), Path("daily")])
    (hit,) = restarted.search("modified")
    assert hit["path"] == "daily/relocated.md"
    assert hit["id"] == original.id
    moved.unlink()
    restarted.index.reconcile(["daily/relocated.md"])
    assert not restarted.search("modified")


def test_full_reconcile_detects_same_size_edit_with_restored_mtime(service):
    note = service.create_note("Fictional note", content="before")
    path = service.store.root / note.path
    previous = path.stat()
    path.write_bytes(path.read_bytes().replace(b"before", b"edited"))
    os.utime(path, ns=(previous.st_atime_ns, previous.st_mtime_ns))
    after = path.stat()
    assert after.st_size == previous.st_size
    assert after.st_mtime_ns == previous.st_mtime_ns
    if os.name == "posix":
        assert after.st_ctime_ns != previous.st_ctime_ns
    service.index.reconcile()
    assert not service.search("before")
    (hit,) = service.search("edited")
    assert hit["revision"] != note.revision


def test_search_folds_dotted_i_in_records_and_queries(service):
    lower_dotted = "İstanbul".lower()
    assert fold(lower_dotted) == fold("İstanbul") == "istanbul"
    assert fold("ç ğ ı İ ö ş ü") == "c g i i o s u"
    note = service.create_note("Fictional geography", content=lower_dotted)
    for query in ("istanbul", "İstanbul", lower_dotted):
        (hit,) = service.search(query)
        assert hit["id"] == note.id


def test_update_and_forget_remove_stale_index_paths_after_external_moves(service):
    root = service.store.root
    note = service.create_note("Fictional move", content="oldtext")
    moved = Path("daily/b.md")
    os.rename(root / note.path, root / moved)
    assert service.index.path_for_id(note.id) == note.path

    updated = service.update_note(note.id, expected_revision=note.revision, content="newtext")
    assert updated.path == moved
    assert not service.search("oldtext")
    assert [hit["path"] for hit in service.search()] == [moved.as_posix()]

    moved_again = Path("knowledge/c.md")
    os.rename(root / moved, root / moved_again)
    assert service.index.path_for_id(note.id) == moved
    trashed = service.forget(note.id, expected_revision=updated.revision)
    assert trashed.path.parts[0] == ".trash"
    assert trashed.id == note.id
    assert service.index.path_for_id(note.id) is None
    assert service.search() == []
    assert service.search("newtext") == []


@pytest.mark.parametrize("reason", [None, "A newer report replaced this note."])
def test_forget_records_trash_metadata_and_excludes_note(service, reason):
    note = service.create_note("Fictional retention", content="retentionphrase")
    assert service.search("retentionphrase")
    trashed = service.forget(note.id, reason)
    saved = service.store.read(trashed.path)
    assert saved == trashed
    assert saved.id == note.id
    assert saved.content == note.content
    assert saved.metadata["created"] == note.metadata["created"]
    assert re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z", saved.metadata["forgotten_at"])
    if reason is None:
        assert "forgotten_reason" not in saved.metadata
    else:
        assert saved.metadata["forgotten_reason"] == reason
    assert not service.search("retentionphrase")


def test_filtering_and_turkish_folding(service, monkeypatch):
    now = "2026-12-15T07:59:07Z"
    monkeypatch.setattr("lore.core.store.timestamp", lambda: now)
    good = service.create_note(
        "Çözüm",
        "decision",
        "Ölçülen ışık ve gölge.",
        project="fiction",
        tags=["Güneş", "reviewed"],
        status="verified",
    )
    later = service.create_note("New draft", content="çözüm", project="other")
    old = service.create_note("Old çözüm", project="fiction", status="superseded")
    private = service.create_note("Secret çözüm", visibility="private", content="privateword")
    trashed = service.create_note("Trashed çözüm")
    archived = service.create_note("Archived çözüm")
    service.forget(trashed.id)
    service.store.move(archived.path, Path("archive") / archived.path)
    service.index.reconcile()

    assert {item["id"] for item in service.search("cozum")} == {good.id, later.id}
    (hit,) = service.search(
        "ISIK",
        project="fiction",
        type="decision",
        status="verified",
        tags=["gunes", "reviewed"],
        date_from="2026-12-15",
        date_to="2026-12-15",
    )
    assert hit["id"] == good.id
    assert hit["title"] == "Çözüm"
    assert hit["snippet"] == "Ölçülen ışık ve gölge."
    assert hit["tags"] == ["Güneş", "reviewed"]
    assert service.search("gunes")[0]["id"] == good.id
    assert service.search("decisions")[0]["id"] == good.id
    assert service.search("cozum", status="superseded")[0]["id"] == old.id
    assert service.search("cozum", date_to="2026-12-14") == []
    assert service.search("cozum", date_from="2026-12-16") == []
    assert service.search("cozum", tags=["gunes", "absent"]) == []
    assert service.search('ISIK " OR ***') == []
    assert service.search("###") == []
    assert len(service.search("cozum", limit=1)) == 1
    assert service.search("cozum", limit=0) == []
    assert service.list_recent(project="fiction")[0]["id"] == good.id
    assert service.list_projects() == [
        {"id": "fiction", "name": "fiction", "note_count": 1},
        {"id": "other", "name": "other", "note_count": 1},
    ]
    with sqlite3.connect(service.index.path) as connection:
        assert connection.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        assert not connection.execute("SELECT 1 FROM notes WHERE id = ?", (private.id,)).fetchone()
        assert not connection.execute(
            "SELECT 1 FROM notes_fts WHERE notes_fts MATCH 'privateword'",
        ).fetchone()


def test_pin_defaults_filters_and_index_upgrade(service):
    legacy = service.store.root / "knowledge" / "legacy.md"
    legacy.write_text("Legacy text")
    pin = service.create_note("Pinned decision", "decision", pinned=True)
    assert pin.pinned is True
    legacy_record = service.store.read(legacy.relative_to(service.store.root))
    assert legacy_record.pinned is legacy_record.metadata["pinned"] is False
    with sqlite3.connect(service.index.path) as connection:
        connection.execute("DROP INDEX notes_pinned")
        connection.execute("DROP INDEX notes_context")
        connection.execute("ALTER TABLE notes DROP COLUMN pinned")

    restarted = Service(service.config)
    assert [hit["id"] for hit in restarted.search(pinned=True)] == [pin.id]
    assert [hit["pinned"] for hit in restarted.search(pinned=False)] == [False]
    assert legacy.read_text() == "Legacy text"
    changed = restarted.update_note(pin.id, expected_revision=pin.revision, pinned=False)
    assert changed.pinned is False
    assert not restarted.search(pinned=True)
    with pytest.raises(ValueError, match="boolean"):
        restarted.create_note("Invalid pin", pinned="false")


def test_deleted_index_rebuilds_same_results(service):
    service.create_note("Çözüm", content="description")
    outside = service.store.root / "daily" / "external.md"
    outside.write_text("Outside description")
    service.index.reconcile()
    before = service.search("description")
    assert len(before) == 2
    service.index.path.unlink()
    assert service.index.rebuild() == 2
    assert service.search("description") == before


def test_rebuilt_session_index_skips_hidden_candidates_without_walking_vault(service, monkeypatch):
    visible = service.create_note("Session", "session", "Initial", session_id="visible")
    retired = service.create_note(
        "Retired session", "session", "Retired", session_id="hidden", status="superseded"
    )
    review = service.create_note(
        "Review session", "session", "In review", session_id="hidden", directory="inbox/review"
    )
    service.index.path.unlink()
    assert service.index.rebuild() == 3
    assert service.index.session_paths("visible") == [visible.path]
    assert service.index.session_paths("hidden") == []

    active_paths = Store.active_paths

    def only_scoped_paths(store, prefix=None):
        assert prefix is not None, "Session creation must never scan the whole vault."
        return active_paths(store, prefix)

    monkeypatch.setattr(Store, "active_paths", only_scoped_paths)
    updated = service.create_note("Session", "session", "Revised", session_id="visible")
    assert updated.id == visible.id
    assert updated.content == "Revised"
    fresh = service.create_note("New session", "session", "Fresh", session_id="hidden")
    assert fresh.id not in {retired.id, review.id}
    assert service.index.session_paths("hidden") == [fresh.path]
    assert service.store.read(retired.path) == retired
    assert service.store.read(review.path) == review


def test_session_retry_after_projection_failure(service, monkeypatch):
    def unavailable(_paths):
        raise sqlite3.OperationalError("Temporary index failure")

    with monkeypatch.context() as patch:
        patch.setattr(service.index, "reconcile", unavailable)
        note = service.create_note("Session", "session", "Initial", session_id="retry")
    assert not service.index.session_paths("retry")
    updated = service.create_note("Session", "session", "Revised", session_id="retry")
    assert updated.id == note.id
    assert service.index.session_paths("retry") == [note.path]


def test_failure_in_index_never_fails_note_write(tmp_path):
    state = tmp_path / "unavailable"
    state.touch()
    service = Service(Config(tmp_path / "data", state))
    note = service.create_note("Still saved", content="initial")
    assert isinstance(service.index_error, OSError)
    result = service.update_note(note.id, expected_revision=note.revision, content="recoverable")
    assert service.read(note.id) == result
    assert service.store.read(note.path).content == "recoverable"
    state.unlink()
    service.index.reconcile()
    assert service.search("recoverable")[0]["id"] == note.id


def test_watcher_reconciles_external_file_events(service, monkeypatch):
    watcher = Watcher(service.index, debounce=0.03)
    real_reconcile = service.index.reconcile
    ready = Event()
    calls = []

    def reconcile(paths=None):
        warnings = real_reconcile(paths)
        if paths:
            calls.append(set(paths))
            ready.set()
        return warnings

    monkeypatch.setattr(service.index, "reconcile", reconcile)
    path = service.store.root / "knowledge" / "watched.md"
    watcher.start()
    try:
        path.write_text("watchdog fictional")
        assert ready.wait(5)
        assert service.search("watchdog")[0]["path"] == "knowledge/watched.md"
        ready.clear()
        path.rename(path.with_name("renamed.md"))
        assert ready.wait(5)
        assert service.search("watchdog")[0]["path"] == "knowledge/renamed.md"
        assert {Path("knowledge/watched.md"), Path("knowledge/renamed.md")} <= calls[-1]
    finally:
        watcher.stop()


@pytest.mark.skipif(os.name == "nt", reason="Windows does not allow colons in filenames.")
def test_watcher_keeps_valid_paths_in_batch_with_bad_path(service):
    watcher = Watcher(service.index, debounce=30)
    root = service.store.root
    unusual = root / "daily" / "10:30.md"
    ordinary = root / "daily" / "ordinary.md"
    invalid = root / ".." / "rejected.md"
    watcher.start()
    try:
        unusual.write_text("fictional schedule")
        ordinary.write_text("fictional schedule")
        watcher.on_any_event(FileMovedEvent(str(invalid), str(unusual)))
        watcher.on_any_event(FileMovedEvent(str(ordinary), str(ordinary)))
    finally:
        watcher.stop()
    assert watcher.last_error is None
    assert any("../rejected.md" in warning for warning in watcher.warnings)
    assert {hit["path"] for hit in service.search("schedule")} == {
        "daily/10:30.md",
        "daily/ordinary.md",
    }
