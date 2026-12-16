"""Store the shared token and authenticate MCP HTTP requests."""

import hmac
import os
import re
import secrets
import stat
import tempfile
from collections import OrderedDict
from pathlib import Path
from time import monotonic

from mcp.server.transport_security import TransportSecurityMiddleware, TransportSecuritySettings
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from lore.private_files import regular_file, tighten, write_new_at

_TOKEN_NAME = "mcp.token"
_FAILURE_LIMIT = 5
_LOCKOUT_SECONDS = 30


def _read_token(path: Path) -> str:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    with os.fdopen(os.open(path, flags), "rb") as file:
        mode = os.fstat(file.fileno()).st_mode
        if not stat.S_ISREG(mode) or (os.name == "posix" and stat.S_IMODE(mode) != 0o600):
            raise ValueError("The MCP token must be a regular file with mode 0600.")
        value = file.read(64).strip()
    return _validate_token(value)


def _validate_token(value: bytes) -> str:
    if not re.fullmatch(rb"[A-Za-z0-9_-]{43}", value):
        raise ValueError("The MCP token file is invalid.")
    return value.decode("ascii")


def initialize_token(parent: int, state_dir: Path) -> None:
    try:
        os.stat(_TOKEN_NAME, dir_fd=parent, follow_symlinks=False)
    except FileNotFoundError:
        try:
            write_new_at(parent, _TOKEN_NAME, secrets.token_urlsafe(32).encode("ascii") + b"\n")
        except FileExistsError:
            pass
        else:
            return
    with regular_file(parent, _TOKEN_NAME) as file:
        tighten(file.fileno(), 0o600, state_dir / _TOKEN_NAME)
        _validate_token(file.read(64).strip())


def read_token(state_dir: Path) -> str:
    return _read_token(state_dir / _TOKEN_NAME)


def token_status(state_dir: Path) -> tuple[bool, float | None]:
    path = state_dir / _TOKEN_NAME
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False, None
    present = stat.S_ISREG(info.st_mode) and stat.S_IMODE(info.st_mode) == 0o600
    return present, info.st_mtime if present else None


def token(state_dir: Path, *, rotate: bool = False) -> str:
    path = state_dir / _TOKEN_NAME
    if not rotate:
        try:
            return _read_token(path)
        except FileNotFoundError:
            pass
    state_dir.mkdir(parents=True, exist_ok=True)
    value = secrets.token_urlsafe(32)
    with tempfile.NamedTemporaryFile(dir=state_dir, prefix=".token-", delete=False) as file:
        temporary = Path(file.name)
        try:
            if os.name == "posix":
                os.fchmod(file.fileno(), 0o600)
            file.write(value.encode("ascii") + b"\n")
            file.flush()
            os.fsync(file.fileno())
            file.close()
            if rotate:
                os.replace(temporary, path)
            else:
                try:
                    os.link(temporary, path)
                except FileExistsError:
                    return _read_token(path)
        finally:
            temporary.unlink(missing_ok=True)
    return value


class BearerAuth:
    """Authenticate every MCP and hook request and briefly lock out repeated failures per peer."""

    def __init__(
        self,
        app: ASGIApp,
        state_dir: Path,
        path: str,
        security: TransportSecuritySettings,
        prefix: str | None = None,
    ):
        self.app = app
        self.token_path = state_dir / _TOKEN_NAME
        self.path = path
        self.prefix = prefix
        self.security = TransportSecurityMiddleware(security)
        self.failures: OrderedDict[str, tuple[int, float]] = OrderedDict()

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or not (
            scope["path"].rstrip("/") == self.path
            or (self.prefix and scope["path"].startswith(self.prefix))
        ):
            await self.app(scope, receive, send)
            return

        # Check Host and Origin before consulting the peer's authentication state.
        request = Request(scope)
        rejection = await self.security.validate_request(request)
        if rejection is not None:
            # Report disallowed Origins as misdirected requests, like disallowed Hosts.
            if rejection.status_code == 403:
                rejection.status_code = 421
            await rejection(scope, receive, send)
            return

        scheme, _, presented = request.headers.get("authorization", "").partition(" ")
        if scheme.lower() == "bearer" and presented.strip():
            peer = (scope.get("client") or ("unknown", 0))[0]
            now = monotonic()
            attempts, deadline = self.failures.get(peer, (0, now))
            if now >= deadline:
                attempts = 0
                deadline = now + _LOCKOUT_SECONDS
            if attempts < _FAILURE_LIMIT:
                try:
                    expected = _read_token(self.token_path).encode("ascii")
                except (OSError, ValueError):
                    response = JSONResponse(
                        {"error": "Authentication unavailable"}, status_code=503
                    )
                    await response(scope, receive, send)
                    return
                if hmac.compare_digest(presented.encode("latin-1"), expected):
                    self.failures.pop(peer, None)
                    await self.app(scope, receive, send)
                    return

                self.failures[peer] = (
                    attempts + 1,
                    now + _LOCKOUT_SECONDS if attempts + 1 == _FAILURE_LIMIT else deadline,
                )
                self.failures.move_to_end(peer)
                if len(self.failures) > 4096:
                    self.failures.popitem(last=False)

        response = JSONResponse(
            {"error": "Authentication required"},
            status_code=401,
            headers={"WWW-Authenticate": "Bearer"},
        )
        await response(scope, receive, send)
