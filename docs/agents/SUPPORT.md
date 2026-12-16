# Agent support matrix

Tested on Ubuntu 26.04 (server), Claude Code 2.1.347, Codex CLI 0.177.4, agy 1.5.31.
"Verified" means a real binary accepted the exact files Lore writes, with no model call.
"Live" (a model session using the hook and tools) was **not** run for any agent.

| | Claude Code | Codex | agy |
| --- | --- | --- | --- |
| MCP (Streamable HTTP, bearer) | yes, `~/.claude.json`, token via `headersHelper`; verified Connected | yes, `~/.codex/config.toml`, token via `http_headers_helper`; config parse verified | yes, `~/.gemini/config/mcp_config.json`, static header (0600); `agy mcp list` verified |
| Start context (SessionStart) | yes, `settings.json`; format from docs | yes, `hooks.json`; needs one-time trust in `/hooks`; format from docs | yes, `hooks.json` (name `lore`); loader accepts file, format from docs |
| Fires again after compaction | yes (`compact` source) | yes (`compact` source) | no equivalent |
| Auto write | by instructions only (model decides) | same | same |
| Close / pre-compaction hook | available (`SessionEnd`, `PreCompact`), not installed | available (`SessionEnd`, `PreCompact`), not installed | none; `Stop` exists, not installed |
| Instructions file | `~/.claude/CLAUDE.md` block | `~/.codex/AGENTS.md` block (ignored if `AGENTS.override.md` is non-empty) | `~/.gemini/GEMINI.md` block |
| install / uninstall / status | yes | yes | yes |
| Unit and file tests (fake home) | yes | yes | yes |
| Real-binary checks (marked `real_agents`) | `mcp get`, `mcp list` Connected (manual) | `mcp get` | `mcp list`, `plugin validate` |
| Live model session | no | no | no |

## Fallbacks

- Hook missing or untrusted (Codex before `/hooks` trust, or `[features] hooks = false`):
  the instruction block and the MCP server still work; the agent calls `get_context` itself, as
  the rule says.
- Hook failing (server down, bad token, timeout): the client prints nothing and exits 0, the
  agent starts without Lore context. Failures are logged without content to
  `<state_dir>/hook.log` (size limited).
- No pre-compaction or session-end hook (agy): important decisions are saved as they happen;
  nothing is saved "at the end".

## Sub-agents and sidekicks

Codex and agy sub-agents started through the sidekicks plugin load the same MCP config,
hooks, and instruction files, and so can read memory. The shared instruction block tells
sub-agents and helpers not to write memory unless the lead agent asked, and to return findings
to the lead, which saves them. This is guidance, not enforcement: there is no separate token or
role. Claude Code sub-agents read `CLAUDE.md` and follow the same sentence. Duplicate notes
from helpers have not been tested live.

## Safety behavior of `lore agents`

- Hook command: the `lore-hook` console script next to the Python interpreter when it exists,
  else `python -I -m lore.hook`. `status` reports when the baked executable no longer exists.
- Files are edited through symlinks, atomically, with the original mode kept. A file changed
  between planning and writing is skipped and reported. Writes are serialized with a lock.
- Backups (`<file>.lore-bak-<time>`) are created mode 0600; the newest 5 per file are kept.
- Uninstall deletes a file only when Lore created it (recorded in `agents-manifest.json` in the
  state directory), it is not a symlink, and nothing of yours is left in it.
- Managed-block markers count only as whole lines outside code fences, as a single ordered pair.
  Otherwise Lore refuses to edit that file and says so.
- The agy config needs the real token. If it cannot be read, `install` fails for agy; the
  `<token>` placeholder appears only in `--dry-run` output, which redacts every credential-looking
  value, not only the current token.
- `--url` must be `http(s)://host[:port]` without credentials, path or query. `agents test` uses
  TLS for `https://`.
