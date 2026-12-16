# Lore

Lore is a personal, local-first memory server for AI agents. It exposes memory over the Model Context Protocol (MCP) and keeps the source of truth in plain Markdown files you can read and edit directly. A rebuildable SQLite index combines FTS5 keyword search with local vector search through `sqlite-vec` and FastEmbed.

## Screenshots

| Home | Project detail |
| --- | --- |
| ![Lore home page](docs/images/home.png) | ![Lore project detail page](docs/images/project-detail.png) |

| Search | Note view |
| --- | --- |
| ![Lore search page](docs/images/search.png) | ![Lore note view](docs/images/note-view.png) |

| Agents |
| --- |
| ![Lore agents page](docs/images/agents.png) |

## Features

- **Markdown vault as source of truth**: store notes, decisions, tasks, sessions, profiles, and daily records with YAML frontmatter.
- **Hybrid local search**: SQLite FTS5 keyword search combined with local multilingual FastEmbed vectors via `sqlite-vec`, with an optional keyword-only mode.
- **MCP server and session hooks**: eight memory tools (`search`, `read`, `create_note`, `update_note`, `forget`, `list_recent`, `list_projects`, `get_context`) and SessionStart context hooks for Claude Code, Codex, and Antigravity (`agy`).
- **Web panel**: TOTP-authenticated browser UI with live Markdown preview, faceted search, project views, inbox/archive/trash workflows, folder management, and agent status. The web panel UI is currently Turkish only, while the documentation and agent tools are English.
- **Privacy and verified backups**: private notes stay out of the agent interface, and `lore backup` creates SHA-256-verified ZIP archives.

## Supported platforms

- **Linux with systemd**: supported and used. Includes `lore service install` for the server and daily backup timer, plus `lore tools timer install` for optional nightly agent CLI updates.
- **macOS**: runs with `lore serve` in the foreground. There is no background service installer yet, and macOS is covered only by CI.
- **Windows**: not supported natively. Use WSL2.

## Requirements

- [uv](https://docs.astral.sh/uv/getting-started/installation/) and Python 3.13 or newer (uv can install Python 3.13 automatically).
- A Python SQLite build with FTS5 and extension loading.
- A TOTP authenticator app for panel login.

## Install from a release

Download `scripts/install.sh` from this repository, review it, and run it. It requires `uv`, downloads the release wheel and `SHA256SUMS` over HTTPS, verifies the checksum, and installs Lore as a `uv tool`:

```sh
sh scripts/install.sh
```

Or install a specific release wheel directly from [GitHub Releases](https://github.com/meteciftci/lore/releases):

```sh
uv tool install --force --python-preference only-managed --python 3.13 \
  https://github.com/meteciftci/lore/releases/download/v0.2.0/lore_memory-0.2.0-py3-none-any.whl
```

If `lore` is not on your PATH yet, run `uv tool update-shell` and reopen your shell.

## Install from source

```sh
git clone https://github.com/meteciftci/lore.git
cd lore
uv tool install --python-preference only-managed --python 3.13 .
```

## First run

Initialize the vault, enroll TOTP, and start the server:

```sh
lore init
lore totp setup
lore doctor
```

On Linux with systemd:

```sh
lore service install
lore service status
```

On macOS (or to run in the foreground on Linux):

```sh
lore serve
```

Add the printed TOTP secret to your authenticator app and save the recovery codes offline. Open `http://127.0.0.1:8765/` and sign in.

## Connecting agents

With Lore running, detect and configure supported coding agents:

```sh
lore agents detect
lore agents install --dry-run
lore agents install
lore agents test
```

In Codex, open `/hooks` and trust Lore's SessionStart hook. See the [agent setup guide](docs/guide/agents.md) for details.

## Updating

Lore only checks GitHub Releases when you run `lore update`:

```sh
lore update --check
lore update
```

`lore update` verifies `SHA256SUMS` over HTTPS, caches verified wheels under `<state_dir>/wheels/` for offline rollback, creates a pre-update backup, installs the new wheel with `uv tool install`, restarts and verifies `/health` if the systemd service is installed (rolling back from the cached wheel on failure), and reports any drifted agent integrations so you can review and run `lore agents install` manually. See the [updating guide](docs/guide/updating.md).

## Backup

Create a verified ZIP snapshot of your Markdown vault and configuration at any time:

```sh
lore backup
lore backup --prune
```

On Linux with systemd, run `lore service install --with-backup` to enable the daily backup timer. See [backup and restore](docs/guide/backup-restore.md).

## Documentation

- [Installation](docs/guide/install.md) and [updating](docs/guide/updating.md)
- [Configuration](docs/guide/configuration.md) and [note format](docs/guide/notes-format.md)
- [Web panel](docs/guide/panel.md) and [MCP tools](docs/guide/mcp-tools.md)
- [Agent setup](docs/guide/agents.md) and [external CLI updates](docs/guide/tool-updates.md)
- [Backup and restore](docs/guide/backup-restore.md), [security](docs/guide/security.md), and [troubleshooting](docs/guide/troubleshooting.md)
- [Changelog](CHANGELOG.md), [contributing](CONTRIBUTING.md), and [vulnerability reporting](SECURITY.md)

## License

[MIT](LICENSE)
