import json
import os
import shlex
import shutil
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from stat import S_IMODE
from types import SimpleNamespace

import pytest

from lore import agents, systemd, tool_paths, tools
from lore.auth import token
from lore.cli import main
from lore.config import load_config
from lore.tool_state import STATE_FILE, read_tool_state


@pytest.fixture
def sandbox(tmp_path, monkeypatch):
    home = tmp_path / "home"
    bin_dir = home / ".local/bin"
    bin_dir.mkdir(parents=True)
    for directory in (home, bin_dir.parent, bin_dir):
        directory.chmod(0o755)
    config = tmp_path / 'config %n $CONFIG "quoted".toml'
    config.write_text("search.mode = 'basic'\n")
    config.chmod(0o600)
    monkeypatch.setenv("HOME", str(home))
    account = SimpleNamespace(
        pw_dir=str(home), pw_name="fixture", pw_uid=os.getuid(), pw_gid=bin_dir.stat().st_gid,
    )
    monkeypatch.setattr(tools.pwd, "getpwuid", lambda uid: account)
    monkeypatch.setattr(tools.pwd, "getpwall", lambda: [account])
    monkeypatch.setattr(tool_paths.grp, "getgrgid",
                        lambda gid: SimpleNamespace(gr_name="fixture", gr_mem=[]))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.setenv("LORE_CONFIG_PATH", str(config))
    monkeypatch.setenv("LORE_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("LORE_DATA_ROOT", str(tmp_path / "data"))
    monkeypatch.setenv("PATH", str(bin_dir))
    monkeypatch.delenv("CODEX_HOME", raising=False)
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    proc = tmp_path / "proc"
    proc.mkdir()
    running = tools.is_running
    monkeypatch.setattr(tools, "is_running", lambda path, ignore=(): running(path, proc, ignore))
    return load_config(), bin_dir, proc


def script(path, code):
    path.write_text(f"#!{sys.executable}\n{code}")
    path.chmod(0o700)
    return path


def configure(config, path, *, name="claude", args=("update",), enabled=True):
    definition = (
        f"[tools.{name}]\nexecutable = {json.dumps(str(path))}\n"
        f'version_args = ["--version"]\nupdate_args = {json.dumps(args)}\n'
        f'enabled = {str(enabled).lower()}\n'
    )
    path = config.config_path.with_name("tools.toml")
    path.write_text(definition)
    path.chmod(0o600)


def test_list_creates_defaults_and_keeps_local_definitions(sandbox, capsys):
    config, _, _ = sandbox
    assert main(["tools", "list"]) == 0
    assert capsys.readouterr().out.splitlines() == [
        f"{name}: enabled ({name})" for name in ("claude", "codex", "agy")
    ]
    definitions = tools.load_tools(config)
    assert all(tool.update_args == ("update",) for tool in definitions)
    path = config.config_path.with_name("tools.toml")
    assert S_IMODE(path.stat().st_mode) == 0o600
    configure(config, "fictional", name="fictional", enabled=False)
    original = path.read_bytes()
    assert main(["tools", "status"]) == 0
    assert "fictional: disabled" in capsys.readouterr().out
    assert path.read_bytes() == original
    assert main(["tools", "update"]) == 0
    assert read_tool_state(config.state_dir)["fictional"]["result"] == "disabled"


@pytest.mark.parametrize("unsafe", ["group", "world", "symlink", "dangling"])
def test_unsafe_tools_config_is_refused(sandbox, unsafe, capsys):
    config, _, _ = sandbox
    path = config.config_path.with_name("tools.toml")
    target = path.with_name("elsewhere.toml")
    if unsafe in {"symlink", "dangling"}:
        if unsafe == "symlink":
            target.write_text("[tools]")
        path.symlink_to(target)
    else:
        path.write_text("[tools]")
        path.chmod(0o620 if unsafe == "group" else 0o602)
    with pytest.raises(SystemExit) as error:
        main(["tools", "update"])
    assert error.value.code == 1
    assert "tools.toml" in capsys.readouterr().err
    assert not config.state_dir.exists()
    if unsafe == "dangling":
        assert not target.exists()


def test_update_records_versions_and_runs_existing_test(sandbox, monkeypatch, capsys):
    config, bin_dir, _ = sandbox
    secret = token(config.state_dir)
    assert agents.command("install", "claude", agents.context(config, Path.home()))[0] == 0
    monkeypatch.setenv("FAKE_API_TOKEN", "plain-fixture-secret")
    executable = script(bin_dir / "claude", f"""\
import os
import sys
from pathlib import Path
version = Path(__file__).with_suffix(".version")
assert sys.argv[0] == __file__
assert os.path.isabs(sys.argv[0])
assert not sys.stdin.isatty() and not sys.stdout.isatty()
assert sys.stdin.read() == ""
assert "FAKE_API_TOKEN" not in os.environ
if sys.argv[1:] == ["--version"]:
    print("Fake Claude", version.read_text() if version.exists() else "1.2.3")
else:
    assert sys.argv[1:] == ["update", "; echo never $(command)"]
    version.write_text("1.3.0")
    print("updated")
    print("Authorization: Bearer header-secret")
    print("api_token: assigning a multiline-shaped secret")
    print("plain-fixture-secret")
    print({secret!r})
    print("X" * 1000)
""")
    configure(config, executable, args=("update", "; echo never $(command)"))
    calls = []

    def fake_agent_test(action, agent, ctx, **kwargs):
        calls.append((action, agent, ctx.state_dir))
        return 0, ["fake hook passed"]

    monkeypatch.setattr(agents, "command", fake_agent_test)
    assert main(["tools", "status"]) == 0
    assert "1.2.3; last update: no record" in capsys.readouterr().out
    assert main(["tools", "update"]) == 0
    state = config.state_dir / STATE_FILE
    assert S_IMODE(state.stat().st_mode) == 0o600
    record = read_tool_state(config.state_dir)["claude"]
    assert (record["old_version"], record["new_version"], record["version"]) == (
        "1.2.3", "1.3.0", "1.3.0"
    )
    assert record["result"] == "updated"
    assert datetime.fromisoformat(record["timestamp"]).utcoffset().total_seconds() == 0
    assert record["agent_test"] == {"result": "passed", "output": "fake hook passed"}
    assert calls == [("test", "claude", config.state_dir)]
    assert len(record["output"]) <= 400 and record["output"].endswith("…")
    assert "[redacted]" in record["output"]
    for value in (secret, "header-secret", "multiline-shaped", "plain-fixture-secret"):
        assert value not in state.read_text()
    assert main(["tools", "update"]) == 0
    assert read_tool_state(config.state_dir)["claude"]["result"] == "unchanged"
    assert len(calls) == 1


def test_running_skip_then_timeout_and_lock(sandbox, monkeypatch, capsys):
    config, bin_dir, proc = sandbox
    executable = script(bin_dir / "fake tool", """\
import sys
import time
if sys.argv[1:] == ["--version"]:
    print("4.2.0")
else:
    print("started", flush=True)
    time.sleep(30)
""")
    configure(config, executable, name="future")
    process = proc / "12345"
    process.mkdir()
    (process / "exe").symlink_to(sys.executable)
    (process / "cmdline").write_bytes(os.fsencode(sys.executable) + b"\0" +
                                      os.fsencode(executable) + b"\0")
    assert main(["tools", "update"]) == 0
    record = read_tool_state(config.state_dir)["future"]
    assert record["result"] == "skipped: running"
    assert "skipped: running" in capsys.readouterr().out

    with monkeypatch.context() as mock:
        mock.setattr(tools.os, "getuid", lambda: process.stat().st_uid + 1)
        assert not tools.is_running(executable)

    (process / "exe").unlink()
    with tools._update_lock(), pytest.raises(SystemExit) as error:
        main(["tools", "update"])
    assert error.value.code == 1
    assert "already running" in capsys.readouterr().err

    monkeypatch.setattr(tools, "_UPDATE_TIMEOUT", 0.5)
    assert main(["tools", "update"]) == 1
    record = read_tool_state(config.state_dir)["future"]
    assert record["result"] == "timeout"
    assert record["old_version"] == record["new_version"] == "4.2.0"
    assert record["output"] == "started"


def test_timer_cli_uses_fake_systemctl_and_leaves_lore_service_alone(sandbox):
    config, bin_dir, _ = sandbox
    calls = bin_dir / "calls"
    script(bin_dir / "systemctl", f"""\
import json
import sys
with open({str(calls)!r}, "a") as file:
    print(json.dumps(sys.argv[1:]), file=file)
""")
    assert main(["tools", "timer", "install"]) == 0
    directory = systemd.unit_dir()
    service = directory / "lore-tools-update.service"
    timer = directory / "lore-tools-update.timer"
    server = directory / "lore.service"
    server.write_text("existing Lore service")
    assert "Persistent=true" in timer.read_text()
    assert "RandomizedDelaySec=" in timer.read_text()
    assert "lore.service" not in service.read_text()
    assert "tools update" in service.read_text()
    assert config.config_path.with_name("tools.toml").exists()
    assert main(["tools", "timer", "uninstall"]) == 0
    assert not timer.exists() and not service.exists()
    assert server.read_text() == "existing Lore service"
    assert [json.loads(line) for line in calls.read_text().splitlines()] == [
        ["--user", "daemon-reload"],
        ["--user", "enable", "--now", "lore-tools-update.timer"],
        ["--user", "disable", "--now", "lore-tools-update.timer"],
        ["--user", "stop", "lore-tools-update.service"],
        ["--user", "daemon-reload"],
    ]


@pytest.mark.skipif(not shutil.which("systemd-analyze"), reason="requires systemd's unit parser")
def test_systemd_parser_accepts_generated_units_with_special_paths(sandbox, tmp_path, monkeypatch):
    config, _, _ = sandbox
    analyzer = shutil.which("systemd-analyze", path=os.defpath)
    if analyzer is None:
        pytest.skip("systemd-analyze unavailable in the system executable path")
    runtime = tmp_path / "runtime"
    runtime.mkdir(mode=0o700)
    fake_python = script(tmp_path / 'runtime=prod %n $NAME "python"', "raise SystemExit(0)\n")
    with monkeypatch.context() as mock:
        mock.setattr(systemd.sys, "executable", str(fake_python))
        files = systemd.tools_units(config, str(fake_python.parent))
    paths = []
    for name, contents in files.items():
        path = tmp_path / name
        path.write_text(contents)
        paths.append(path)
    result = subprocess.run(
        [analyzer, "--user", "--man=no", "--generators=no", "verify", *paths],
        env=os.environ | {"XDG_RUNTIME_DIR": str(runtime)},
        capture_output=True, text=True, timeout=10, check=False,
    )
    assert result.returncode == 0, result.stderr
    assert not result.stderr


def proc_entry(proc, pid, image, *argv):
    process = proc / str(pid)
    process.mkdir()
    (process / "exe").symlink_to(proc / image)
    (process / "cmdline").write_bytes(b"\0".join(map(os.fsencode, (image, *argv))) + b"\0")


@pytest.mark.parametrize("error", [NotADirectoryError, OSError])
def test_unresolvable_proc_argument_does_not_abort_updates(sandbox, monkeypatch, error):
    config, bin_dir, proc = sandbox
    executable = script(bin_dir / "fixture", 'print("2.1.3")\n')
    configure(config, executable, name="fixture")
    bad_path = proc / "malformed" / "other"
    proc_entry(proc, 456, "python3", bad_path)
    resolve = Path.resolve

    def proc_resolve(path, *args, **kwargs):
        if path == bad_path:
            raise error("simulated invalid argv pathname")
        return resolve(path, *args, **kwargs)

    monkeypatch.setattr(Path, "resolve", proc_resolve)
    assert main(["tools", "update"]) == 0
    assert read_tool_state(config.state_dir)["fixture"]["result"] == "unchanged"


@pytest.mark.parametrize(("image", "options"), [
    ("node", ("--max-old-space-size", "4096")),
    ("node", ("-r", "dotenv/config")),
    ("python3", ("-W", "ignore")),
])
def test_interpreter_options_do_not_hide_running_tool(sandbox, image, options):
    config, bin_dir, proc = sandbox
    executable = script(bin_dir / "fiction", "raise SystemExit('must not launch')\n")
    configure(config, executable, name="fiction")
    proc_entry(proc, 456, image, *options, executable)
    assert main(["tools", "update"]) == 0
    assert read_tool_state(config.state_dir)["fiction"]["result"] == "skipped: running"


def test_interpreter_script_argument_is_not_mistaken_for_running_tool(sandbox):
    _, bin_dir, proc = sandbox
    executable = script(bin_dir / "fiction", "raise SystemExit(0)\n")
    proc_entry(proc, 456, "node", "-r", "dotenv/config", proc / "other.js", executable)
    assert not tools.is_running(executable)


def test_short_secret_like_environment_flags_do_not_corrupt_version(sandbox, monkeypatch, capsys):
    config, bin_dir, _ = sandbox
    executable = script(bin_dir / "fixture", 'print("fixture 2.1.3")\n')
    configure(config, executable, name="fixture")
    monkeypatch.setenv("DISABLE_SECRET_SCAN", "1")
    monkeypatch.setenv("USE_CREDENTIAL_HELPER", "0")
    monkeypatch.setenv("API_KEY_VERSION", "2")
    assert main(["tools", "status"]) == 0
    assert "fixture: 2.1.3;" in capsys.readouterr().out
    assert main(["tools", "update"]) == 0
    assert read_tool_state(config.state_dir)["fixture"]["new_version"] == "2.1.3"


@pytest.mark.skipif(not Path("/usr/bin/timeout").exists(), reason="systemd units are Linux only")
def test_generated_service_launches_fake_python_whose_path_contains_equals(
    sandbox, tmp_path, monkeypatch,
):
    config, _, _ = sandbox
    fake_python = script(tmp_path / 'runtime=prod %n $NAME "python"', """\
import sys
assert sys.argv[1:] == ["-m", "lore.cli", "tools", "update"]
print("fake Python started")
""")
    with monkeypatch.context() as mock:
        mock.setattr(systemd.sys, "executable", str(fake_python))
        service = systemd.tools_units(config, str(tmp_path))["lore-tools-update.service"]
    exec_start = next(line.removeprefix("ExecStart=:") for line in service.splitlines()
                      if line.startswith("ExecStart=:"))
    argv = shlex.split(exec_start.replace("%%", "%"))
    assert str(fake_python) in argv
    result = subprocess.run(argv, cwd=tmp_path, capture_output=True, text=True, check=False,
                            timeout=5)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "fake Python started"


@pytest.mark.parametrize("writable", ["file", "ancestor", "symlink target"])
def test_update_refuses_untrusted_executable_paths(sandbox, writable):
    config, bin_dir, _ = sandbox
    install_dir = bin_dir / "install"
    install_dir.mkdir(mode=0o755)
    marker = bin_dir / "invoked"
    real = script(install_dir / "fixture", f"""\
from pathlib import Path
Path({str(marker)!r}).touch()
print("1.2.3")
""")
    executable = real
    if writable == "file":
        real.chmod(0o702)
    elif writable == "ancestor":
        install_dir.chmod(0o777)
    else:
        real = real.rename(bin_dir / "safe-target")
        install_dir.chmod(0o777)
        intermediate = install_dir / "target"
        intermediate.symlink_to(real)
        executable = bin_dir / "fixture"
        executable.symlink_to(intermediate)
    configure(config, executable, name="fixture")
    assert main(["tools", "update"]) == 1
    assert not marker.exists()
    assert read_tool_state(config.state_dir)["fixture"]["result"] == "unsafe executable"


def test_path_skips_public_directory_and_finds_trusted_tool(sandbox, tmp_path, monkeypatch, capsys):
    config, _, _ = sandbox
    public, trusted = tmp_path / "public", tmp_path / "trusted"
    for directory in (public, trusted):
        directory.mkdir()
    public.chmod(0o777)
    trusted.chmod(0o755)
    script(public / "fictional", 'print("9.9.9")\n')
    script(trusted / "fictional", 'print("1.2.3")\n')
    monkeypatch.setenv("PATH", os.pathsep.join(map(str, (public, trusted))))
    configure(config, "fictional", name="fiction")
    assert main(["tools", "status"]) == 0
    assert "fiction: 1.2.3;" in capsys.readouterr().out


def test_tools_config_parent_must_be_trusted(sandbox, tmp_path, monkeypatch, capsys):
    parent = tmp_path / "public-config"
    parent.mkdir()
    parent.chmod(0o777)
    config = parent / "config.toml"
    config.write_text("search.mode = 'basic'\n")
    monkeypatch.setenv("LORE_CONFIG_PATH", str(config))
    with pytest.raises(SystemExit) as error:
        main(["tools", "list"])
    assert error.value.code == 1
    assert "tools.toml" in capsys.readouterr().err
    assert not (parent / "tools.toml").exists()


@pytest.mark.parametrize("membership", ["private", "supplementary", "primary"])
def test_user_owned_symlinked_install_respects_private_group(sandbox, monkeypatch, membership):
    config, bin_dir, _ = sandbox
    install = bin_dir / "install"
    install.mkdir()
    install.chmod(0o775)
    real = script(install / "fixture.js", 'print("2.1.3")\n')
    real.chmod(0o770)
    executable = bin_dir / "fictional"
    executable.symlink_to(real)
    configure(config, executable, name="fiction")
    if membership == "supplementary":
        monkeypatch.setattr(tool_paths.grp, "getgrgid",
                            lambda gid: SimpleNamespace(gr_name="fixture", gr_mem=["other"]))
    if membership == "primary":
        owner = tools.pwd.getpwuid(os.getuid())
        other = SimpleNamespace(pw_uid=owner.pw_uid + 1, pw_gid=owner.pw_gid)
        monkeypatch.setattr(tools.pwd, "getpwall", lambda: [owner, other])
    private = membership == "private"
    assert main(["tools", "update"]) == (0 if private else 1)
    assert read_tool_state(config.state_dir)["fiction"]["result"] == (
        "unchanged" if private else "unsafe executable"
    )


def test_update_of_unintegrated_agent_succeeds_and_records_skipped_test(sandbox):
    config, bin_dir, _ = sandbox
    executable = script(bin_dir / "claude", """\
import sys
from pathlib import Path
version = Path(__file__).with_suffix(".version")
if sys.argv[1:] == ["--version"]:
    print(version.read_text() if version.exists() else "1.2.3")
else:
    version.write_text("2.3.4")
""")
    configure(config, executable)
    assert main(["tools", "update"]) == 0
    record = read_tool_state(config.state_dir)["claude"]
    assert record["result"] == "updated"
    assert record["new_version"] == "2.3.4"
    assert record["agent_test"]["result"] == "skipped: integration not installed"


def test_processes_under_ignored_paths_do_not_block_update(sandbox):
    _, bin_dir, proc = sandbox
    executable = script(bin_dir / "fiction", "raise SystemExit(0)\n")
    daemon = bin_dir.parent / "daemon" / "fiction"
    daemon.parent.mkdir()
    daemon.write_text("")
    entry = proc / "789"
    entry.mkdir()
    (entry / "exe").symlink_to(daemon)
    (entry / "cmdline").write_bytes(os.fsencode(daemon) + b"\0app-server\0")
    assert tools.is_running(executable)
    assert not tools.is_running(executable, ignore=(str(daemon.parent),))
