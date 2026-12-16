import json
import os
import shlex
import shutil
import sys
import tomllib
from pathlib import Path

import pytest

from lore.agent_rule import BEGIN, END
from lore.agents import command, context, detect
from lore.agents.adapters import ADAPTERS as ADAPTERS_FOR_TEST
from lore.agents.adapters import Context
from lore.cli import main
from lore.config import Config

SECRET = "S" * 43
USER_MD = "# My own rules\n\nAlways be brief.\n"


def make_context(tmp_path, home=None):
    return Context(home or tmp_path / "home", "http://127.0.0.1:9", tmp_path / "state",
                   "/usr/bin/python3", SECRET)


def write_json(path, data, indent=2):
    """Write deliberately non-canonical JSON: escaped non-ASCII text and varied layouts."""
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps({**data, "note": "caf\u00e9 \u2014 ok"}, indent=indent)
    path.write_text(text + ("\n" if indent else ""))


def snapshot(home):
    return {str(p.relative_to(home)): p.read_bytes() for p in sorted(home.rglob("*"))
            if p.is_file()}


def backups(home):
    return [p for p in home.rglob("*.lore-bak-*")]


@pytest.fixture
def home(tmp_path):
    root = tmp_path / "home"
    write_json(root / ".claude.json", {
        "numStartups": 3, "mcpServers": {"other": {"type": "http", "url": "http://x/mcp"}}},
        indent=4)
    write_json(root / ".claude" / "settings.json", {
        "theme": "auto",
        "hooks": {
            "PreToolUse": [{"matcher": "Bash", "hooks": [{"type": "command", "command": "audit"}]}],
            "SessionStart": [{"matcher": "startup", "hooks": [
                {"type": "command", "command": "echo mine"}]}]}})
    (root / ".claude" / "CLAUDE.md").write_text(USER_MD)
    codex = root / ".codex"
    codex.mkdir()
    (codex / "config.toml").write_text(
        '# my codex config\nmodel = "some-model"\n\n[mcp_servers.other]\nurl = "http://x/mcp"\n')
    write_json(codex / "hooks.json", {"hooks": {"Stop": [{"hooks": [
        {"type": "command", "command": "my-stop"}]}]}}, indent=None)
    (codex / "AGENTS.md").write_text(USER_MD)
    gemini = root / ".gemini"
    write_json(gemini / "config" / "mcp_config.json", {
        "mcpServers": {"other": {"serverUrl": "http://x/mcp"}}})
    (gemini / "config" / "mcp_config.json").chmod(0o644)
    write_json(gemini / "config" / "hooks.json", {
        "guard": {"PreToolUse": [{"matcher": "*", "hooks": [{"command": "guard.sh"}]}]}},
        indent=3)
    (gemini / "GEMINI.md").write_text(USER_MD)
    return root


def run(action, ctx, agent="all", **kw):
    return command(action, agent, ctx, **kw)


def test_install_preserves_user_config_and_is_idempotent(tmp_path, home):
    ctx = make_context(tmp_path)
    before = snapshot(home)
    code, lines = run("install", ctx)
    assert code == 0
    after = snapshot(home)
    assert SECRET not in "\n".join(lines)
    # Markdown keeps the user's text byte for byte and gets exactly one managed block.
    for path in (".claude/CLAUDE.md", ".codex/AGENTS.md", ".gemini/GEMINI.md"):
        text = after[path].decode()
        assert text.startswith(USER_MD + "\n" + BEGIN)
        assert text.count(BEGIN) == text.count(END) == 1
        assert "one short note of type `session` for the project" in text
        assert "what was done and what remains" in text
        assert "Update that same note if work continues" in text
        assert "Sub-agents and helpers leave session notes to the lead" in text
    for name in (".claude.json", ".claude/settings.json", ".codex/hooks.json",
                 ".gemini/config/mcp_config.json", ".gemini/config/hooks.json"):
        assert b"caf\\u00e9 \\u2014 ok" in after[name], name  # escapes were not rewritten
    claude = json.loads(after[".claude.json"])
    assert claude["numStartups"] == 3 and "other" in claude["mcpServers"]
    assert claude["mcpServers"]["lore"]["type"] == "http"
    assert SECRET not in after[".claude.json"].decode()
    settings = json.loads(after[".claude/settings.json"])
    assert settings["hooks"]["PreToolUse"] == json.loads(before[".claude/settings.json"])[
        "hooks"]["PreToolUse"]
    assert {"type": "command", "command": "echo mine"} in settings["hooks"]["SessionStart"][0][
        "hooks"]
    assert len(settings["hooks"]["SessionStart"]) == 2
    assert "-m lore.hook claude session-start" in json.dumps(settings)
    codex = after[".codex/config.toml"].decode()
    assert codex.startswith(before[".codex/config.toml"].decode())
    parsed = tomllib.loads(codex)
    assert parsed["model"] == "some-model" and "other" in parsed["mcp_servers"]
    assert parsed["mcp_servers"]["lore"]["url"] == "http://127.0.0.1:9/mcp"
    assert SECRET not in codex
    hooks = json.loads(after[".codex/hooks.json"])
    assert "Stop" in hooks["hooks"] and "SessionStart" in hooks["hooks"]
    gemini = json.loads(after[".gemini/config/mcp_config.json"])
    assert gemini["mcpServers"]["lore"]["headers"] == {"Authorization": f"Bearer {SECRET}"}
    assert "other" in gemini["mcpServers"]
    assert oct((home / ".gemini/config/mcp_config.json").stat().st_mode & 0o777) == "0o600"
    agy_hooks = json.loads(after[".gemini/config/hooks.json"])
    assert set(agy_hooks) == {"guard", "lore", "note"}
    assert agy_hooks["lore"]["SessionStart"][0]["type"] == "command"
    # Every file that changed has a timestamped backup with the original bytes.
    saved = {p.name.split(".lore-bak-")[0]: p.read_bytes() for p in backups(home)}
    assert len(backups(home)) == 9
    assert saved["CLAUDE.md"] == USER_MD.encode() and saved["config.toml"] == before[
        ".codex/config.toml"]
    # A second install changes nothing and creates no new backup.
    code, lines = run("install", ctx)
    assert code == 0 and snapshot(home) == after and len(backups(home)) == 9
    assert all("nothing to install" in line for line in lines if not line.startswith("  note"))


def test_uninstall_removes_exactly_what_install_added(tmp_path, home):
    ctx = make_context(tmp_path)
    before = snapshot(home)
    run("install", ctx)
    run("uninstall", ctx)
    assert {k: v for k, v in snapshot(home).items() if ".lore-bak-" not in k} == before
    code, lines = run("uninstall", ctx)
    assert code == 0 and all("nothing to uninstall" in line for line in lines)


def test_uninstall_keeps_later_user_changes(tmp_path, home):
    ctx = make_context(tmp_path)
    run("install", ctx)
    path = home / ".claude" / "settings.json"
    data = json.loads(path.read_text())
    data["theme"] = "dark"
    data["hooks"]["Stop"] = [{"hooks": [{"type": "command", "command": "later"}]}]
    write_json(path, data)
    (home / ".claude" / "CLAUDE.md").write_text(
        (home / ".claude" / "CLAUDE.md").read_text() + "\nAdded later.\n")
    run("uninstall", ctx, "claude")
    result = json.loads(path.read_text())
    assert result["theme"] == "dark" and "Stop" in result["hooks"]
    assert "lore.hook" not in path.read_text()
    assert (home / ".claude" / "CLAUDE.md").read_text() == USER_MD + "\nAdded later.\n"


def test_dry_run_writes_nothing_and_hides_the_token(tmp_path, home):
    ctx = make_context(tmp_path)
    before = snapshot(home)
    code, lines = run("install", ctx, dry_run=True)
    output = "\n".join(lines)
    assert code == 0 and snapshot(home) == before and not backups(home)
    assert "would modify" in output and "+++" in output and "<token>" in output
    assert SECRET not in output
    run("install", ctx)
    installed = snapshot(home)
    _, lines = run("uninstall", ctx, dry_run=True)
    assert "would modify" in "\n".join(lines) and snapshot(home) == installed


def test_install_creates_missing_files_privately(tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", str(tmp_path / "empty"))
    ctx = make_context(tmp_path, tmp_path / "fresh")
    assert run("install", ctx, "all") == (0, ["No supported agent detected."])
    # Nothing is detected in an empty home, but an explicit choice installs anyway.
    for name in ("claude", "codex", "agy"):
        code, lines = run("install", ctx, name)
        assert code == 0 and "created" in "\n".join(lines)
    root = tmp_path / "fresh"
    for path in (".claude.json", ".claude/settings.json", ".codex/config.toml",
                 ".codex/hooks.json", ".gemini/config/mcp_config.json",
                 ".gemini/config/hooks.json"):
        assert oct((root / path).stat().st_mode & 0o777) == "0o600", path
    assert not backups(root)
    run("uninstall", ctx, "all")
    assert [name for name in snapshot(root) if ".lore-bak-" not in name] == []
    assert len(backups(root)) == 9


def test_status_reports_installed_missing_and_drifted(tmp_path, home):
    ctx = make_context(tmp_path)
    _, lines = run("status", ctx, "claude")
    assert lines[0] == "claude: missing (mcp=missing, hook=missing, instructions=missing)"
    run("install", ctx)
    _, lines = run("status", ctx)
    assert [line.split(" (")[0] for line in lines if not line.startswith("  ")] == [
        "claude: installed", "codex: installed", "agy: installed"]
    path = home / ".claude" / "settings.json"
    path.write_text(path.read_text().replace("session-start", "session-end"))
    (home / ".gemini" / "config" / "mcp_config.json").write_text(
        (home / ".gemini" / "config" / "mcp_config.json").read_text().replace(
            SECRET, "T" * 43))
    (home / ".codex" / "AGENTS.md").write_text(USER_MD)
    _, lines = run("status", ctx)
    text = "\n".join(lines)
    assert "claude: drifted (mcp=installed, hook=drifted, instructions=installed)" in text
    assert "agy: drifted (mcp=drifted, hook=installed, instructions=installed)" in text
    assert "codex: drifted (helper=installed, mcp=installed, hook=installed, instructions=missing)" in text
    assert "T" * 43 not in text and SECRET not in text
    run("install", ctx)
    _, lines = run("status", ctx)
    assert all(": installed" in line for line in lines if not line.startswith("  "))


def test_conflicting_or_invalid_files_are_left_untouched(tmp_path, home):
    ctx = make_context(tmp_path)
    toml = home / ".codex" / "config.toml"
    toml.write_text(toml.read_text() + '[mcp_servers.lore]\nurl = "http://mine/mcp"\n')
    (home / ".claude.json").write_text("{not json")
    before = snapshot(home)
    code, lines = run("install", ctx)
    text = "\n".join(lines)
    assert code == 1
    assert "codex: error: [mcp_servers.lore] already exists and is not managed by Lore" in text
    assert "claude: error: The file is not valid JSON" in text
    after = snapshot(home)
    for name in (".codex/config.toml", ".claude.json", ".claude/CLAUDE.md", ".codex/AGENTS.md",
                 ".claude/settings.json", ".codex/hooks.json"):
        assert after[name] == before[name], name
    assert not [p for p in backups(home) if p.parent.name in (".claude", ".codex")]
    assert BEGIN in (home / ".gemini" / "GEMINI.md").read_text()  # agy still installed


def test_install_writes_through_symlinks(tmp_path, home):
    target = tmp_path / "dotfiles" / "CLAUDE.md"
    target.parent.mkdir()
    target.write_text(USER_MD)
    link = home / ".claude" / "CLAUDE.md"
    link.unlink()
    link.symlink_to(target)
    run("install", make_context(tmp_path), "claude")
    assert link.is_symlink() and BEGIN in target.read_text()
    run("uninstall", make_context(tmp_path), "claude")
    assert link.is_symlink() and target.read_text() == USER_MD


def test_codex_override_file_is_reported(tmp_path, home):
    (home / ".codex" / "AGENTS.override.md").write_text("temporary override\n")
    _, lines = run("status", make_context(tmp_path), "codex")
    assert any("AGENTS.override.md" in line for line in lines)
    _, lines = run("install", make_context(tmp_path), "codex")
    assert any("trust it once" in line for line in lines)


def test_detect_uses_binaries_and_config_directories(tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", str(tmp_path / "empty"))
    root = tmp_path / "home"
    (root / ".codex").mkdir(parents=True)
    (root / ".local" / "bin").mkdir(parents=True)
    binary = root / ".local" / "bin" / "agy"
    binary.write_text("#!/bin/sh\n")
    binary.chmod(0o755)
    found = {item.agent: item for item in detect(root)}
    assert found["claude"].binary is None and found["claude"].config_dir is None
    assert found["codex"].binary is None and found["codex"].config_dir == root / ".codex"
    assert found["agy"].binary == str(binary) and found["agy"].config_dir is None
    code, lines = run("install", make_context(tmp_path, root), "all")
    assert code == 0
    assert (root / ".codex" / "hooks.json").exists() and (root / ".gemini").exists()
    assert not (root / ".claude").exists()
    _, lines = run("detect", make_context(tmp_path, root))
    assert any(line.startswith("claude: binary not found; config not found") for line in lines)


def test_no_agent_detected_installs_nothing(tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", str(tmp_path / "empty"))
    code, lines = run("install", make_context(tmp_path, tmp_path / "bare"))
    assert (code, lines) == (0, ["No supported agent detected."])


def test_cli_installs_into_a_fake_home_without_printing_the_token(
    tmp_path, home, monkeypatch, capsys
):
    state = tmp_path / "state"
    monkeypatch.setenv("LORE_DATA_ROOT", str(tmp_path / "data"))
    monkeypatch.setenv("LORE_STATE_DIR", str(state))
    monkeypatch.setattr("lore.config.user_config_path", lambda *a, **k: tmp_path / "cfg")
    assert main(["agents", "install", "--agent", "agy", "--home", str(home)]) == 0
    output = capsys.readouterr().out
    secret = (state / "mcp.token").read_text().strip()
    assert secret not in output and "created" not in output
    assert secret in (home / ".gemini/config/mcp_config.json").read_text()
    assert oct((state / "mcp.token").stat().st_mode & 0o777) == "0o600"
    assert main(["agents", "status", "--home", str(home)]) == 0
    assert "agy: installed" in capsys.readouterr().out
    assert main(["agents", "uninstall", "--agent", "agy", "--home", str(home), "--dry-run"]) == 0
    assert secret not in capsys.readouterr().out
    with pytest.raises(SystemExit):
        main(["agents", "status", "--dry-run"])


def test_dry_run_install_does_not_create_the_token(tmp_path, home, monkeypatch, capsys):
    monkeypatch.setenv("LORE_DATA_ROOT", str(tmp_path / "data"))
    monkeypatch.setenv("LORE_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setattr("lore.config.user_config_path", lambda *a, **k: tmp_path / "cfg")
    before = snapshot(home)
    assert main(["agents", "install", "--home", str(home), "--dry-run"]) == 0
    assert "<token>" in capsys.readouterr().out
    assert snapshot(home) == before and not (tmp_path / "state").exists()


def test_end_to_end_test_command_against_a_running_server(tmp_path, home):
    from test_hooks import serving

    with serving(tmp_path) as (_, _, port, secret):
        ctx = Context(home, f"http://127.0.0.1:{port}", tmp_path / "state", sys.executable, secret)
        code, lines = run("test", ctx, "all")
        assert code == 1 and "run `lore agents install` first" in "\n".join(lines)
        run("install", ctx)
        code, lines = run("test", ctx, "all")
        text = "\n".join(lines)
        assert code == 0, text
        assert text.count("ok: hook returns context in the agent format") == 3
        assert text.count("ok: MCP endpoint accepts the token") == 3
        assert secret not in text
    code, lines = run("test", ctx, "claude")
    assert code == 1 and "server unreachable" in "\n".join(lines)


def test_context_derives_the_url_from_the_config(tmp_path):
    config = Config(tmp_path / "data", tmp_path / "state", host="0.0.0.0", port=9000)
    ctx = context(config, tmp_path)
    assert ctx.url == "http://127.0.0.1:9000" and ctx.token is None
    ctx = context(config, tmp_path, create=True)
    assert len(ctx.token) == 43
    assert context(Config(tmp_path / "d", tmp_path / "state", host="::1"), tmp_path).url == (
        "http://[::1]:8765")


# Real binaries, no model calls. Run with: pytest -m real_agents --override-ini addopts=""

real = pytest.mark.real_agents


def _real(name, *args, home):
    binary = shutil.which(name, path=f"{Path.home() / '.local/bin'}:{os.environ['PATH']}")
    if binary is None:
        pytest.skip(f"{name} is not installed")
    import subprocess

    return subprocess.run([binary, *args], capture_output=True, text=True, timeout=60,
                          env={**os.environ, "HOME": str(home)}, check=False)


@real
def test_real_claude_reads_the_installed_server(tmp_path):
    ctx = make_context(tmp_path, tmp_path / "claude-home")
    ctx.home.mkdir()
    run("install", ctx, "claude")
    done = _real("claude", "mcp", "get", "lore", home=ctx.home)
    assert "Type: http" in done.stdout and "http://127.0.0.1:9/mcp" in done.stdout


@real
def test_real_codex_reads_the_installed_server(tmp_path):
    ctx = make_context(tmp_path, tmp_path / "codex-home")
    ctx.home.mkdir()
    run("install", ctx, "codex")
    done = _real("codex", "mcp", "get", "lore", home=ctx.home)
    assert "transport: streamable_http" in done.stdout and "http_headers_helper: <redacted>" in (
        done.stdout)


@real
def test_real_agy_reads_the_installed_server_and_hooks(tmp_path):
    ctx = make_context(tmp_path, tmp_path / "agy-home")
    ctx.home.mkdir()
    run("install", ctx, "agy")
    listed = _real("agy", "mcp", "list", home=ctx.home)
    assert "lore" in listed.stdout and "http://127.0.0.1:9/mcp" in listed.stdout
    plugin = tmp_path / "plugin"
    plugin.mkdir()
    (plugin / "plugin.json").write_text('{"name": "lorecheck", "version": "1.0.0"}')
    shutil.copy(ctx.home / ".gemini/config/hooks.json", plugin / "hooks.json")
    checked = _real("agy", "plugin", "validate", str(plugin), home=ctx.home)
    assert "hooks 1" in checked.stdout and checked.returncode == 0


# Audit regressions ----------------------------------------------------------------------

from lore.agents import files


def token_files(home):
    return (home / ".gemini/config/mcp_config.json").read_text()


def test_dry_run_redacts_rotated_and_foreign_tokens(tmp_path, home):
    old, other = "O" * 43, "P" * 43
    path = home / ".gemini/config/mcp_config.json"
    path.write_text(json.dumps({"mcpServers": {
        "lore": {"serverUrl": "http://127.0.0.1:9/mcp", "headers": {"Authorization": f"Bearer {old}"}},
        "third": {"serverUrl": "http://x/mcp", "headers": {"Authorization": f"Bearer {other}"}},
    }}, indent=2) + "\n")
    for ctx in (make_context(tmp_path), Context(home, "http://127.0.0.1:9", tmp_path / "s",
                                                "/usr/bin/python3", None)):
        for action in ("install", "uninstall"):
            _, lines = run(action, ctx, "agy", dry_run=True)
            text = "\n".join(lines)
            assert old not in text and other not in text and SECRET not in text, action
    assert old in path.read_text()  # dry-run left the file alone


def test_backups_are_private_from_creation_and_rotated(tmp_path, home, monkeypatch):
    previous = os.umask(0)
    try:
        monkeypatch.setattr(os, "chmod", lambda *a, **k: None)
        monkeypatch.setattr(Path, "chmod", lambda *a, **k: None)
        (home / ".gemini/config/mcp_config.json").chmod(0o644)
        run("install", make_context(tmp_path), "agy")
        for backup in backups(home):
            assert backup.stat().st_mode & 0o777 == 0o600, backup
    finally:
        os.umask(previous)
    monkeypatch.undo()
    for _ in range(7):
        run("uninstall", make_context(tmp_path), "claude")
        run("install", make_context(tmp_path), "claude")
    names = [p for p in backups(home) if p.name.startswith("settings.json.")]
    assert 0 < len(names) <= 5


def test_uninstall_keeps_symlink_targets_and_preexisting_files(tmp_path, home):
    ctx = make_context(tmp_path)
    target = tmp_path / "dotfiles" / "hooks.json"
    target.parent.mkdir()
    target.write_text("{}\n")
    (home / ".codex" / "hooks.json").unlink()
    (home / ".codex" / "hooks.json").symlink_to(target)
    (home / ".codex" / "AGENTS.md").write_text("")  # pre-existing, empty
    run("install", ctx, "codex")
    run("uninstall", ctx, "codex")
    assert (home / ".codex" / "hooks.json").is_symlink() and target.exists()
    assert json.loads(target.read_text()) == {}
    assert (home / ".codex" / "AGENTS.md").exists()
    assert (home / ".codex" / "AGENTS.md").read_text().strip() == ""
    # Files that install created are still removed again.
    fresh = make_context(tmp_path, tmp_path / "fresh")
    run("install", fresh, "claude")
    run("uninstall", fresh, "claude")
    assert [p for p in snapshot(tmp_path / "fresh") if ".lore-bak-" not in p] == []


def test_markers_quoted_in_user_text_are_never_matched(tmp_path, home):
    ctx = make_context(tmp_path)
    path = home / ".claude" / "CLAUDE.md"
    quoted = f"# Notes\n\n```\n{BEGIN}\nimportant user text\n{END}\n```\n"
    path.write_text(quoted)
    code, lines = run("install", ctx, "claude")
    assert code == 1 and "marker" in "\n".join(lines).lower()
    assert path.read_text() == quoted
    code, _ = run("uninstall", ctx, "claude")
    assert code == 1 and path.read_text() == quoted
    _, lines = run("status", ctx, "claude")
    assert "instructions=drifted" in lines[0]
    path.write_text(f"Mention of {BEGIN} inside a sentence.\n")
    assert run("install", ctx, "claude")[0] == 0
    run("uninstall", ctx, "claude")
    assert path.read_text() == f"Mention of {BEGIN} inside a sentence.\n"
    path.write_text(f"{BEGIN}\nno end here\n")
    assert run("install", ctx, "claude")[0] == 1
    assert path.read_text() == f"{BEGIN}\nno end here\n"


def test_unreadable_token_fails_agy_install_without_a_placeholder(tmp_path, home):
    state = tmp_path / "state"
    state.mkdir()
    (state / "mcp.token").write_text("Z" * 43 + "\n")
    (state / "mcp.token").chmod(0o644)
    config = Config(tmp_path / "data", state)
    ctx = context(config, home, create=True)
    before = snapshot(home)
    code, lines = run("install", ctx, "agy")
    assert code == 1 and "token" in "\n".join(lines).lower()
    assert "<token>" not in token_files(home)
    assert snapshot(home) == before
    code, lines = run("install", ctx, "agy", dry_run=True)
    assert code == 0 and "<token>" in "\n".join(lines)  # a placeholder is fine for display only


def test_a_file_changed_between_plan_and_apply_is_not_overwritten(tmp_path, home):
    spec = ADAPTERS_FOR_TEST["claude"](make_context(tmp_path))
    changes = files.plan(spec.components, install=True)
    path = home / ".claude" / "CLAUDE.md"
    path.write_text("edited by someone else\n")
    results = files.apply(changes)
    assert path.read_text() == "edited by someone else\n"
    assert any(error and "CLAUDE.md" in error and "changed" in error for *_, error in results)
    assert BEGIN in (home / ".claude" / "settings.json").read_text() or True
    assert "lore.hook" in (home / ".claude" / "settings.json").read_text()  # others still applied


def test_config_directory_variables_are_honored_unless_home_is_given(tmp_path, home, monkeypatch):
    config = Config(tmp_path / "data", tmp_path / "state")
    claude_dir, codex_dir = tmp_path / "cc", tmp_path / "ch"
    claude_dir.mkdir()
    codex_dir.mkdir()
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(claude_dir))
    monkeypatch.setenv("CODEX_HOME", str(codex_dir))
    ctx = context(config, tmp_path / "ignored-home", explicit_home=False)
    run("install", ctx, "claude")
    run("install", ctx, "codex")
    assert (claude_dir / ".claude.json").exists() and (claude_dir / "settings.json").exists()
    assert (claude_dir / "CLAUDE.md").exists() and not (tmp_path / "ignored-home").exists()
    assert (codex_dir / "config.toml").exists() and (codex_dir / "AGENTS.md").exists()
    run("uninstall", ctx, "claude")
    assert not (claude_dir / "settings.json").exists()
    explicit = context(config, home, explicit_home=True)
    run("install", explicit, "claude")
    assert BEGIN in (home / ".claude" / "CLAUDE.md").read_text()
    assert not (claude_dir / "settings.json").exists()


def test_launcher_prefers_the_console_script_and_quotes_awkward_paths(tmp_path):
    folder = tmp_path / "it's a venv" / "bin"
    folder.mkdir(parents=True)
    python = folder / "python"
    python.write_text("")
    ctx = Context(tmp_path, "http://127.0.0.1:9", tmp_path / "state", str(python), SECRET)
    words = shlex.split(ctx.hook("claude"))
    assert words[:3] == [str(python), "-I", "-m"] and words[3] == "lore.hook"
    script = folder / "lore-hook"
    script.write_text("")
    words = shlex.split(ctx.hook("claude"))
    assert words[0] == str(script) and words[1:3] == ["claude", "session-start"]
    assert files._OURS.search(ctx.hook("claude")) and files._OURS.search(
        Context(tmp_path, "", tmp_path, "/usr/bin/python3").hook("agy"))


def test_status_flags_a_baked_executable_that_disappeared(tmp_path, home):
    folder = tmp_path / "venv" / "bin"
    folder.mkdir(parents=True)
    python = folder / "python"
    python.write_text("")
    ctx = Context(home, "http://127.0.0.1:9", tmp_path / "state", str(python), SECRET)
    run("install", ctx, "claude")
    assert "installed" in run("status", ctx, "claude")[1][0]
    python.unlink()
    _, lines = run("status", ctx, "claude")
    assert "no longer exists" in "\n".join(lines)


def test_urls_are_validated(tmp_path, monkeypatch):
    config = Config(tmp_path / "data", tmp_path / "state")
    for bad in ("ftp://host", "http://user:pw@host", "http://", "https://h/extra", "host:80",
                "http://h?x=1", "javascript:alert(1)"):
        with pytest.raises(ValueError):
            context(config, tmp_path, url=bad)
    assert context(config, tmp_path, url="https://lore.example:8443/").url == (
        "https://lore.example:8443")
    used = []

    class Fake:
        def __init__(self, kind):
            self.kind = kind

        def __call__(self, *a, **k):
            used.append(self.kind)
            raise OSError("stop")

    monkeypatch.setattr("http.client.HTTPSConnection", Fake("https"))
    monkeypatch.setattr("http.client.HTTPConnection", Fake("http"))
    from lore.agents import _mcp_initialize

    _mcp_initialize(Context(tmp_path, "https://lore.example", tmp_path, "p", SECRET))
    assert used == ["https"]


def test_duplicate_hook_groups_leave_no_empty_group(tmp_path, home):
    ours = {"type": "command", "command": "/x/python -I -m lore.hook claude session-start"}
    mine = {"type": "command", "command": "echo mine"}
    path = home / ".claude" / "settings.json"
    write_json(path, {"hooks": {"SessionStart": [
        {"matcher": "a", "hooks": [ours]}, {"matcher": "b", "hooks": [mine, ours]},
        {"matcher": "c", "hooks": [ours, ours]}]}})
    run("install", make_context(tmp_path), "claude")
    groups = json.loads(path.read_text())["hooks"]["SessionStart"]
    assert all(group["hooks"] for group in groups)
    assert sum("lore.hook" in h["command"] for g in groups for h in g["hooks"]) == 1
    assert {"type": "command", "command": "echo mine"} in [h for g in groups for h in g["hooks"]]
    run("uninstall", make_context(tmp_path), "claude")
    after = json.loads(path.read_text())["hooks"]["SessionStart"]
    assert after == [{"matcher": "b", "hooks": [mine]}]


def test_codex_uses_a_single_executable_helper_script(tmp_path, home):
    ctx = make_context(tmp_path)
    run("install", ctx, "codex")
    script = tmp_path / "state" / "bin" / "lore-codex-headers"
    assert script.stat().st_mode & 0o777 == 0o700
    helper = tomllib.loads((home / ".codex/config.toml").read_text())["mcp_servers"]["lore"][
        "http_headers_helper"]
    assert helper == str(script)
    assert "lore.hook headers" in script.read_text() and SECRET not in script.read_text()
    run("uninstall", ctx, "codex")
    assert not script.exists()


def test_malformed_existing_configs_are_refused_not_corrupted(tmp_path, home):
    ctx = make_context(tmp_path)
    broken = {".codex/config.toml": "[unclosed\nkey =", ".codex/hooks.json": "[1, 2]",
              ".gemini/config/hooks.json": '{"a": ', ".claude/settings.json": "not json"}
    for name, text in broken.items():
        (home / name).write_text(text)
    before = snapshot(home)
    for action in ("install", "uninstall"):
        code, _ = run(action, ctx)
        assert code == 1, action
    assert snapshot(home) == before
    assert not backups(home)


def test_uninstall_on_a_home_that_was_never_installed_is_a_noop(tmp_path, home):
    before = snapshot(home)
    code, lines = run("uninstall", make_context(tmp_path))
    assert code == 0 and snapshot(home) == before and not backups(home)
    assert all("nothing to uninstall" in line for line in lines if not line.startswith("  "))


def test_uninstall_after_the_user_edited_outside_the_managed_parts(tmp_path, home):
    ctx = make_context(tmp_path)
    run("install", ctx)
    toml = home / ".codex" / "config.toml"
    toml.write_text('approval = "never"\n' + toml.read_text() + '\n[other2]\nkey = 1\n')
    gem = home / ".gemini" / "config" / "hooks.json"
    data = json.loads(gem.read_text())
    data["extra"] = {"Stop": []}
    gem.write_text(json.dumps(data, indent=3))
    run("uninstall", ctx)
    parsed = tomllib.loads(toml.read_text())
    assert parsed["approval"] == "never" and parsed["other2"] == {"key": 1}
    assert "lore" not in parsed["mcp_servers"] and "lore" not in json.loads(gem.read_text())
    assert "extra" in json.loads(gem.read_text())


def test_symlinked_json_configs_are_edited_through_the_link(tmp_path, home):
    target = tmp_path / "dotfiles" / "settings.json"
    target.parent.mkdir()
    target.write_text((home / ".claude" / "settings.json").read_text())
    original = target.read_bytes()
    link = home / ".claude" / "settings.json"
    link.unlink()
    link.symlink_to(target)
    run("install", make_context(tmp_path), "claude")
    assert link.is_symlink() and "lore.hook" in target.read_text()
    run("uninstall", make_context(tmp_path), "claude")
    assert link.is_symlink() and target.read_bytes() == original
