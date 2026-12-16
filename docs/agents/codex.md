# Codex CLI (0.177.4)

Status labels: **verified** = run on the server against the real binary (no model call);
**docs** = read in the official documentation, not run.

## MCP server

- `codex mcp add lore --url http://127.0.0.1:8765/mcp --bearer-token-env-var LORE_TOKEN`
  writes `[mcp_servers.lore]` to `~/.codex/config.toml` (verified, temp `HOME`).
- Streamable HTTP keys (docs): `url`, `bearer_token_env_var`, `http_headers`,
  `env_http_headers`, `http_headers_helper` (a local command that prints a JSON object of
  headers).
- Lore writes a marked block:

  ```toml
  # lore:begin (managed by `lore agents`; edits here are overwritten)
  [mcp_servers.lore]
  url = "http://127.0.0.1:8765/mcp"
  http_headers_helper = "<state-dir>/bin/lore-codex-headers"
  # lore:end
  ```

  Verified: `codex mcp get lore` parses it (`transport: streamable_http`,
  `http_headers_helper: <redacted>`). Not verified: a live connection (needs a model session).
  If `codex` ever refuses a helper with arguments, use a wrapper script.

## Hooks

- Locations (docs): `~/.codex/hooks.json` (`$CODEX_HOME/hooks.json`) or inline `[hooks]` in
  `config.toml`. Lore uses `hooks.json` only (Codex warns when a layer uses both).
- Shape (docs): same as Claude Code: `{"hooks": {"SessionStart": [{"matcher": "...",
  "hooks": [{"type": "command", "command": "...", "timeout": 3,
  "additionalContextLimit": 6000}]}]}}`. `matcher` for SessionStart filters `source`:
  `startup|resume|clear|compact|fork`.
- Input on stdin (docs): `session_id`, `transcript_path`, `cwd`, `hook_event_name`, `model`,
  `source`. Output (docs): JSON `{"hookSpecificOutput": {"hookEventName": "SessionStart",
  "additionalContext": "..."}}` or plain text on stdout, added as developer context. The
  default limit for hook context is about 2,500 tokens; Lore raises it to 6,000 on its handler.
- **Trust review (docs, and the binary contains the prompt text):** a new or changed
  non-managed hook does not run until the user trusts it in `/hooks` ("Trust all and
  continue"). Trust is stored per hook hash in `config.toml`; Lore cannot and does not write
  it. After `lore agents install`, open Codex once and trust the hook.
- Other events (docs, not installed): `UserPromptSubmit`, `Stop`, `PreCompact`,
  `PostCompact`, `SessionEnd` (1 s default), `SubagentStart`, `SubagentStop`.

## Global instructions

`~/.codex/AGENTS.md` (docs). If `~/.codex/AGENTS.override.md` exists and is not empty, Codex
reads only that file at the global level, so Lore's block would not load; `lore agents status`
and `install` warn about it (the session-start hook still carries the rule).

## Notes

- `CODEX_HOME` relocates the directory. Lore follows it when `--home` is not given (`--home` wins).
  Verified: with `CODEX_HOME` set, `codex mcp list` reads `$CODEX_HOME/config.toml`.
- `http_headers_helper` is installed as one executable path with no arguments:
  `<state-dir>/bin/lore-codex-headers` (mode 0700, a two-line `sh` wrapper that runs
  `lore-hook headers`). The docs do not say whether arguments are split, so a single path is the
  safe form. Not verified: that Codex executes the helper (`codex mcp list/get` does not, and a
  live connection needs a model session). `additionalContextLimit` is kept at 6000.
- Codex sub-agents started through sidekicks load the same config and AGENTS.md.
