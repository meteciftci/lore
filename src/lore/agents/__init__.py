"""Detect, install, uninstall, check, and test the Lore integration of coding agents."""

import http.client
import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from lore.auth import read_token, token
from lore.config import Config
from lore.core.session_registry import DIAGNOSTIC_SESSION_ID
from lore.hooks import shape

from .adapters import ADAPTERS, Context
from .files import ConfigError, apply, diff, plan, state

NAMES = tuple(ADAPTERS)
_SAMPLE = {
    "claude": {
        "session_id": DIAGNOSTIC_SESSION_ID, "hook_event_name": "SessionStart", "source": "startup",
    },
    "codex": {
        "session_id": DIAGNOSTIC_SESSION_ID, "hook_event_name": "SessionStart", "source": "startup",
    },
    "agy": {"conversationId": DIAGNOSTIC_SESSION_ID, "hookEventName": "SessionStart"},
}


@dataclass(frozen=True)
class Detection:
    agent: str
    binary: str | None
    config_dir: Path | None


def validate_url(url: str) -> str:
    """Return the server origin, or raise ValueError for anything but http(s)://host[:port]."""
    try:
        parts = urlsplit(url)
        host, _ = parts.hostname, parts.port
    except ValueError:
        raise ValueError("The Lore URL is not valid.") from None
    if parts.scheme not in ("http", "https") or not host:
        raise ValueError("The Lore URL must start with http:// or https:// and name a host.")
    if parts.username or parts.password or parts.query or parts.fragment or parts.path not in (
        "", "/"
    ):
        raise ValueError("The Lore URL must be a plain origin without credentials or a path.")
    return f"{parts.scheme}://{parts.netloc}"


def context(
    config: Config, home: Path, *, url: str | None = None, create: bool = False,
    explicit_home: bool = True,
) -> Context:
    host = "127.0.0.1" if config.host in ("0.0.0.0", "::") else config.host
    host = f"[{host}]" if ":" in host else host
    secret = error = None
    try:
        secret = token(config.state_dir) if create else read_token(config.state_dir)
    except FileNotFoundError:
        error = "there is no token file yet"
    except (OSError, ValueError) as problem:
        error = str(problem)
    claude_dir = codex_dir = None
    if not explicit_home:
        claude_dir = Path(os.environ["CLAUDE_CONFIG_DIR"]) if os.environ.get(
            "CLAUDE_CONFIG_DIR") else None
        codex_dir = Path(os.environ["CODEX_HOME"]) if os.environ.get("CODEX_HOME") else None
    return Context(
        home, validate_url(url or f"http://{host}:{config.port}"), config.state_dir,
        sys.executable, secret, error, claude_dir, codex_dir,
    )


def detect(where: Path | Context) -> list[Detection]:
    ctx = where if isinstance(where, Context) else Context(where, "", Path(), "")
    search = os.pathsep.join(
        filter(None, (str(ctx.home / ".local" / "bin"), os.environ.get("PATH")))
    )
    found = []
    for name, adapter in ADAPTERS.items():
        spec = adapter(ctx)
        found.append(Detection(name, shutil.which(spec.binary, path=search),
                               spec.config_dir if spec.config_dir.is_dir() else None))
    return found


def _selected(agent: str, ctx: Context) -> list[str]:
    if agent != "all":
        return [agent]
    return [item.agent for item in detect(ctx) if item.binary or item.config_dir]


# The manifest records which files Lore created (only those may be deleted again) and the
# executable it baked into each agent's configuration.
def _manifest_path(ctx: Context) -> Path:
    return ctx.state_dir / "agents-manifest.json"


def _load_manifest(ctx: Context) -> dict:
    try:
        data = json.loads(_manifest_path(ctx).read_text())
        return {"created": list(data.get("created", [])), "executables": dict(
            data.get("executables", {}))}
    except (OSError, ValueError, AttributeError, TypeError):
        return {"created": [], "executables": {}}


def _save_manifest(ctx: Context, data: dict) -> None:
    ctx.state_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        "w", dir=ctx.state_dir, prefix=".manifest-", delete=False
    ) as file:
        temporary = Path(file.name)
        try:
            os.fchmod(file.fileno(), 0o600)
            json.dump(data, file, indent=2)
            file.close()
            os.replace(temporary, _manifest_path(ctx))
        finally:
            temporary.unlink(missing_ok=True)


def command(
    action: str, agent: str, ctx: Context, *, dry_run: bool = False
) -> tuple[int, list[str]]:
    """Run one `lore agents` action and return the exit code and the lines to print."""
    if action == "detect":
        lines = [
            f"{item.agent}: {'found ' + item.binary if item.binary else 'binary not found'}; "
            f"config {item.config_dir or 'not found'}"
            for item in detect(ctx)
        ]
        return 0, lines
    names = _selected(agent, ctx)
    if not names:
        return 0, ["No supported agent detected."]
    code, lines = 0, []
    for name in names:
        spec = ADAPTERS[name](ctx)
        try:
            if action in ("install", "uninstall"):
                report, failed = _change(
                    name, spec, ctx, install=action == "install", dry_run=dry_run
                )
                code, lines = code or int(failed), lines + report
            elif action == "status":
                lines += _status(name, spec, ctx)
            else:
                failed, report = _test(name, spec, ctx)
                code, lines = code or failed, lines + report
        except ConfigError as error:
            code, lines = 1, lines + [f"{name}: error: {error}"]
        except OSError as error:
            code, lines = 1, lines + [f"{name}: error: {error.strerror or error}"]
    return code, lines


def _kind(change) -> str:
    return "create" if change.before is None else "delete" if change.after is None else "modify"


def _change(name, spec, ctx, *, install: bool, dry_run: bool) -> tuple[list[str], bool]:
    if install and not dry_run and spec.needs_token and ctx.token is None:
        raise ConfigError(
            f"The MCP token is unavailable ({ctx.token_error or 'unknown reason'}); "
            "fix the token file in the state directory and retry."
        )
    manifest = _load_manifest(ctx)
    changes = plan(spec.components, install=install, owned=frozenset(manifest["created"]))
    verb = "install" if install else "uninstall"
    if not changes:
        return [f"{name}: nothing to {verb}", *_notes(spec, install)], False
    lines = []
    if dry_run:
        for change in changes:
            label = f"{change.component.path} ({change.component.name})"
            lines.append(f"{name}: would {_kind(change)} {label}")
            lines.append(diff(change, ctx.redact).rstrip("\n"))
        return lines, False
    failed = False
    created = set(manifest["created"])
    for change, backup, error in apply(changes, ctx.state_dir / "agents.lock"):
        label = f"{change.component.path} ({change.component.name})"
        if error:
            failed = True
            lines.append(f"{name}: not changed {label}: {error}")
            continue
        done = {"create": "created", "delete": "deleted", "modify": "updated"}[_kind(change)]
        lines.append(f"{name}: {done} {label}")
        if backup:
            lines.append(f"  backup: {backup}")
        key = str(change.component.path)
        if change.before is None:
            created.add(key)
        elif change.after is None:
            created.discard(key)
    manifest["created"] = sorted(created)
    if install:
        manifest["executables"][name] = ctx.launcher[0]
    else:
        manifest["executables"].pop(name, None)
    _save_manifest(ctx, manifest)
    return lines + _notes(spec, install), failed


def _notes(spec, install: bool) -> list[str]:
    return [f"  note: {note}" for note in [*spec.warnings, *(spec.notes if install else [])]]


def component_status(spec) -> list[tuple[str, str, str]]:
    parts = []
    for component in spec.components:
        try:
            parts.append((component.name, state(component), ""))
        except ConfigError as error:
            parts.append((component.name, "drifted", str(error)))
    return parts


def _status(name, spec, ctx) -> list[str]:
    status = component_status(spec)
    parts = [f"{part}={value}" + (f" ({error})" if error else "")
             for part, value, error in status]
    states = {value for _, value, _ in status}
    overall = states.pop() if len(states) == 1 else "drifted"
    lines = [f"{name}: {overall} ({', '.join(parts)})"]
    baked = _load_manifest(ctx)["executables"].get(name)
    if baked and not Path(baked).exists():
        lines.append(f"  note: the executable baked into the configuration no longer exists: "
                     f"{baked}; run `lore agents install` again")
    return lines + _notes(spec, False)


def _mcp_initialize(ctx: Context) -> str | None:
    """Return an error text, or None when the MCP endpoint accepts the token."""
    parts = urlsplit(ctx.mcp_url)
    body = json.dumps({
        "jsonrpc": "2.0", "id": 1, "method": "initialize",
        "params": {"protocolVersion": "2025-03-26", "capabilities": {},
                   "clientInfo": {"name": "lore-agents-test", "version": "0"}},
    })
    try:
        if parts.scheme == "https":
            import ssl

            connection = http.client.HTTPSConnection(
                parts.hostname, parts.port, timeout=3, context=ssl.create_default_context()
            )
        else:
            connection = http.client.HTTPConnection(parts.hostname, parts.port, timeout=3)
        try:
            connection.request("POST", parts.path, body, {
                "Authorization": f"Bearer {ctx.token}", "Content-Type": "application/json",
                "Accept": "application/json, text/event-stream"})
            status = connection.getresponse().status
        finally:
            connection.close()
    except (OSError, http.client.HTTPException) as error:
        return f"server unreachable ({type(error).__name__})"
    return None if status == 200 else f"MCP endpoint answered HTTP {status}"


def _test(name, spec, ctx) -> tuple[int, list[str]]:
    installed = all(state(c) == "installed" for c in spec.components)
    checks = [("files installed", None if installed else "run `lore agents install` first")]
    if ctx.token is None:
        checks.append(("token", f"the MCP token is unavailable ({ctx.token_error})"))
    else:
        checks.append(("MCP endpoint accepts the token", _mcp_initialize(ctx)))
        sample = json.dumps({**_SAMPLE[name], "cwd": str(ctx.home)})
        try:
            run = subprocess.run(
                [*shlex.split(ctx.hook(name)), "--context-only"],
                check=False, input=sample, capture_output=True,
                text=True, timeout=5,
            )
            output = json.loads(run.stdout) if run.stdout.strip() else None
        except (OSError, ValueError, subprocess.TimeoutExpired):
            output = None
        expected = shape(name, "")
        problem = None
        if output is None:
            problem = "the hook printed nothing (server down, wrong token, or timeout)"
        elif set(output) != set(expected) or "Lore context" not in json.dumps(output):
            problem = "unexpected hook output format"
        checks.append(("hook returns context in the agent format", problem))
    lines = [f"{name}:"] + [f"  {'FAIL' if err else 'ok'}: {label}" + (f" - {err}" if err else "")
                            for label, err in checks]
    return int(any(err for _, err in checks)), lines + _notes(spec, False)
