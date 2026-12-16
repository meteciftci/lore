import hashlib
import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from lore.core.records import parse, serialize
from lore.core.store import ConflictError, UnsafePathError


@pytest.mark.parametrize(
    ("title", "filename"),
    [
        ("İstanbul notu", "istanbul-notu.md"),
        ("İstanbul notu".lower(), "istanbul-notu.md"),
        ("Işık", "ışık.md"),
    ],
)
def test_turkish_slugs(service, title, filename):
    assert service.create_note(title).path.name == filename


def test_frontmatter_round_trip():
    data = (
        b'---\r\ncustom: {links: [one, two]}\r\ntitle: "Example"\r\n'
        b"created: 2026-12-15T07:59:07Z\r\nstatus: verified\r\n---\r\n# Body\r\n"
    )
    path = Path("notes/example.md")
    record = parse(data, path)
    assert record.has_frontmatter
    assert record.content == "# Body\r\n"
    assert record.metadata["custom"] == {"links": ["one", "two"]}
    assert record.metadata["created"] == "2026-12-15T07:59:07Z"
    serialized = serialize(record.metadata, record.content)
    again = parse(serialized, path)
    assert again.metadata == record.metadata
    assert list(again.metadata) == list(record.metadata)
    assert again.content == record.content
    assert serialize(again.metadata, again.content) == serialized


def test_timestamps_and_noop(service, monkeypatch):
    calls = iter(["2026-12-15T07:59:07Z", "2026-12-15T07:59:08Z", "2026-12-15T07:59:09Z"])
    monkeypatch.setattr("lore.core.store.timestamp", lambda: next(calls))
    note = service.create_note("Example", content="First", reference={"value": "Fictional"})
    assert note.metadata["created"] == note.metadata["updated"] == "2026-12-15T07:59:07Z"
    assert service.update_note(note.id, expected_revision=note.revision, content="First") == note
    changed = service.update_note(note.id, expected_revision=note.revision, content="Second")
    assert changed.metadata["created"] == note.metadata["created"]
    assert changed.metadata["updated"] == "2026-12-15T07:59:08Z"
    tagged = service.update_note(changed.id, expected_revision=changed.revision, tags=["test"])
    assert tagged.metadata["updated"] == "2026-12-15T07:59:09Z"
    assert tagged.metadata["reference"] == {"value": "Fictional"}
    assert list(tagged.metadata) == list(note.metadata)
    with pytest.raises(ValueError, match="Lore manages"):
        service.update_note(tagged.id, expected_revision=tagged.revision, created="2020")


def test_atomic_write_and_no_partial_file(service, monkeypatch):
    note = service.create_note("Fictional", content="original")
    filename = service.store.root / note.path
    before = filename.read_bytes()
    real_replace = os.replace
    real_fsync = os.fsync
    synced = []

    def fsync(fd):
        real_fsync(fd)
        synced.append(os.fstat(fd).st_size)

    def fail_before_replace(source, destination, *, src_dir_fd, dst_dir_fd):
        assert os.fstat(src_dir_fd) == os.fstat(dst_dir_fd)
        source, destination = filename.parent / source, filename.parent / destination
        assert synced[-1] == source.stat().st_size
        assert source.parent == destination.parent
        assert destination.read_bytes() == before
        assert parse(source.read_bytes(), note.path).content == "changed"
        raise OSError("simulated replacement failure")

    monkeypatch.setattr("lore.core.store.os.fsync", fsync)
    monkeypatch.setattr("lore.core.store.os.replace", fail_before_replace)
    with pytest.raises(OSError, match="simulated"):
        service.update_note(note.id, expected_revision=note.revision, content="changed")
    assert filename.read_bytes() == before
    assert list(filename.parent.glob(".lore-*")) == []
    monkeypatch.setattr("lore.core.store.os.replace", real_replace)
    changed = service.update_note(note.id, expected_revision=note.revision, content="changed")
    assert changed.revision == hashlib.sha256(filename.read_bytes()).hexdigest()
    assert list(filename.parent.glob(".lore-*")) == []


def test_conflict_detects_app_edit_and_malformed_outside_edit(service):
    note = service.create_note("Conflict", content="one")
    current = service.update_note(note.id, expected_revision=note.revision, content="two")
    with pytest.raises(ConflictError):
        service.update_note(note.id, expected_revision=note.revision, content="three")
    path = service.store.root / current.path
    outside = b"---\n[malformed frontmatter\n---\n"
    path.write_bytes(outside)
    with pytest.raises(ConflictError):
        service.update_note(note.id, expected_revision=current.revision, content="three")
    with pytest.raises(ConflictError):
        service.store.update(current.path, expected_revision=current.revision, content="three")
    assert path.read_bytes() == outside


def test_external_edit_during_temp_write_is_detected(service, monkeypatch):
    note = service.create_note("Concurrent", content="original")
    destination = service.store.root / note.path
    real_fsync = os.fsync

    def fsync(fd):
        real_fsync(fd)
        destination.write_text("outside edit")

    monkeypatch.setattr("lore.core.store.os.fsync", fsync)
    with pytest.raises(ConflictError):
        service.store.update(note.path, expected_revision=note.revision, content="replacement")
    assert destination.read_text() == "outside edit"
    assert list(destination.parent.glob(".lore-*")) == []


def test_traversal_and_symlink_escape(service, tmp_path):
    store = service.store
    outside = tmp_path / "outside"
    outside.mkdir()
    target = outside / "example.md"
    target.write_text("external sample")
    directory_link = store.root / "outside"
    file_link = store.root / "file.md"
    directory_link.symlink_to(outside, target_is_directory=True)
    file_link.symlink_to(target)
    note = service.create_note("Original")
    for path in (
        "../outside/example.md",
        target,
        "C:\\external.md",
        "inbox/../../external.md",
        "outside/example.md",
        "file.md",
    ):
        with pytest.raises(UnsafePathError):
            store.read(path)
        with pytest.raises(UnsafePathError):
            store.move(note.path, path)
    with pytest.raises(UnsafePathError):
        store.create("Example", directory="outside")
    with pytest.raises(UnsafePathError):
        store.create("Example", project="../outside")
    service.index.reconcile()
    assert not service.search("external")
    assert target.read_text() == "external sample"


def test_concurrent_create_never_overwrites_and_update_conflicts(service):
    with ThreadPoolExecutor(max_workers=4) as pool:
        notes = list(
            pool.map(
                lambda n: service.store.create("Same title", content=str(n)),
                range(8),
            )
        )
    assert len({note.path for note in notes}) == len({note.id for note in notes}) == 8
    assert {note.path.name for note in notes} == {
        "same-title.md",
        *(f"same-title-{n}.md" for n in range(2, 9)),
    }
    assert [service.store.read(note.path).content for note in notes] == list(map(str, range(8)))
    base = notes[0]

    def update(content):
        try:
            return service.store.update(base.path, expected_revision=base.revision, content=content)
        except ConflictError:
            return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(update, ["first", "second"]))
    assert sum(result is None for result in results) == 1


def test_rename_move_trash_and_restore_keep_id(service):
    store = service.store
    note = service.create_note("Example", content="unique body")
    renamed = store.rename(note.path, "readable.md", expected_revision=note.revision)
    moved = store.move(renamed.path, "daily/new location.md", expected_revision=renamed.revision)
    assert store.read(moved.path).id == renamed.id == note.id
    assert moved.revision == renamed.revision == note.revision
    assert not (store.root / renamed.path).exists()
    assert not (store.root / note.path).exists()
    trashed = service.forget(note.id)
    assert trashed.path.parts[0] == ".trash"
    assert trashed.id == note.id
    replacement = store.root / moved.path
    replacement.write_text("outside replacement")
    restored = store.restore(trashed.path)
    assert restored.id == note.id
    assert restored.path == Path("daily/new location-2.md")
    assert replacement.read_text() == "outside replacement"
    assert not (store.root / trashed.path).exists()
    archived = store.move(restored.path, Path("archive") / restored.path)
    assert store.restore(archived.path).path == restored.path
