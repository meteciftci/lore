"""Maintain external agent CLIs from the shell."""

import fcntl
import json
import os
import pwd
import re
import selectors
import shutil
import signal
import stat
import subprocess
import tomllib
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from tempfile import NamedTemporaryFile
from time import monotonic

from lore import agents
from lore.config import default_config_path, load_config
from lore.core.privacy import PrivacyError, validate_write
from lore.diagnostics import credential_values
from lore.private_files import regular_file, write_new_at
from lore.tool_paths import ToolPaths
from lore.tool_state import STATE_FILE, read_tool_state

_DEFAULTS = """\
# Set enabled = false to exclude a tool from updates.
""" + "".join(
    f'\n[tools.{name}]\nexecutable = "{name}"\nversion_args = ["--version"]\n'
    'update_args = ["update"]\nenabled = true\n'
    + ('ignore_paths = ["~/.codex/packages/app-server-daemon"]\n' if name == "codex" else "")
    for name in agents.NAMES
)
_VERSION = re.compile(r"(?<![\w.-])v?(\d+(?:\.\d+)+(?:[-+][\w.+-]+)?)(?![\w.-])", re.ASCII)
_ANSI = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\))")
_CREDENTIAL = re.compile(
    r"(?i)\bbearer\s+\S+|[\w-]*(?:token|password|passwd|secret|api[_-]?key)\b[\"']?\s*[:=]"
    r"|://[^/\s:@]+:[^/\s@]+@|\b(?:sk-ant-|AIza)[\w-]+"
)
_CAPTURE_BYTES = 8192
_OUTPUT_CHARS = 400
_VERSION_TIMEOUT = 10
_UPDATE_TIMEOUT = 300
_NODE_OPTIONS = {
    "-C", "-r", "--conditions", "--env-file", "--env-file-if-exists", "--experimental-loader",
    "--experimental-policy", "--icu-data-dir", "--import", "--inspect-port", "--loader",
    "--max-http-header-size", "--max-old-space-size", "--require", "--stack-size",
    "--title", "--tls-cipher-list",
}


class UnsafeExecutable(ValueError):
    pass


@dataclass(frozen=True)
class Tool:
    name: str
    executable: str
    version_args: tuple[str, ...]
    update_args: tuple[str, ...]
    enabled: bool
    ignore_paths: tuple[str, ...] = ()


def _config_directory(path, paths):
    directory = paths.checked(path.parent, directory=True, create=True)
    if directory is None:
        raise ValueError("Refusing to use tools.toml in an unsafe configuration directory.")
    return directory


def load_tools_config():
    paths = ToolPaths()
    path = default_config_path()
    directory = _config_directory(path, paths)
    config_file = directory / path.name
    if os.path.lexists(config_file) and paths.checked(config_file) is None:
        raise ValueError("Refusing to use an unsafe config.toml for tool maintenance.")
    return load_config()


def load_tools(config, paths=None):
    paths = paths if paths is not None else ToolPaths()
    path = (config.config_path or default_config_path()).with_name("tools.toml")
    directory = _config_directory(path, paths)
    parent = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        try:
            os.stat(path.name, dir_fd=parent, follow_symlinks=False)
        except FileNotFoundError:
            with suppress(FileExistsError):
                write_new_at(parent, path.name, _DEFAULTS.encode())
        with regular_file(parent, path.name) as file:
            info = os.fstat(file.fileno())
            if info.st_mode & 0o022 or info.st_uid != os.getuid():
                raise ValueError("tools.toml must be owned by you and never group/world writable.")
            data = tomllib.load(file)
    finally:
        os.close(parent)

    tables = data.get("tools", {})
    if set(data) - {"tools"} or not isinstance(tables, dict):
        raise ValueError("Use [tools.NAME] tables in tools.toml.")
    tools = []
    for name, entry in tables.items():
        if (
            not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]*", name)
            or not isinstance(entry, dict)
            or set(entry) - {"ignore_paths"} != {"executable", "version_args", "update_args", "enabled"}
        ):
            raise ValueError("Invalid tools.toml definition.")
        executable = entry["executable"]
        ignore = entry.get("ignore_paths", [])
        if not isinstance(ignore, list) or not all(
            isinstance(item, str) and Path(item).expanduser().is_absolute() for item in ignore
        ):
            raise ValueError(f"Invalid tools.toml ignore_paths for {name}.")
        if (
            not isinstance(executable, str) or not executable or "\0" in executable
            or ("/" in executable and not Path(executable).is_absolute())
            or type(entry["enabled"]) is not bool
            or not all(
                isinstance(args, list) and all(isinstance(arg, str) and "\0" not in arg
                                               for arg in args)
                for args in (entry["version_args"], entry["update_args"])
            )
        ):
            raise ValueError(f"Invalid tools.toml fields for {name}.")
        tools.append(Tool(name, executable, tuple(entry["version_args"]),
                          tuple(entry["update_args"]), entry["enabled"],
                          tuple(ignore)))
    return tools


def tool_environment(paths=None):
    paths = paths if paths is not None else ToolPaths()
    home = Path.home()
    entries = [str(home / ".local/bin"), *os.get_exec_path(), "/usr/local/bin", "/usr/bin", "/bin"]
    environment = {
        key: os.environ[key] for key in (
            "LANG", "LC_ALL", "LC_CTYPE", "XDG_CONFIG_HOME", "XDG_DATA_HOME",
            "XDG_CACHE_HOME", "XDG_STATE_HOME", "CLAUDE_CONFIG_DIR", "CODEX_HOME",
        ) if key in os.environ
    }
    return environment | {
        "HOME": str(home),
        "PATH": os.pathsep.join(p for p in dict.fromkeys(entries)
                               if paths.checked(p, directory=True) is not None),
        "TERM": "dumb",
        "NO_COLOR": "1",
    }


def _executable(tool, env, paths):
    path = shutil.which(tool.executable, path=env["PATH"])
    if path is None:
        return None
    if paths.checked(path) is None:
        raise UnsafeExecutable
    # Preserve argv[0] for symlink-based launchers that depend on their invocation name.
    return Path(path)


def _script_arg(image, arguments):
    if image.startswith("node"):
        value_options = _NODE_OPTIONS
        inline_options = {"-e", "-p", "--eval", "--print", "-"}
    elif image.startswith("python"):
        value_options = {"-W", "-X", "--check-hash-based-pycs"}
        inline_options = {"-c", "-m", "-"}
    elif image in {"sh", "bash", "dash", "zsh"}:
        value_options = {"-o", "+o", "-O", "+O", "--init-file", "--rcfile"}
        inline_options = {"-c", "-s", "-"}
    elif image in {"bun", "deno"}:
        value_options = {"-r", "--preload", "--config", "-c", "--env-file", "--cwd", "--import"}
        inline_options = {"-e", "--eval", "eval", "-"}
    else:
        return ""

    args = iter(arguments)
    for arg in args:
        if arg in value_options:
            next(args, None)
        elif arg.partition("=")[0] in inline_options:
            return ""
        elif image.startswith("python") and arg.startswith(("-c", "-m")):
            return ""  # Python accepts attached source and module arguments.
        elif image in {"sh", "bash", "dash", "zsh"} and re.fullmatch(r"-[a-zA-Z]*[cs][a-zA-Z]*", arg):
            return ""
        elif arg == "--":
            return next(args, "")
        elif image in {"bun", "deno"} and arg == "run":
            continue
        elif not arg.startswith(("-", "+")):
            return arg
    return ""


def is_running(executable, proc=Path("/proc"), ignore=()):
    """Recognize native processes and interpreter-backed launchers of this user."""
    target = executable.resolve()
    names = {target.name, executable.name}
    ignored = [Path(item).expanduser() for item in ignore]
    for process in proc.iterdir():
        if not process.name.isdecimal():
            continue
        try:
            if process.stat().st_uid != os.getuid():
                continue
            image = (process / "exe").readlink()
            image = Path(str(image).removesuffix(" (deleted)"))
            if any(image.is_relative_to(root) for root in ignored):
                continue  # A separately installed background service, not this CLI.
            if image == target or image.name in names:
                return True
            argv = os.fsdecode((process / "cmdline").read_bytes()).split("\0")
        except OSError:
            # A process can exit or become non-inspectable during the scan.
            continue
        for arg in (argv[0], _script_arg(image.name, argv[1:])):
            path = Path(arg)
            if path.name == executable.name:
                return True
            # Another process controls its argv. A bad path should only affect this argument.
            with suppress(OSError, RuntimeError):
                if path.is_absolute() and path.resolve() == target:
                    return True
    return False


@contextmanager
def _update_lock():
    directory = Path(pwd.getpwuid(os.getuid()).pw_dir) / ".local/state/lore"
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = directory / "tools-update.lock"
    flags = os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK
    with os.fdopen(os.open(path, flags, 0o600), "r+b") as file:
        info = os.fstat(file.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise ValueError("Unsafe updater lock file.")
        try:
            fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError("A Lore tool update is already running.") from None
        yield


def _run(executable, args, env, timeout):
    """Capture a bounded prefix, draining the pipe and timing out the process group."""
    deadline = monotonic() + timeout
    output = bytearray()
    overflow = False
    try:
        with subprocess.Popen(
            [executable, *args], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT, start_new_session=True, cwd=env["HOME"], env=env,
        ) as process, selectors.DefaultSelector() as selector:
            try:
                selector.register(process.stdout, selectors.EVENT_READ)
                while selector.get_map():
                    remaining = deadline - monotonic()
                    if remaining <= 0 or not selector.select(remaining):
                        raise subprocess.TimeoutExpired(process.args, timeout)
                    chunk = os.read(process.stdout.fileno(), _CAPTURE_BYTES)
                    if not chunk:
                        break
                    room = _CAPTURE_BYTES - len(output)
                    output.extend(chunk[:room])
                    overflow |= len(chunk) > room
                code = process.wait(timeout=max(0, deadline - monotonic()))
                result = "ok" if code == 0 else f"exit {code}"
            except BaseException as error:
                with suppress(ProcessLookupError):
                    os.killpg(process.pid, signal.SIGKILL)
                if not isinstance(error, subprocess.TimeoutExpired):
                    raise
                result = "timeout"
    except OSError:
        return "could not start", ""
    # Discard the final incomplete line when capture stopped in the middle of it.
    text = (
        output.rpartition(b"\n")[0] if overflow or result == "timeout" else output
    ).decode(errors="replace")
    return result, text + ("\n[output truncated]" if overflow else "")


def _clean_output(text, secrets):
    text = _ANSI.sub("", text)
    for secret in secrets:
        if len(secret) < 4 or secret.isdecimal():
            # Short values and numeric switches can also be part of a dotted version.
            text = re.sub(rf"(?<![\w.+-]){re.escape(secret)}(?![\w.+-])", "[redacted]", text)
        else:
            text = text.replace(secret, "[redacted]")
    if "PRIVATE KEY" in text.upper() or "<secret" in text.lower() or "<private" in text.lower():
        return "[redacted]"
    lines = []
    for line in text.splitlines():
        try:
            if _CREDENTIAL.search(line):
                raise PrivacyError
            validate_write(line, "normal", filesystem_path=True)
        except PrivacyError:
            line = "[redacted]"
        lines.append(" ".join(line.split()))
    text = " ".join(filter(None, lines))
    text = "".join(char for char in text if char.isprintable())
    return text[:_OUTPUT_CHARS - 1] + "…" if len(text) > _OUTPUT_CHARS else text


def _version(tool, executable, env, secrets):
    result, output = _run(executable, tool.version_args, env, _VERSION_TIMEOUT)
    safe = _clean_output(output, secrets)
    match = _VERSION.search(safe) if result == "ok" else None
    return (match[1], "") if match else (None, f"version: {result} {safe}".strip())


def _test_updated_agent(name, config, secrets):
    context = agents.context(config, Path.home(), explicit_home=False)
    try:
        components = agents.component_status(agents.ADAPTERS[name](context))
    except OSError:
        return {"result": "failed", "output": "Could not inspect Lore integration files."}
    if all(value == "missing" for _, value, _ in components):
        return {"result": "skipped: integration not installed", "output": ""}
    code, lines = agents.command("test", name, context)
    return {
        "result": "failed" if code else "passed",
        "output": _clean_output("\n".join(lines), secrets),
    }


def _apply_update(tool, executable, env, secrets, config, paths, record):
    old, problem = _version(tool, executable, env, secrets)
    record["old_version"] = old
    if not old:
        record.update(result="version check failed", output=problem)
        return
    record["version"] = old
    if paths.checked(executable) is None:
        raise UnsafeExecutable
    if is_running(executable, ignore=tool.ignore_paths):
        record["result"] = "skipped: running"
        return

    result, output = _run(executable, tool.update_args, env, _UPDATE_TIMEOUT)
    record["output"] = _clean_output(output, secrets)
    replacement = _executable(tool, env, paths)
    new, problem = (
        _version(tool, replacement, env, secrets) if replacement
        else (None, "version: executable missing after update")
    )
    record.update(new_version=new, version=new or old,
                  output=_clean_output(output + "\n" + problem, secrets))
    if result != "ok":
        record["result"] = result
    elif new is None:
        record["result"] = "version check failed"
    else:
        record["result"] = "updated" if old != new else "unchanged"
    if new and new != old and tool.name in agents.NAMES:
        record["agent_test"] = _test_updated_agent(tool.name, config, secrets)


def _update(tool, env, secrets, config, previous, paths):
    record = {
        "old_version": None, "new_version": None, "result": "missing", "output": "",
        "version": previous.get("version"), "agent_test": None,
    }
    try:
        executable = _executable(tool, env, paths) if tool.enabled else None
        if not tool.enabled:
            record["result"] = "disabled"
        elif executable and is_running(executable, ignore=tool.ignore_paths):
            record.update(result="skipped: running", old_version=record["version"])
        elif executable:
            _apply_update(tool, executable, env, secrets, config, paths, record)
    except UnsafeExecutable:
        record["result"] = "unsafe executable"
    return record | {"timestamp": datetime.now(UTC).isoformat()}


def _save_state(directory, state):
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    with NamedTemporaryFile("w", dir=directory, delete=False) as file:
        path = Path(file.name)
        try:
            os.fchmod(file.fileno(), 0o600)
            json.dump(state, file, indent=2)
            file.flush()
            os.fsync(file.fileno())
            os.replace(path, directory / STATE_FILE)
        finally:
            path.unlink(missing_ok=True)


def command(config, action):
    paths = ToolPaths()
    definitions = load_tools(config, paths)
    if action == "list":
        for tool in definitions:
            print(f"{tool.name}: {'enabled' if tool.enabled else 'disabled'} ({tool.executable})")
        return 0

    env = tool_environment(paths)
    secrets = sorted({
        *credential_values(config),
        *(value for key, value in os.environ.items() if value and
          re.search(r"TOKEN|PASSWORD|SECRET|API_?KEY|CREDENTIAL", key, re.IGNORECASE)),
    }, key=len, reverse=True)
    if action == "status":
        state = read_tool_state(config.state_dir)
        for tool in definitions:
            try:
                executable = _executable(tool, env, paths) if tool.enabled else None
                if executable:
                    status = _version(tool, executable, env, secrets)[0] or "version unavailable"
                else:
                    status = "missing" if tool.enabled else "disabled"
            except UnsafeExecutable:
                status = "unsafe executable"
            previous = state.get(tool.name)
            last = previous.get("result") if isinstance(previous, dict) else None
            print(f"{tool.name}: {status}; last update: {last or 'no record'}")
        return 0

    with _update_lock():
        state = read_tool_state(config.state_dir)
        failed = False
        for tool in definitions:
            previous = state.get(tool.name)
            record = _update(
                tool, env, secrets, config, previous if isinstance(previous, dict) else {}, paths,
            )
            state[tool.name] = record
            _save_state(config.state_dir, state)
            print(f"{tool.name}: {record['result']}")
            if test := record["agent_test"]:
                print(f"  agent test: {test['result']}")
                failed |= test["result"] == "failed"
            failed |= record["result"] not in {
                "disabled", "missing", "skipped: running", "updated", "unchanged",
            }
        return int(failed)
