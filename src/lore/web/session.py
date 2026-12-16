"""Server-side panel sessions and login attempt windows."""

from collections import OrderedDict
from dataclasses import dataclass
from threading import Lock
from time import time

from .auth import Credentials, digest, is_token, random_token

COOKIE = "lore_session"
IDLE = 12 * 3600
MAX_AGE = 7 * 86400


@dataclass(frozen=True)
class Session:
    csrf: str
    expires: float


class Sessions:
    def __init__(self, credentials: Credentials, clock=time):
        self.credentials = credentials
        self.clock = clock
        self.cache: OrderedDict[str, Session] = OrderedDict()
        self.lock = Lock()

    def login(self, peer, code, previous=""):
        now = self.clock()
        with self.credentials.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("DELETE FROM failures WHERE attempted <= ?", (now - 3600,))
            total, local = db.execute(
                "SELECT count(*), count(CASE WHEN peer = ? AND attempted > ? THEN 1 END) "
                "FROM failures",
                (peer, now - 300),
            ).fetchone()
            if total >= 20 or local >= 5:
                return "locked", None
            if not db.execute("SELECT 1 FROM totp").fetchone():
                return "setup", None
            if not self.credentials.accept(db, code.strip().upper(), int(now) // 30):
                db.execute("INSERT INTO failures VALUES (?, ?)", (peer, now))
                return ("locked" if local == 4 or total == 19 else "invalid"), None
            token = random_token()
            db.execute("DELETE FROM sessions WHERE expires <= ?", (now,))
            db.execute(
                "INSERT INTO sessions VALUES (?, ?, ?, ?)",
                (digest(token), random_token(), now, now + IDLE),
            )
            if is_token(previous):
                db.execute("DELETE FROM sessions WHERE hash = ?", (digest(previous),))
        if is_token(previous):
            with self.lock:
                self.cache.pop(digest(previous), None)
        return "ok", token

    def get(self, token, *, refresh=False):
        if not is_token(token):
            return None
        key = digest(token)
        now = self.clock()
        with self.lock, self.credentials.connect() as db:
            if refresh:
                row = db.execute(
                    "UPDATE sessions SET expires = min(created + ?, max(expires, ?)) "
                    "WHERE hash = ? AND expires > ? RETURNING csrf, expires",
                    (MAX_AGE, now + IDLE, key, now),
                ).fetchone()
            else:
                row = db.execute(
                    "SELECT csrf, expires FROM sessions WHERE hash = ? AND expires > ?",
                    (key, now),
                ).fetchone()
            if row is None:
                self.cache.pop(key, None)
                return None
            session = self.cache.get(key)
            if session is None or (session.csrf, session.expires) != row:
                session = Session(*row)
                self.cache[key] = session
            self.cache.move_to_end(key)
            if len(self.cache) > 256:
                self.cache.popitem(last=False)
            return session

    def logout(self, token):
        key = digest(token)
        with self.lock, self.credentials.connect() as db:
            db.execute("DELETE FROM sessions WHERE hash = ?", (key,))
            self.cache.pop(key, None)
