# Connect agents

Run the installer from the account whose agents will use Lore. Start Lore first, then detect clients and preview the edits.

```sh
lore agents detect
lore agents install --dry-run
lore agents install
lore agents status
lore agents test
```

The default selection is `all`, which selects adapters with a detected binary or an existing config directory. To target one explicitly, use `lore agents install --agent claude`, `lore agents install --agent codex`, or `lore agents install --agent agy`. `--home PATH` selects an alternate home and overrides `CLAUDE_CONFIG_DIR` and `CODEX_HOME`. `--url` takes the origin clients will use, such as `http://127.0.0.1:8765`, without the `/mcp` path. The default origin comes from Lore's configured bind and port.

## Files changed

| Client | MCP configuration | SessionStart hook | Instructions |
| --- | --- | --- | --- |
| Claude Code (`claude`) | `~/.claude.json`, using a header helper | `~/.claude/settings.json` | `~/.claude/CLAUDE.md` |
| Codex (`codex`) | `~/.codex/config.toml`, using a helper at `<state_dir>/bin/lore-codex-headers` | `~/.codex/hooks.json` | `~/.codex/AGENTS.md` |
| Antigravity (`agy`) | `~/.gemini/config/mcp_config.json`, with a static bearer header in a mode-0600 file | `~/.gemini/config/hooks.json` | `~/.gemini/GEMINI.md` |

When `CLAUDE_CONFIG_DIR` is set, all three Claude files live there. `CODEX_HOME` relocates all three Codex files. A nonempty `AGENTS.override.md` in the Codex config directory can take precedence over the installed instructions.

Lore manages a named MCP entry, a hook handler, and a marked instructions block. Repeat installs are safe when the files are already current. Lore backs up each existing file it edits and keeps the newest five backups per file. Backups can contain older credentials. Close running agent sessions while editing client configuration.

## Trust and verify

In Codex, open `/hooks`, review Lore's SessionStart hook, and trust it. Repeat the review when Codex sees a changed hook. The installer leaves the trust decision to Codex. Claude Code and Codex configure SessionStart for startup, resume, clear, compaction, and fork. The agy adapter uses its SessionStart event.

The hook injects context and memory instructions. On failure it exits without blocking the client and logs a content-free error to `<state_dir>/hook.log`. The installed instructions also ask the agent to call `get_context` when needed. Before finishing meaningful work, the lead agent saves one short note of type `session` for the project, with what was done and what remains. If work continues, the lead updates the same note. Sub-agents report their findings to the lead.

The server also records session-start metadata for the [panel](panel.md#agent-sessions). A resume or compaction updates the same entry when the client sends the same session ID. Lore trims surrounding whitespace from session IDs and treats blank IDs or IDs over 256 UTF-8 bytes as missing. Starts without an ID share an entry when they come from the same agent and folder within five minutes. `lore agents test` checks the installed components, MCP handshake, and sample hook response without a model call or a registry entry.

## Rotation and uninstall

After rotating the token with `lore token --rotate` or from the panel, run `lore agents install --agent agy` to replace agy's static header. Claude Code and Codex use helpers that read the current token file. Reconnect any client using an old header and update any manually configured static tokens. Rerun installation if an upgrade changes the executable path baked into the client files.

Preview removal with `lore agents uninstall --dry-run`. Run `lore agents uninstall` for all detected adapters or `lore agents uninstall --agent codex` for one. Lore removes its managed entries and blocks. It removes an entire file only if its manifest records that Lore created it, the file is eligible for removal, and no user configuration remains.

See [external CLI updates](tool-updates.md) for version checks and nightly maintenance.
