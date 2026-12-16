"""What Lore manages for each supported agent, derived from the real CLIs' formats."""

import json
import shlex
from dataclasses import dataclass, field
from pathlib import Path

from .files import Component, json_entry, json_hook, markdown, redact, script, toml_block

SESSION_MATCHER = "startup|resume|clear|compact|fork"
HOOK_TIMEOUT = 3
NAME = "lore"


@dataclass(frozen=True)
class Context:
    home: Path
    url: str  # server origin without a path, for example http://127.0.0.1:8765
    state_dir: Path
    python: str
    token: str | None = None
    token_error: str | None = None
    # Set only when no explicit home was given and the agent's own variable names a directory.
    claude_dir: Path | None = None
    codex_dir: Path | None = None

    @property
    def mcp_url(self) -> str:
        return self.url.rstrip("/") + "/mcp"

    @property
    def launcher(self) -> list[str]:
        """The `lore-hook` console script next to the interpreter, else `python -I -m`."""
        script_path = Path(self.python).with_name("lore-hook") if self.python else None
        if script_path and script_path.is_file():
            return [str(script_path)]
        return [self.python, "-I", "-m", "lore.hook"]

    def command(self, *words: str) -> str:
        return shlex.join([*self.launcher, *words])

    def hook(self, agent: str, event: str = "session-start") -> str:
        return self.command(agent, event, "--url", self.url, "--state-dir", str(self.state_dir))

    def headers(self) -> str:
        return self.command("headers", "--state-dir", str(self.state_dir))

    def redact(self, text: str) -> str:
        return redact(text, self.token)


@dataclass(frozen=True)
class Spec:
    binary: str
    config_dir: Path
    components: list[Component]
    notes: list[str]  # shown after install
    warnings: list[str] = field(default_factory=list)  # shown with install and status
    needs_token: bool = False  # the token is written into an agent file


def claude(ctx: Context) -> Spec:
    root = ctx.claude_dir or ctx.home / ".claude"
    config = (ctx.claude_dir / ".claude.json") if ctx.claude_dir else ctx.home / ".claude.json"
    handler = {"type": "command", "command": ctx.hook("claude"), "timeout": HOOK_TIMEOUT}
    server = {"type": "http", "url": ctx.mcp_url, "headersHelper": ctx.headers()}
    return Spec(
        "claude",
        root,
        [
            json_entry(config, "mcp", ["mcpServers", NAME], server),
            json_hook(root / "settings.json", "SessionStart", SESSION_MATCHER, handler),
            markdown(root / "CLAUDE.md"),
        ],
        [],
    )


def codex(ctx: Context) -> Spec:
    root = ctx.codex_dir or ctx.home / ".codex"
    handler = {
        "type": "command",
        "command": ctx.hook("codex"),
        "timeout": HOOK_TIMEOUT,
        "additionalContextLimit": 6000,
    }
    # The Codex docs only say "local command", so use one executable path with no arguments.
    helper = ctx.state_dir / "bin" / "lore-codex-headers"
    wrapper = f"#!/bin/sh\nexec {ctx.headers()}\n"
    body = f"url = {json.dumps(ctx.mcp_url)}\nhttp_headers_helper = {json.dumps(str(helper))}"
    warnings = []
    override = root / "AGENTS.override.md"
    if override.is_file() and override.read_text(errors="replace").strip():
        warnings.append(
            "AGENTS.override.md exists, so Codex ignores the global AGENTS.md "
            "(the Lore instructions and the hook rule come from the session-start hook only)."
        )
    return Spec(
        "codex",
        root,
        [
            script(helper, wrapper),
            toml_block(root / "config.toml", "mcp", f"mcp_servers.{NAME}", body),
            json_hook(root / "hooks.json", "SessionStart", SESSION_MATCHER, handler),
            markdown(root / "AGENTS.md"),
        ],
        ["Codex runs a new hook only after you trust it once in /hooks."],
        warnings,
    )


def agy(ctx: Context) -> Spec:
    root = ctx.home / ".gemini"
    server = {
        "disabled": False,
        "headers": {"Authorization": f"Bearer {ctx.token or '<token>'}"},
        "serverUrl": ctx.mcp_url,
    }
    handler = {"type": "command", "command": ctx.hook("agy"), "timeout": HOOK_TIMEOUT}
    return Spec(
        "agy",
        root,
        [
            json_entry(
                root / "config" / "mcp_config.json", "mcp", ["mcpServers", NAME], server,
                secret=True,
            ),
            json_entry(root / "config" / "hooks.json", "hook", [NAME], {"SessionStart": [handler]}),
            markdown(root / "GEMINI.md"),
        ],
        [],
        needs_token=True,
    )


ADAPTERS = {"claude": claude, "codex": codex, "agy": agy}
