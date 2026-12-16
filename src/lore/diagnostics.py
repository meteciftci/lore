"""Report installation and service checks without printing raw diagnostic data."""

import http.client
import json
import os
import re
import shutil
import sqlite3
import stat
import subprocess
import sys
from contextlib import closing
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path

import yaml
from starlette.requests import Request

from lore import systemd
from lore.agents import command, context
from lore.auth import read_token
from lore.backup import last_backup
from lore.config import (
    Config,
    config_values,
    default_config_path,
    host_authority,
    host_literal,
    is_loopback,
    load_config,
    public_config,
)
from lore.core.embeddings import load_extension
from lore.core.store import Store
from lore.web.auth import Credentials, totp_code
from lore.web.csrf import same_origin

_ERRORS = (OSError, ValueError, TypeError, sqlite3.Error, subprocess.SubprocessError)
_MIN_FREE = 100 * 1024**2


@dataclass
class Check:
    name: str
    status: str
    message: str
    hint: str = ""


def _readonly(path: Path) -> sqlite3.Connection:
    if not stat.S_ISREG(path.lstat().st_mode):
        raise ValueError("Expected a regular SQLite file.")
    # An idle WAL database has no sidecars. Immutable mode prevents SQLite from
    # creating them during inspection. An active WAL needs its shared memory.
    wal = path.with_name(path.name + "-wal")
    shm = path.with_name(path.name + "-shm")
    if wal.exists() and not shm.is_file():
        raise ValueError("WAL shared memory is unavailable.")
    uri = path.as_uri() + ("?mode=ro" if wal.exists() else "?mode=ro&immutable=1")
    return sqlite3.connect(uri, uri=True, timeout=0.25)


def _totp_secret(config: Config) -> str | None:
    path = Credentials(config.state_dir).path
    try:
        mode = path.lstat().st_mode
    except FileNotFoundError:
        return None
    if stat.S_IMODE(mode) != 0o600:
        raise ValueError("Unsafe credentials permissions.")
    with closing(_readonly(path)) as db:
        row = db.execute("SELECT secret FROM totp WHERE id = 1").fetchone()
    return row[0] if row else None


def credential_values(config: Config):
    for read, argument in ((read_token, config.state_dir), (_totp_secret, config)):
        try:
            if secret := read(argument):
                yield secret
        except _ERRORS:
            pass


def _model(cache: Path) -> bool:
    if not cache.is_dir():
        return False
    # Keep library output out of the report and bound model initialization time.
    return systemd.run(
        sys.executable, "-B", "-c",
        "import sys; from pathlib import Path; "
        "from lore.core.embeddings import probe_cached_model; "
        "sys.exit(not probe_cached_model(Path(sys.argv[1])))",
        str(cache), timeout=30,
    ).returncode == 0


def _index_counts(config: Config) -> tuple[int, int, bool]:
    store = Store(config.data_root, create=False)
    if not store.root.is_dir():
        raise ValueError("Missing data root.")
    expected = {}
    for path in store.active_paths():
        try:
            record = store.read(path, check_secrets=True)
        except (ValueError, yaml.YAMLError):
            continue
        if record.visibility == "normal":
            expected[path.as_posix()] = record.revision
    with closing(_readonly(config.state_dir / "index.sqlite3")) as db, db:
        db.execute("BEGIN")
        indexed = dict(db.execute("SELECT path, revision FROM notes"))
        full_text = dict(db.execute("SELECT rowid, path FROM notes_fts"))
        row_ids = dict(db.execute("SELECT seq, path FROM notes"))
    return len(expected), len(indexed), indexed == expected and row_ids == full_text


def _directory(path: Path, forbidden: int) -> bool:
    info = path.stat()
    return (
        stat.S_ISDIR(info.st_mode) and not info.st_mode & forbidden
        and os.access(path, os.R_OK | os.W_OK | os.X_OK)
    )


def _free_space(*paths: Path) -> int:
    return min(
        shutil.disk_usage(next(item for item in (path, *path.parents) if item.exists())).free
        for path in paths
    )


def _firewall() -> str:
    try:
        result = systemd.run("ufw", "status", env={**os.environ, "LC_ALL": "C"})
        if result.returncode == 0:
            for line in result.stdout.lower().splitlines():
                if line.strip() == "status: active":
                    return "active"
                if line.strip() == "status: inactive":
                    return "inactive"
        else:
            message = (result.stdout + "\n" + result.stderr).lower()
            if any(text in message for text in ("need to be root", "must be root", "requires root")):
                return "root-required"
    except _ERRORS:
        pass
    return "unknown"


def _panel_settings(config: Config) -> bool:
    from lore.server import _transport_security

    names = _transport_security(config).allowed_hosts
    wildcards = {"0.0.0.0", "[::]", f"0.0.0.0:{config.port}", f"[::]:{config.port}"}
    candidates = (
        set(names) - wildcards if config.host in {"0.0.0.0", "::"} else
        {f"{host_literal(config.host.lower())}:{config.port}"} & set(names)
    )
    for authority in candidates:
        origin = f"http://{authority}".encode()
        request = Request({
            "type": "http", "scheme": "http", "method": "POST",
            "headers": [(b"host", authority.encode()), (b"origin", origin)],
        })
        if same_origin(request):
            return True
    return False


def doctor(*, json_output: bool = False) -> int:
    checks = []

    def report(name, status, message, hint=""):
        checks.append(Check(name, status, message, hint))

    def check(name, probe, good, bad, hint, *, severity="FAIL"):
        try:
            ok = probe()
        except _ERRORS:
            ok = False
        report(name, "OK" if ok else severity, good if ok else bad, "" if ok else hint)

    version = ".".join(map(str, sys.version_info[:3]))
    check("python", lambda: sys.version_info >= (3, 13), version, f"{version} is unsupported.",
          "Run Lore with Python 3.13 or newer.")

    config = None
    try:
        config = load_config()
        try:
            values = config_values(config.config_path or default_config_path())
        except FileNotFoundError:
            report("config", "WARN", "Using defaults without a configuration file.", "Run lore init.")
        else:
            if public_config(values) != values:
                report("config", "FAIL", "Unknown configuration keys.",
                       "Check top-level settings and the server, search, backup and projects fields.")
            else:
                report("config", "OK", "Configuration is valid.")
    except _ERRORS:
        report("config", "FAIL", "Configuration could not be parsed or validated.",
               "Check config.toml syntax, value types and storage paths.")

    def fts():
        with closing(sqlite3.connect(":memory:")) as db:
            db.execute("CREATE VIRTUAL TABLE probe USING fts5(body)")
            db.enable_load_extension(True)
            db.enable_load_extension(False)
        return True

    def vec():
        with closing(sqlite3.connect(":memory:")) as db:
            load_extension(db)
            return bool(db.execute("SELECT vec_version()").fetchone()[0])

    check("sqlite", fts, f"SQLite {sqlite3.sqlite_version} supports FTS5 and extension loading.",
          f"SQLite {sqlite3.sqlite_version} lacks FTS5 or extension loading.",
          "Use a Python build linked against SQLite with FTS5 and extension loading.")
    check("sqlite_vec", vec, "sqlite-vec loads.", "sqlite-vec failed to load.",
          "Reinstall Lore in its virtual environment.")

    if config is not None:
        _storage(check, report, config)
        _network(check, report, config)
        _agents(report, config)
    else:
        for name in ("data_root", "state_dir", "token", "totp", "fastembed", "index", "disk",
                     "backup", "bind", "panel", "firewall", "mcp", "watcher", "agents"):
            report(name, "WARN", "Check skipped because the configuration is invalid.",
                   "Fix config.toml and run lore doctor again.")

    try:
        state = systemd.service_state()
        active = state is not None and state.get("ActiveState") == "active"
        report("systemd", "OK" if active else "WARN" if state is None else "FAIL",
               "User service is active." if active else
               "No user unit is installed." if state is None else "User service is inactive or failed.",
               "" if active else "Run lore service install." if state is None else
               "Run lore service status and inspect the journal.")
    except _ERRORS:
        report("systemd", "FAIL", "The user manager did not report the service state.",
               "Run lore service status from a systemd user session.")
    status, hint = systemd.linger_status()
    report("linger", "OK" if status == "on" else "WARN", f"User lingering is {status}.", hint)

    failed = any(item.status == "FAIL" for item in checks)
    if json_output:
        print(json.dumps({"ok": not failed, "checks": [asdict(item) for item in checks]}))
    else:
        for item in checks:
            suffix = f" {item.hint}" if item.hint else ""
            print(f"{item.status:<4} {item.name}: {item.message}{suffix}")
    return int(failed)


def _storage(check, report, config):
    check("data_root", lambda: _directory(config.data_root, 0o002),
          "Data root is accessible and not world-writable.", "Data root is missing or unsafe.",
          "Run lore init for a missing root or remove world-write permission.")
    check("state_dir", lambda: stat.S_IMODE(config.state_dir.stat().st_mode) == 0o700
          and _directory(config.state_dir, 0o077),
          "State directory is accessible and has mode 0700.",
          "State directory is missing, inaccessible or has permissions other than 0700.",
          "Run lore init if it is missing, or use chmod 700 on the state directory.")
    check("token", lambda: bool(read_token(config.state_dir)),
          "MCP token is present with mode 0600.", "MCP token is missing, unreadable or unsafe.",
          "Run lore init for a missing token or fix mcp.token permissions to 0600.")

    try:
        secret = _totp_secret(config)
        if secret:
            if not isinstance(secret, str) or not re.fullmatch(r"[A-Z2-7]{32}", secret):
                raise ValueError("Invalid TOTP secret.")
            totp_code(secret, 0)
            report("totp", "OK", "TOTP is configured and its database has mode 0600.")
        else:
            report("totp", "WARN", "TOTP is unconfigured.", "Run lore totp setup.")
    except _ERRORS:
        report("totp", "FAIL", "The TOTP database is unreadable or unsafe.",
               "Check panel-auth.sqlite3 and set its mode to 0600.")
    if config.search_mode == "basic":
        report("fastembed", "OK", "Basic search is configured. The model is optional.")
    else:
        check("fastembed", lambda: _model(config.model_cache_dir), "Cached FastEmbed model loads.",
              "The cached FastEmbed model is missing or could not load.",
              "Start Lore once with model network access or set search.mode to basic.",
              severity="WARN")

    try:
        files, rows, consistent = _index_counts(config)
        report("index", "OK" if consistent else "FAIL",
               f"{rows} index rows for {files} eligible Markdown files."
               + ("" if consistent else " The index differs from disk."),
               "" if consistent else "Run lore reindex.")
    except FileNotFoundError:
        report("index", "WARN", "The index has not been built.", "Run lore reindex.")
    except _ERRORS:
        report("index", "FAIL", "The index could not be checked.", "Run lore reindex.")

    check("disk", lambda: _free_space(
        config.data_root, config.state_dir, config.model_cache_dir,
        config.backup_dir,
    ) >= _MIN_FREE, "At least 100 MiB free on storage filesystems.",
          "Free disk space is below 100 MiB or unavailable.",
          "Free disk space on the data, state, model cache or backup filesystem.")
    try:
        latest = last_backup(config)
        days = max(0, (datetime.now(UTC) - latest).days) if latest else None
        report("backup", "OK" if days is not None and days < 2 else "WARN",
               f"Last backup was {days} day(s) ago." if days is not None else "No backup recorded.",
               "Run lore backup." if days is None or days >= 2 else "")
    except _ERRORS:
        report("backup", "WARN", "Backup age is unavailable.", "Check the backup directory.")


def _network(check, report, config):
    loopback = is_loopback(config.host)
    host = host_literal(config.host.lower())
    names = {name.lower() if host_authority(name) else host_literal(name.lower())
             for name in config.allowed_hosts}
    check("bind", lambda: loopback or bool({host, f"{host}:{config.port}"} & names),
          "Bind address and allowed_hosts are consistent.",
          "The non-loopback bind address is missing from allowed_hosts.",
          "Add the bind IP and IP:port to allowed_hosts.", severity="WARN")
    check("panel", lambda: _panel_settings(config), "Panel accepts its configured same-origin URL.",
          "The configured panel URL does not pass Host/Origin validation.",
          "Configure a concrete bind IP and matching allowed_hosts.")
    firewall = _firewall()
    if firewall == "root-required":
        report("firewall", "INFO", "Reading UFW status requires root.",
               "Run sudo ufw status to check manually.")
    else:
        report("firewall", "OK" if firewall == "active" else "WARN", f"Firewall status is {firewall}.",
               "" if firewall == "active" else "Verify that the panel port is limited to the work network.")

    try:
        health = systemd.health(config)
        report("mcp", "OK" if health is not None else "WARN",
               "Lore responded to /health." if health is not None else "Lore is not listening.",
               "" if health is not None else "Run lore serve or lore service install.")
    except (*_ERRORS, AttributeError, http.client.HTTPException):
        report("mcp", "FAIL", "No valid Lore /health response.",
               "Check the bind address, port and Lore service logs.")
        health = None
    if health is None:
        report("watcher", "WARN", "Watcher status is unavailable.", "Start Lore and rerun doctor.")
    else:
        watcher, reconcile = health
        if watcher == "active" and reconcile == "ready":
            report("watcher", "OK", "Watcher is active and reconciliation is ready.")
        elif watcher == "stopped" or reconcile == "failed":
            report("watcher", "FAIL", "Watcher or reconciliation failed.",
                   "Check Lore service logs and run lore reindex.")
        else:
            report("watcher", "WARN", "Watcher or reconciliation is pending or has warnings.",
                   "Recheck once startup completes and verify vault paths.")


def _agents(report, config):
    try:
        code, lines = command(
            "status", "all", context(config, Path.home(), explicit_home=False),
        )
    except _ERRORS:
        code, lines = 1, []
    states = {
        name: line.split(": ", 1)[1].split(" ", 1)[0]
        for line in lines for name in ("claude", "codex", "agy") if line.startswith(f"{name}: ")
    }
    labels = {"installed", "configured", "absent", "missing", "drifted", "error:"}
    details = ", ".join(
        f"{name}={state if state in labels else 'unknown'}" for name, state in states.items()
    )
    if code or any(state in {"drifted", "error:"} for state in states.values()):
        report("agents", "FAIL", details or "Adapter status failed.",
               "Run lore agents status and repair the affected adapter.")
    elif not states or any(state not in {"installed", "configured"} for state in states.values()):
        report("agents", "WARN", details or "No supported agent detected.",
               "Run lore agents install for the agents you use.")
    else:
        report("agents", "OK", details)
