"""Private, panel-only metadata from session-start hooks."""

import os
import sqlite3
import stat
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Lock

from lore.config import Config

from .context import mapped_project
from .privacy import validate_write

LIMIT = 500
DEDUP_WINDOW = timedelta(minutes=5)
DIAGNOSTIC_SESSION_ID = "lore-test"
_MAX_SESSION_ID_BYTES = 256
_JOURNAL_LOCK = Lock()
_SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions (
    id INTEGER PRIMARY KEY,
    agent TEXT NOT NULL,
    session_id TEXT,
    cwd TEXT NOT NULL,
    project TEXT,
    first_seen TEXT NOT NULL,
    last_seen TEXT NOT NULL,
    UNIQUE(agent, session_id)
)
"""


def _private_path(config: Config, path: Path) -> bool:
    return (
        any(part.startswith(".") and part not in {".", ".."} for part in path.parts[1:])
        or any(path.is_relative_to(root) for root in (
            config.data_root, config.state_dir, config.model_cache_dir, config.backup_dir,
        ))
    )


class SessionRegistry:
    def __init__(self, state_dir: Path):
        self.path = state_dir / "sessions.sqlite3"

    def _connect(self, *, create=False):
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
        if create:
            flags |= os.O_CREAT
        with os.fdopen(os.open(self.path, flags, 0o600), "rb") as file:
            info = os.fstat(file.fileno())
            if not stat.S_ISREG(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o600:
                raise ValueError("The session registry must be a regular file with mode 0600.")
        db = sqlite3.connect(
            self.path.as_uri() + ("?mode=rw" if create else "?mode=ro"),
            uri=True, timeout=2 if create else 0.1,
        )
        db.row_factory = sqlite3.Row
        return db

    def record(
        self, config: Config, agent: str, session_id: str | None, cwd: str, seen: datetime,
    ) -> None:
        try:
            session_id = session_id.strip() if session_id else None
            if session_id == DIAGNOSTIC_SESSION_ID:
                # Older agent diagnostics send this ID without context_only.
                return
            if not session_id or len(session_id.encode("utf-8")) > _MAX_SESSION_ID_BYTES:
                session_id = None
            original = Path(cwd)
            if not original.is_absolute() or _private_path(config, original):
                return
            directory = original.resolve()
            if _private_path(config, directory):
                return
            validate_write(str(original), "normal", filesystem_path=True)
            validate_write(str(directory), "normal", filesystem_path=True)
            if session_id:
                validate_write(session_id, "normal")
            project = mapped_project(config, directory)
            instant = seen.astimezone(UTC)
            now = instant.isoformat(timespec="microseconds")
            with closing(self._connect(create=True)) as db, db:
                with _JOURNAL_LOCK:
                    if db.execute("PRAGMA journal_mode").fetchone()[0] != "wal":
                        db.execute("PRAGMA journal_mode=WAL")
                db.execute("PRAGMA secure_delete = ON")
                db.execute("BEGIN IMMEDIATE")
                db.execute(_SCHEMA)
                if session_id is None and self._refresh_recent(
                    db, agent, str(directory), project, instant, now,
                ):
                    return
                db.execute("""
                    INSERT INTO sessions (agent, session_id, cwd, project, first_seen, last_seen)
                    VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT(agent, session_id) DO UPDATE SET
                        first_seen = min(first_seen, excluded.first_seen),
                        last_seen = max(last_seen, excluded.last_seen),
                        cwd = CASE WHEN excluded.last_seen >= last_seen THEN excluded.cwd ELSE cwd END,
                        project = CASE WHEN excluded.last_seen >= last_seen
                                       THEN excluded.project ELSE project END
                """, (agent, session_id, str(directory), project, now, now))
                db.execute("""
                    DELETE FROM sessions WHERE id IN (
                        SELECT id FROM sessions ORDER BY last_seen DESC, id DESC LIMIT -1 OFFSET ?
                    )
                """, (LIMIT,))
        except (OSError, ValueError, RuntimeError, sqlite3.Error):
            # Registry failures must leave the hook response usable.
            return

    @staticmethod
    def _refresh_recent(db, agent, cwd, project, instant, now):
        lower = (instant - DEDUP_WINDOW).isoformat(timespec="microseconds")
        upper = (instant + DEDUP_WINDOW).isoformat(timespec="microseconds")
        return db.execute("""
            UPDATE sessions SET first_seen = min(first_seen, ?), last_seen = max(last_seen, ?),
                project = CASE WHEN ? >= last_seen THEN ? ELSE project END
            WHERE id = (
                SELECT id FROM sessions WHERE agent = ? AND cwd = ?
                    AND session_id IS NULL AND last_seen >= ? AND first_seen <= ?
                ORDER BY last_seen DESC, id DESC LIMIT 1
            )
        """, (now, now, now, project, agent, cwd, lower, upper)).rowcount

    def recent(self, *, project: str | None = None, limit: int = LIMIT) -> list[sqlite3.Row]:
        try:
            with closing(self._connect()) as db:
                return db.execute("""
                    SELECT agent, cwd, project, first_seen, last_seen FROM sessions
                    WHERE (? IS NULL OR project = ?)
                    ORDER BY last_seen DESC, id DESC LIMIT ?
                """, (project, project, limit)).fetchall()
        except (OSError, ValueError, sqlite3.Error):
            return []
