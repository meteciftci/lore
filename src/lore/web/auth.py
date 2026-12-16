"""Persist single-user credentials and verify one-time codes."""

import base64
import hashlib
import hmac
import os
import re
import secrets
import sqlite3
import stat
import struct
from contextlib import contextmanager
from urllib.parse import urlencode

_SCHEMA = """
CREATE TABLE IF NOT EXISTS totp (
    id INTEGER PRIMARY KEY CHECK (id = 1), secret TEXT NOT NULL, last_step INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS recovery (hash TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS sessions (
    hash TEXT PRIMARY KEY, csrf TEXT NOT NULL, created REAL NOT NULL, expires REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS session_expiry ON sessions(expires);
CREATE TABLE IF NOT EXISTS failures (peer TEXT NOT NULL, attempted REAL NOT NULL);
"""
_CODE = re.compile(r"[0-9]{6}")
_RECOVERY = re.compile(r"[0-9A-F]{8}(?:-[0-9A-F]{8}){2}")
_TOKEN = re.compile(r"[A-Za-z0-9_-]{43}")


def digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def random_token() -> str:
    return secrets.token_urlsafe(32)


def is_token(value: str) -> bool:
    return _TOKEN.fullmatch(value) is not None


def totp_code(secret: str, step: int) -> str:
    mac = hmac.digest(base64.b32decode(secret), struct.pack(">Q", step), hashlib.sha1)
    offset = mac[-1] & 15
    number = struct.unpack_from(">I", mac, offset)[0] & 0x7FFFFFFF
    return f"{number % 1_000_000:06d}"


class Credentials:
    def __init__(self, state_dir):
        self.path = state_dir / "panel-auth.sqlite3"

    @contextmanager
    def connect(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        flags = (
            os.O_CREAT | os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        )
        with os.fdopen(os.open(self.path, flags, 0o600), "rb") as file:
            mode = os.fstat(file.fileno()).st_mode
            if not stat.S_ISREG(mode) or (os.name == "posix" and stat.S_IMODE(mode) != 0o600):
                raise ValueError("The panel credentials must be a regular file with mode 0600.")
        db = sqlite3.connect(self.path)
        try:
            if not db.execute("SELECT 1 FROM sqlite_master WHERE name = 'failures'").fetchone():
                db.executescript("BEGIN IMMEDIATE;" + _SCHEMA + "COMMIT;")
            with db:
                yield db
        finally:
            db.close()

    def configure(self, *, reset=False):
        secret = base64.b32encode(secrets.token_bytes(20)).decode("ascii")
        codes = []
        for _ in range(8):
            raw = secrets.token_hex(12).upper()
            codes.append("-".join(raw[i : i + 8] for i in range(0, 24, 8)))
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if not reset and db.execute("SELECT 1 FROM totp").fetchone():
                raise ValueError("TOTP is already set up. Use lore totp reset --yes to replace it.")
            db.execute("PRAGMA secure_delete = ON")
            db.execute("INSERT OR REPLACE INTO totp VALUES (1, ?, -1)", (secret,))
            db.execute("DELETE FROM recovery")
            db.executemany("INSERT INTO recovery VALUES (?)", ((digest(code),) for code in codes))
            db.execute("DELETE FROM sessions")
            db.execute("DELETE FROM failures")
        params = urlencode(
            {"secret": secret, "issuer": "Lore", "algorithm": "SHA1", "digits": 6, "period": 30}
        )
        return secret, f"otpauth://totp/Lore:Panel?{params}", codes

    def status(self):
        with self.connect() as db:
            return (
                bool(db.execute("SELECT 1 FROM totp").fetchone()),
                db.execute("SELECT count(*) FROM recovery").fetchone()[0],
            )

    @staticmethod
    def accept(db, code, current):
        row = db.execute("SELECT secret, last_step FROM totp").fetchone()
        if row is None:
            return False
        secret, last = row
        if _CODE.fullmatch(code):
            steps = (current, current - 1, current + 1)
            matches = [
                step
                for step in steps
                if step >= 0 and hmac.compare_digest(totp_code(secret, step), code)
            ]
            if matches and min(matches) > last:
                db.execute("UPDATE totp SET last_step = ?", (max(matches),))
                return True
        elif _RECOVERY.fullmatch(code):
            return db.execute("DELETE FROM recovery WHERE hash = ?", (digest(code),)).rowcount == 1
        return False
