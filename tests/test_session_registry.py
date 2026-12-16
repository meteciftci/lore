import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import UTC, datetime, timedelta
from stat import S_IMODE

from lore.config import Config, ProjectMapping
from lore.core.session_registry import SessionRegistry

START = datetime(2026, 12, 16, tzinfo=UTC)


def test_registry_merges_ids_per_agent_across_writers_and_keeps_first_seen(service, tmp_path):
    config = service.config
    instants = [START + timedelta(seconds=second) for second in reversed(range(20))]

    def record(instant):
        SessionRegistry(config.state_dir).record(config, "claude", "same", str(tmp_path), instant)

    with ThreadPoolExecutor(max_workers=8) as workers:
        list(workers.map(record, instants))

    registry = SessionRegistry(config.state_dir)
    registry.record(config, "codex", "same", str(tmp_path), START)
    rows = registry.recent()
    assert [row["agent"] for row in rows] == ["claude", "codex"]
    assert datetime.fromisoformat(rows[0]["first_seen"]) == START
    assert datetime.fromisoformat(rows[0]["last_seen"]) == instants[0]
    assert S_IMODE(registry.path.stat().st_mode) == 0o600
    assert service.list_recent() == []
    assert str(tmp_path) not in service.get_context()["context"]


def test_without_id_groups_recent_starts_by_agent_and_cwd(service, tmp_path):
    config = service.config
    registry = SessionRegistry(config.state_dir)
    for agent, cwd, minute in (
        ("agy", tmp_path, 1), ("agy", tmp_path, 0), ("codex", tmp_path, 1),
        ("agy", tmp_path / "nested", 1), ("agy", tmp_path, 7),
    ):
        registry.record(config, agent, None, str(cwd), START + timedelta(minutes=minute))

    rows = registry.recent()
    assert len(rows) == 4
    first = next(row for row in rows if datetime.fromisoformat(row["first_seen"]) == START)
    assert first["agent"] == "agy"
    assert datetime.fromisoformat(first["first_seen"]) == START
    assert datetime.fromisoformat(first["last_seen"]) == START + timedelta(minutes=1)


def test_starts_without_id_never_refresh_identified_sessions(service, tmp_path):
    config = service.config
    registry = SessionRegistry(config.state_dir)
    starts = ((0, "first"), (1, None), (2, "second"), (3, None))
    for minutes, session_id in starts:
        registry.record(
            config, "claude", session_id, str(tmp_path), START + timedelta(minutes=minutes),
        )

    with closing(sqlite3.connect(registry.path)) as db:
        rows = db.execute("SELECT session_id, first_seen, last_seen FROM sessions").fetchall()
    assert {
        session_id: (datetime.fromisoformat(first), datetime.fromisoformat(last))
        for session_id, first, last in rows
    } == {
        "first": (START, START),
        None: (START + timedelta(minutes=1), START + timedelta(minutes=3)),
        "second": (START + timedelta(minutes=2), START + timedelta(minutes=2)),
    }
    assert len(rows) == 3


def test_registry_migrates_to_wal_and_serves_committed_rows_during_writes(service, tmp_path):
    config = service.config
    registry = SessionRegistry(config.state_dir)
    registry.record(config, "agy", "previous", str(tmp_path), START)
    with closing(sqlite3.connect(registry.path)) as db:
        assert db.execute("PRAGMA journal_mode=DELETE").fetchone() == ("delete",)

    registry.record(config, "codex", "current", str(tmp_path), START + timedelta(minutes=1))
    with closing(sqlite3.connect(registry.path)) as writer:
        writer.execute("BEGIN EXCLUSIVE")
        writer.execute("DELETE FROM sessions")
        # A rollback-journal writer with this lock would prevent recent() from reading.
        assert [row["agent"] for row in registry.recent()] == ["codex", "agy"]
        for suffix in ("-wal", "-shm"):
            assert S_IMODE(registry.path.with_name(registry.path.name + suffix).stat().st_mode) == 0o600
        writer.rollback()


def test_registry_normalizes_ids_and_treats_oversized_ids_as_missing(service, tmp_path):
    config = service.config
    registry = SessionRegistry(config.state_dir)
    for minutes, session_id in enumerate(("  same\t", "same", "é" * 128, "é" * 129, "  ")):
        registry.record(
            config, "claude", session_id, str(tmp_path), START + timedelta(minutes=minutes),
        )

    with closing(sqlite3.connect(registry.path)) as db:
        rows = db.execute("""
            SELECT session_id, first_seen, last_seen FROM sessions ORDER BY first_seen
        """).fetchall()
    assert [
        (session_id, datetime.fromisoformat(first).minute, datetime.fromisoformat(last).minute)
        for session_id, first, last in rows
    ] == [("same", 0, 1), ("é" * 128, 2, 2), (None, 3, 4)]


def test_registry_keeps_newest_and_skips_private_paths(service, tmp_path, monkeypatch):
    monkeypatch.setattr("lore.core.session_registry.LIMIT", 2)
    state = service.config.state_dir
    config = Config(
        service.config.data_root, state,
        projects=(ProjectMapping("parent", (tmp_path,)),
                  ProjectMapping("nested", (tmp_path / "nested",))),
    )
    registry = SessionRegistry(state)
    private = tmp_path / ".private"
    private.mkdir()
    alias = tmp_path / "visible"
    alias.symlink_to(private, target_is_directory=True)
    for cwd in (private, alias, config.data_root / "archive", state, config.model_cache_dir,
                config.backup_dir, tmp_path / ("sk-" + "a" * 24)):
        registry.record(config, "agy", "hidden", str(cwd), START)
    assert not registry.path.exists()

    for minute, cwd in enumerate((tmp_path, tmp_path / "nested", tmp_path)):
        registry.record(config, "agy", str(minute), str(cwd), START + timedelta(minutes=minute))
    registry.record(config, "agy", "0", str(tmp_path), START)
    assert [row["project"] for row in registry.recent()] == ["parent", "nested"]
    assert [row["cwd"] for row in registry.recent(project="nested")] == [str(tmp_path / "nested")]
