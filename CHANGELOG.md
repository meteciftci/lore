# Changelog

Lore records notable changes here using the [Keep a Changelog](https://keepachangelog.com/en/1.1.0/) format.

## [0.2.1] - 2026-12-16

### Added

- Session-start hooks for Claude Code, Codex, and Antigravity populate a private, bounded session registry. **Oturumlar** shows these entries above session notes, and **Son oturumlar** on the home page includes unmapped sessions.

### Changed

- Managed agent instructions ask the lead agent to save one short session note before finishing meaningful work and update that note if work continues.

### Fixed

- The server limits graceful shutdown to five seconds so open MCP streams cannot stall a stop or restart.

## [0.2.0] - 2026-12-16

### Added

- `lore update` and `lore update --check` download verified releases from GitHub Releases over HTTPS, verify `SHA256SUMS`, cache verified wheels in `<state_dir>/wheels/` for offline rollback (requiring `--yes-without-rollback` if the current version cannot be cached), create a pre-update backup, reinstall with `uv tool install`, refresh systemd units and check `/health` (rolling back on failure), and report drifted agent integrations.
- `scripts/install.sh` installs verified Lore releases on Linux and macOS using `uv` and keeps the verified wheel under `<state_dir>/wheels/`.
- A GitHub Actions workflow for tagged `v*` releases with wheel, sdist, and `SHA256SUMS` assets.
- `scripts/screenshots.py` generates README screenshots from a self-contained temporary Lore instance.
- [Updating guide](docs/guide/updating.md) and expanded public installation documentation.

## [0.1.3] - 2026-12-16

### Added

- `lore tools` lists and updates external agent CLIs, records version changes and integration test results, and manages an optional nightly systemd user timer.

### Fixed

- **Ajanlar** shows the installed MCP, hook, and instruction components for each supported agent. It reads CLI versions and update results from the updater's snapshot. The sidebar and home counts reflect integrations found on disk.
- Removed placeholder panel actions and the stale agent setup message.

## [0.1.2] - 2026-12-16

### Changed

- **Ayarlar → Proje eşleştirmeleri** now uses editable rows and a server folder picker with breadcrumbs, Git markers, and Lore project name suggestions. Existing mappings to unavailable folders or folders outside the service user's home stay visible and can be kept or removed.
- Project name suggestions use a keyboard-accessible combobox with a plain text fallback. Mapping rows show the folder name and parent path, and destructive panel actions share a filled red button style.

### Fixed

- Notes with missing, null, or blank `project` frontmatter inherit the folder's project across the panel, counts, search, and agent context. Existing indexes refresh on restart, and panel moves update inherited membership immediately.
- Project detail pages display facts, preferences, and other record kinds without a dedicated section under **Notlar**.

## [0.1.1] - 2026-12-16

### Added

- Panel settings now offer an IANA time zone for timestamps and calendar filters, with an optional browser suggestion.
- **Tüm dosyalar** can move and rename folders and delete empty folders after confirmation.

### Changed

- `lore init` repairs permissions on existing state, configuration, and MCP token paths and reports each change.
- The editor aligns metadata labels and fields with the ledger layout. A save conflict keeps the draft available for comparison or saving as a separate note.
- The panel distinguishes MCP note updates from new notes in its notifications.
- Home shows status badges on recent notes without a separate legend.
- `lore doctor` reports UFW's root requirement as informational and shows the manual check command.

## [0.1.0] - 2026-12-16

### Added

- Markdown vault with YAML frontmatter, SQLite FTS5 indexing, and a watcher for external edits.
- Streamable HTTP MCP server with bearer authentication, eight memory tools, project context with budget presets, and pinned notes.
- Local multilingual FastEmbed search with sqlite-vec and reciprocal rank fusion alongside keyword search.
- Turkish web panel with TOTP login, recovery codes, Markdown editing and preview, search, project browsing, review, archive, trash, settings, and token rotation.
- Claude Code, Codex, and Antigravity integration with an installer, managed instructions, and SessionStart context hooks.
- Installation diagnostics, verified backup and restore, and a systemd user service with an optional daily backup timer.
- Usage guides, contribution and security policies, a docs checker, and a package release that includes the panel's templates and static assets.
