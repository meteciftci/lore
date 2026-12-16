# Claude Code (2.1.347)

Status labels: **verified** = run on the server against the real binary (no model call);
**docs** = read in the official documentation or the CLI's own files, not run.

## MCP server

- `claude mcp add -s user -t http lore http://127.0.0.1:8765/mcp -H "Authorization: Bearer ..."`
  writes the user-scope entry to the top-level `mcpServers` of `~/.claude.json`
  (verified, temp `HOME`). The file is created with mode 0600 by Claude Code.
- Lore writes `{"type": "http", "url": ".../mcp", "headersHelper": "<command>"}` instead of
  a static header. `headersHelper` runs a command that prints `{"Authorization": "Bearer ..."}`
  (docs). The command is `python -I -m lore.hook headers --state-dir <dir>`, so the token stays
  in the Lore state directory only and `lore token --rotate` needs no reinstall.
- Verified: with the installed entry, `claude mcp list` reports `lore ... - Connected`
  against a running `lore serve` (helper executed, bearer accepted).

## Hooks

- Location: `hooks` in `~/.claude/settings.json` (docs). Shape:
  `{"hooks": {"SessionStart": [{"matcher": "startup|resume|clear|compact|fork",
  "hooks": [{"type": "command", "command": "...", "timeout": 3}]}]}}`.
- Input: JSON on stdin with `session_id`, `cwd`, `transcript_path`, `hook_event_name`,
  `source` (docs).
- Output that injects context: JSON
  `{"hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": "..."}}` (docs;
  plain text on stdout is also added to the context). A timed-out or failing hook is ignored.
- Other events (docs, not installed): `UserPromptSubmit` (30 s default timeout, `prompt` in
  input), `Stop`, `PreCompact` (stdout becomes compaction instructions), `SessionEnd` (1.5 s
  budget). Lore's endpoint accepts them and returns nothing.
- Lore installs only `SessionStart`. It also fires after compaction (`compact`), so the rule
  and context come back after a summary.

## Global instructions

`~/.claude/CLAUDE.md` (docs). Lore appends one managed block between
`<!-- lore:begin ... -->` and `<!-- lore:end -->`.

## Notes

- `CLAUDE_CONFIG_DIR` relocates `~/.claude`. Lore follows it when `--home` is not given: it then
  uses `$CLAUDE_CONFIG_DIR/{.claude.json,settings.json,CLAUDE.md}` (Claude Code keeps
  `.claude.json` inside that directory when the variable is set; verified with `claude mcp add`
  on a temporary directory). `--home` always wins and ignores the variable.
- A running Claude Code rewrites `~/.claude.json` often. Install while no session is open.
- Sub-agents read `CLAUDE.md` too, so they see the "do not write memory" sentence.
