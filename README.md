# Lore

Lore is a personal, local-first memory server for AI agents. It exposes memory over the Model Context Protocol (MCP) and keeps the source of truth in Markdown files you can edit directly. A rebuildable SQLite index combines FTS5 keyword search with local vector search through sqlite-vec.

## Features

- Search notes, read their full Markdown, and update them with revision checks.
- Give agents project context at session start through hooks for Claude Code, Codex, and Antigravity (`agy`).
- Browse, edit, and organize notes in a web panel with TOTP login, Markdown preview, an inbox, archive, and trash.
- Keep private notes out of the agent interface and back up the vault to a portable ZIP.
- Use keyword search while the embedding model loads, or choose keyword-only search in configuration.

## Requirements

- [uv](https://docs.astral.sh/uv/) and Python 3.13 or later.
- A Python SQLite build with FTS5 and extension loading. The package installs sqlite-vec as a dependency.
- Linux with a systemd user manager for the service quickstart. You can also run Lore in the foreground.
- A TOTP authenticator for panel login, and initial model download access for the default local semantic search.

## Five-minute quickstart

From a local checkout, install Lore as a uv tool and initialize it.

```sh
uv tool install --python 3.13 .
lore init
lore totp setup
lore service install
lore agents install
```

Add the printed setup secret to your authenticator and store the recovery codes somewhere safe. Open `http://127.0.0.1:8765/` and sign in. In Codex, open `/hooks` and trust Lore's SessionStart hook. To run in the foreground, use `lore serve` in place of the service install step and install agents from another terminal.

## Documentation

- [Installation](docs/guide/install.md) and [configuration](docs/guide/configuration.md)
- [Web panel](docs/guide/panel.md) and [note format](docs/guide/notes-format.md)
- [Agent setup](docs/guide/agents.md), [CLI updates](docs/guide/tool-updates.md), and [MCP tools](docs/guide/mcp-tools.md)
- [Backup and restore](docs/guide/backup-restore.md), [security](docs/guide/security.md), and [troubleshooting](docs/guide/troubleshooting.md)
- [Changelog](CHANGELOG.md), [contributing](CONTRIBUTING.md), and [vulnerability reporting](SECURITY.md)

## License

[MIT](LICENSE)
