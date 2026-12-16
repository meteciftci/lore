# Antigravity CLI `agy` (1.5.31)

Status labels: **verified** = run on the server against the real binary (no model call);
**docs** = the customization guides that ship inside the CLI
(`~/.gemini/antigravity-cli/builtin/skills/agy-customizations/docs/`), not run.

## MCP server

- `agy mcp add -t http -H "Authorization: Bearer ..." lore http://127.0.0.1:8765/mcp` writes
  `~/.gemini/config/mcp_config.json` (mode 0600) (verified, temp `HOME`):

  ```json
  {"mcpServers": {"lore": {"disabled": false,
    "headers": {"Authorization": "Bearer ..."}, "serverUrl": "http://127.0.0.1:8765/mcp"}}}
  ```

  `agy mcp list` then shows `lore  http  enabled` (verified).
- No header helper is documented, so the token is stored in this file. Lore forces mode 0600 on
  it. After `lore token --rotate`, run `lore agents install` again (`status` shows drift).

## Hooks

- Location (docs): `hooks.json` in the customization root, globally `~/.gemini/config/`.
  Top level maps a hook name to events. Lore owns the name `lore`:

  ```json
  {"lore": {"SessionStart": [{"type": "command", "command": "...", "timeout": 3}]}}
  ```

  `SessionStart` is a flat list of handlers (no matcher). Verified: `agy plugin validate`
  reads this file as one valid hook (`hooks 1`). Not verified: runtime execution (needs a
  logged-in model session; headless `-p "/hooks"` asks for login).
- Input on stdin (docs, camelCase): `conversationId`, `workspacePaths`, `transcriptPath`,
  `lastUserInput`, `hookEventName`, `cwd`, `modelName`.
- Output that injects context (docs, strict protojson, unknown keys make the hook fail open):
  `{"injectSteps": [{"systemMessage": {"systemMessage": "..."}}]}`.
- Other events (docs): `PreToolUse`, `PostToolUse`, `PreInvocation` (before every model call),
  `PostInvocation`, `Stop` (can force continuation). There is no pre-compaction or session-end
  event, so Lore installs `SessionStart` only. User hooks fail open on error or timeout.

## Global instructions

Docs: `~/.gemini/GEMINI.md` (also `~/.gemini/AGENTS.md` and `~/.gemini/config/` counterparts).
Lore appends its managed block to `~/.gemini/GEMINI.md`.

## Notes

- Sub-agents and swarm workers started by sidekicks load the same global config.
- Auth: `agy` needs a login for any model use; none of the checks above call a model.
