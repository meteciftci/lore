# MCP tools

Connect to the Streamable HTTP endpoint at `/mcp` using the shared bearer token. Use the [agent installer](agents.md) or retrieve the token locally with `lore token` for a manual client. Treat the command output as a credential.

The table lists required inputs first. Optional fields default to null unless another default is shown. An integer limit or budget must be an actual integer, and `pinned` must be a boolean.

| Tool | Required | Optional | Result |
| --- | --- | --- | --- |
| `search` | `query` (string) | `project`, `type`, `status`, `date_from`, `date_to` (strings), `tags` (string list), `pinned` (boolean), `limit` (integer, 20) | Snippets and metadata in `hits`, plus `mode` (`basic` or `local`). |
| `read` | `ids` (one string or a list of strings) | — | Full Markdown body, metadata, vault-relative path, and revision for each note. |
| `create_note` | `title`, `type`, `content` (strings) | `project`, `status`, `source`, `session_id` (strings), `tags` (string list), `pinned` (boolean) | Note ID and revision. For type `session`, a matching eligible `session_id` updates the existing note. |
| `update_note` | `id`, `expected_revision` (strings) | `title`, `type`, `content`, `project`, `status`, `source`, `session_id` (strings), `tags` (string list), `pinned` (boolean) | Note ID and new revision. Omitted or null fields retain their values. |
| `forget` | `id`, `reason` (strings, with a nonblank reason) | — | Note ID and `status: trashed`. |
| `list_recent` | — | `project`, `status` (strings), `days` (nonnegative integer), `limit` (integer, 20) | Recently updated note summaries with snippets. |
| `list_projects` | — | — | Project IDs and names with active note counts. |
| `get_context` | — | `project`, `cwd` (strings), `token_budget` (integer, the configured `context_budget` when omitted) | Plain-text context with structured `estimated_tokens`, `estimate`, and `pinned_omitted` fields. |

Search date bounds are inclusive and compare the note's update time. Use an ISO date such as `2030-06-01` or a timestamp with a time zone. The tag filter requires every requested tag. An empty query lists matching notes by recency. For an update, read the note first and pass its revision. On a conflict, reread and reconcile your edit before retrying.

Agents can access eligible normal records. Private notes, superseded records, records in `inbox/review`, and notes in archive or trash are excluded from agent reads and search.

## Project and budget selection

An explicit `project` takes precedence. Otherwise Lore resolves an absolute `cwd` against the longest configured prefix, considering both the directory and its Git root. If there is no mapping, it can use a Git root whose name matches a folder in `projects/`. Ambiguous or unresolved mappings return general memory.

The budget presets are **2,000**, **4,000**, and **8,000** estimated tokens. The default configuration uses **4,000**, and callers can request any integer from **500** through **32,000**. Lore estimates with three characters per token. Eligible pinned notes go first within the smaller of 40% of the budget and 1,500 estimated tokens. Oversized pinned records are skipped and counted. The remaining budget is shared across summary, decisions, open tasks, the last session, and preferences. Note text is fenced as data.
