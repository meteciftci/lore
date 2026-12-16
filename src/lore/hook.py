"""Lore hook client: ask the server for session context, fail open.

Standard library only and no heavy imports, so it starts fast. Any failure prints nothing
and exits 0, so an agent session is never blocked by Lore.
"""

import json
import os
import re
import select
import socket
import sys
import time
from urllib.parse import urlsplit

TIMEOUT = 1.0
STDIN_WAIT = 0.3
_LOG_LIMIT = 32 * 1024
_TOKEN_FILE = "mcp.token"
_TOKEN = re.compile(r"[A-Za-z0-9_-]{43}")
_NAME = re.compile(r"[a-z0-9-]{1,32}")
_HOST = re.compile(r"[A-Za-z0-9._-]+|[0-9A-Fa-f:.]+")
_PAYLOAD_FIELDS = {
    "claude": (("session_id", "session_id"), ("cwd", "cwd"), ("prompt", "prompt"),
               ("transcript_path", "transcript_path")),
    "codex": (("session_id", "session_id"), ("cwd", "cwd"), ("prompt", "prompt"),
              ("transcript_path", "transcript_path")),
    "agy": (("conversationId", "session_id"), ("cwd", "cwd"), ("lastUserInput", "prompt"),
            ("transcriptPath", "transcript_path")),
}


class HookError(Exception):
    """A failure with a short reason code that is safe to log."""


def default_state_dir() -> str:
    if value := os.environ.get("LORE_STATE_DIR"):
        return value
    if sys.platform == "darwin":
        return os.path.expanduser("~/Library/Application Support/lore")
    if sys.platform == "win32":
        return os.path.join(os.environ.get("LOCALAPPDATA", os.path.expanduser("~")), "lore")
    base = os.environ.get("XDG_DATA_HOME") or os.path.expanduser("~/.local/share")
    return os.path.join(base, "lore")


def read_token(state_dir: str) -> str:
    value = os.environ.get("LORE_TOKEN", "").strip()
    if not value:
        try:
            with open(os.path.join(state_dir, _TOKEN_FILE), encoding="ascii") as file:
                value = file.read(128).strip()
        except (OSError, UnicodeDecodeError):
            raise HookError("no-token") from None
    if not _TOKEN.fullmatch(value):
        raise HookError("bad-token")
    return value


def _connect(host: str, port: int, deadline: float) -> socket.socket:
    last: OSError = OSError("no address")
    for family, kind, proto, _, address in socket.getaddrinfo(host, port, type=socket.SOCK_STREAM):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError
        candidate = socket.socket(family, kind, proto)
        candidate.settimeout(remaining)
        try:
            candidate.connect(address)
            return candidate
        except OSError as error:
            candidate.close()
            last = error
    raise last


def post(url: str, secret: str, event: str, payload: dict, deadline: float) -> str:
    if not _NAME.fullmatch(event) or not _TOKEN.fullmatch(secret):
        raise HookError("bad-request")
    parts = urlsplit(url)
    host = parts.hostname or ""
    if parts.scheme not in ("http", "https") or not _HOST.fullmatch(host):
        raise HookError("bad-url")
    secure = parts.scheme == "https"
    port = parts.port or (443 if secure else 80)
    authority = f"[{host}]:{port}" if ":" in host else f"{host}:{port}"
    body = json.dumps(payload).encode()
    request = (
        f"POST /hook/{event} HTTP/1.1\r\nHost: {authority}\r\n"
        f"Authorization: Bearer {secret}\r\nContent-Type: application/json\r\n"
        f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n"
    ).encode() + body
    try:
        with _connect(host, port, deadline) as s:
            if secure:
                import ssl

                s = ssl.create_default_context().wrap_socket(s, server_hostname=host)
            s.sendall(request)
            data = b""
            while len(data) < 1 << 20:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError
                s.settimeout(remaining)
                chunk = s.recv(65536)
                if not chunk:
                    break
                data += chunk
    except TimeoutError:
        raise HookError("timeout") from None
    except (OSError, ValueError):
        raise HookError("connect") from None
    head, _, text = data.partition(b"\r\n\r\n")
    try:
        status = int(head.split(b" ", 2)[1])
    except (IndexError, ValueError):
        raise HookError("bad-response") from None
    if status == 204:
        return ""
    if status != 200 or b"chunked" in head.lower():
        raise HookError(f"status-{status}")
    return text.decode("utf-8")


def _log(state_dir: str, agent: str, event: str, reason: str) -> None:
    try:
        path = os.path.join(state_dir, "hook.log")
        try:
            if os.path.getsize(path) > _LOG_LIMIT:
                os.replace(path, path + ".1")
        except OSError:
            pass
        stamp = time.strftime("%Y-%m-%dT%H:%M:%S%z")
        clean = [re.sub(r"[^A-Za-z0-9_.-]", "?", item)[:32] for item in (agent, event, reason)]
        line = f"{stamp} {' '.join(clean)}\n".encode("ascii", "replace")
        descriptor = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        with os.fdopen(descriptor, "wb") as file:
            file.write(line)
    except OSError:
        pass


def _stdin(wait_until: float) -> dict:
    """Read the agent's JSON from stdin, but never wait past `wait_until`."""
    try:
        descriptor = sys.stdin.fileno()
        if os.isatty(descriptor):
            return {}
        data = b""
        while len(data) < 1 << 20:
            if os.name == "posix":
                left = max(wait_until - time.monotonic(), 0)
                ready, _, _ = select.select([descriptor], [], [], left)
                if not ready:
                    break
            chunk = os.read(descriptor, 65536)
            if not chunk:
                break
            data += chunk
        value = json.loads(data or b"{}")
    except (AttributeError, OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _arguments(argv: list[str]) -> tuple[list[str], dict[str, str]]:
    positional, options, items = [], {}, iter(argv)
    for item in items:
        if item in ("--url", "--state-dir"):
            options[item] = next(items, "")
        elif item == "--context-only":
            options[item] = "1"
        elif not item.startswith("--"):
            positional.append(item)
    return positional, options


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    positional, options = _arguments(argv)
    state_dir = options.get("--state-dir") or default_state_dir()
    agent, event = (positional + ["", ""])[:2]
    try:
        if agent == "headers":
            sys.stdout.write(json.dumps({"Authorization": f"Bearer {read_token(state_dir)}"}))
            return 0
        if agent not in _PAYLOAD_FIELDS or not _NAME.fullmatch(event):
            raise HookError("usage")
        started = time.monotonic()
        deadline = started + TIMEOUT
        data = _stdin(started + STDIN_WAIT)
        payload = {"agent": agent, "event": event}
        for source, target in _PAYLOAD_FIELDS[agent]:
            if isinstance(data.get(source), str):
                payload[target] = data[source]
        if event == "session-start":
            if "--context-only" in options:
                payload["context_only"] = True
            if not payload.get("cwd"):
                try:
                    payload["cwd"] = os.getcwd()
                except OSError:
                    pass
        url = options.get("--url") or os.environ.get("LORE_URL") or "http://127.0.0.1:8765"
        text = post(url, read_token(state_dir), event, payload, deadline).strip()
        if text:
            if not isinstance(json.loads(text), dict):
                raise HookError("bad-json")
            sys.stdout.write(text + "\n")
    except HookError as error:
        _log(state_dir, agent, event, str(error))
    except Exception as error:  # noqa: BLE001 - a hook must never break the agent
        _log(state_dir, agent, event, type(error).__name__)
    try:
        sys.stdout.flush()
    except OSError:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
