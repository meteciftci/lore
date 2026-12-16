# Note format and vault layout

A note is a UTF-8 Markdown file with optional YAML frontmatter. Lore preserves custom metadata when it rewrites a note. For a plain Markdown file, the filename stem supplies the title and Lore derives an ID from the vault-relative path. Lore-created notes have a stored UUID, which keeps their identity when they move.

```markdown
---
id: "00000000-0000-4000-8000-000000000001"
title: "Calibration decision"
type: decision
project: observatory
status: verified
source: user
created: "2030-06-01T09:00:00Z"
updated: "2030-06-01T09:00:00Z"
tags: [calibration]
visibility: normal
pinned: true
---
Use the reference plate from [[Sensor alignment|the alignment notes]].
```

Lore writes `created` and `updated` timestamps in UTC. New notes default to `status: unverified`, `source: user`, `tags: []`, `visibility: normal`, and `pinned: false`. The supported statuses are `verified`, `unverified`, and `superseded`. Use `visibility: private` to exclude a note from the agent interface. A `session_id` can correlate a session note across repeated MCP calls.

## Links and projects

Use `[[Title]]` or `[[Title|Label]]` for a wikilink. The panel resolves local targets and displays unresolved links as plain labels. A `#heading` suffix is stripped when looking up the note. The file browser can show incoming wikilinks.

Project notes created through MCP are placed under `projects/<project>/`, in `decisions/` for decisions, `sessions/` for session notes, and `notes/` for other types. Map working paths in [configuration](configuration.md) so the startup hook can infer the project. Outside projects, profile and preference records default to `personal/`, person records to `people/`, knowledge and solution records to `knowledge/`, and other types to `inbox/`.

An explicit nonblank frontmatter `project` takes precedence. When the field is missing, null, empty, or whitespace-only, a file under `projects/<project>/` inherits the project from its folder. This applies to project pages and counts, search filters, and context. Moving a file or folder can change an inherited project. `overview.md` and `tasks.md` directly in a project folder map to the summary and task sections. Task records with `task_status` set to `done`, `completed`, or `closed` leave the open-task section.

Pinned records require frontmatter to appear at the start of [agent context](mcp-tools.md#project-and-budget-selection). Project context can include eligible pins from that project and general memory, subject to the pinned budget. The panel's Personal Memory page shows how many pinned records would be omitted.

## Inbox, archive, and trash

- `inbox/` is a default note location. `inbox/review/` is the panel's review queue. Putting a note in that subfolder hides it from agent reads and search. Approving it moves it to a chosen active folder and marks it verified.
- Archiving moves a note under `archive/` and preserves its previous relative path below that directory. Archived records leave the active index.
- Trashing moves a note to `.trash/<generated-id>/<previous-path>` with a timestamp and reason. Restoring from trash or archive recovers the previous path, adding a numeric suffix on a filename collision. The panel can permanently delete selected trash entries or empty the trash after confirmation.

Lore watches the vault for external Markdown edits and updates its indexes. `lore reindex` rebuilds the search index from disk.
