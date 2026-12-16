# Configuration

On Linux, Lore reads `${XDG_CONFIG_HOME:-$HOME/.config}/lore/config.toml`. `LORE_CONFIG_PATH` selects a different file. If the default or environment-selected file is missing, Lore uses defaults. `lore init` writes a starter file when needed.

## All TOML keys

| Key | Default | Behavior |
| --- | --- | --- |
| `data_root` | `~/lore-data` when unset | Markdown vault. A fresh `lore init` writes `~/lore` if there is no config, legacy vault, or data-root override. The vault must be separate from the Lore source. |
| `state_dir` | `${XDG_DATA_HOME:-$HOME/.local/share}/lore` on Linux | Holds indexes, credentials, and operational state. It must be outside the vault. |
| `host`, `server.host` | `127.0.0.1` | Bind hostname or IP address. |
| `port`, `server.port` | `8765` | Bind port, from 1 to 65535. |
| `allowed_hosts`, `server.allowed_hosts` | `[]` | Additional exact hostnames or IP addresses. IP entries can include a port. The server also derives accepted values from the bind address and port, and adds the usual loopback names for a loopback bind. |
| `agents` | `[]` | A list of nonempty names, deduplicated on load. The panel uses these as display names. CLI adapter selection uses `--agent`. |
| `context_budget` | `4000` | Default estimated token budget for project context. Accepts integers from 500 through 32000. |
| `time_zone` | Server time zone | IANA name for panel clocks and calendar dates, such as `"Europe/Istanbul"`. Can be set in **Ayarlar → Genel**. Omit the key to follow the server. |
| `search.mode` | `"local"` | `local` uses FTS5 and local FastEmbed vectors when available. `basic` uses FTS5 only. |
| `search.cache_dir` | `<state_dir>/models` | Model cache. It must be outside the vault and cannot contain the vault. |
| `backup.dir` | `~/lore-backups` | Default ZIP destination. Backup operations require this directory to be outside the vault and state directory. |
| `backup.keep` | `14` | Positive integer. Pruning keeps this many recognized default backups. |
| `projects` | `[]` | Working-directory mappings declared with `[[projects]]`. |
| `projects[].name` | Required per entry | Nonblank project name. |
| `projects[].paths` | Required per entry | List of directory prefixes. The list can be empty. |

Values under `[server]` take precedence over their top-level equivalents. The `--host` and `--port` flags on `lore serve` override the bind for that process only.

`LORE_DATA_ROOT`, `LORE_STATE_DIR`, and `LORE_MODEL_CACHE_DIR` override their TOML paths. Relative paths in TOML are relative to the config file's directory. Relative environment path overrides are relative to the process's working directory, including a relative `LORE_CONFIG_PATH`. TOML paths accept a leading `~`. `LORE_JOURNAL_SAFE=1` is an operational environment setting generated for the systemd units. It reduces server and command logging detail.

## Example

```toml
data_root = "~/lore"
context_budget = 4000

[server]
host = "127.0.0.1"
port = 8765

[search]
mode = "local"

[backup]
keep = 14

[[projects]]
name = "observatory"
paths = ["~/projects/observatory"]
```

Lore uses multilingual MiniLM embeddings locally after downloading the model. See [MCP tools](mcp-tools.md) for working-directory resolution and budget presets. Run `lore doctor` to validate settings and storage. After changing bind or storage settings for the generated service, rerun `lore service install` with the desired options and update the clients if their endpoint changed.
