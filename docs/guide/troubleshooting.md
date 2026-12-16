# Troubleshooting

```sh
lore doctor
lore doctor --json
```

The JSON report contains an `ok` boolean and a `checks` array with `name`, `status`, `message`, and `hint` fields. A `FAIL` produces exit status 1. Warnings alone produce exit status 0.

| Doctor message | What to check |
| --- | --- |
| `Using defaults without a configuration file.` | Run `lore init` to initialize storage and write the starter config. |
| `Unknown configuration keys.` | Compare the file with [configuration](configuration.md). |
| `Configuration could not be parsed or validated.` | Check TOML syntax, types, and path constraints. |
| `Data root is missing or unsafe.` | Initialize a missing root or remove world-write access from the existing vault. |
| `State directory is missing, inaccessible or has permissions other than 0700.` | Run `lore init` to create the state directory or repair its mode. |
| `MCP token is missing, unreadable or unsafe.` | Run `lore init` to create the token or repair the permissions of an existing regular token file. |
| `TOTP is unconfigured.` | Run `lore totp setup`. |
| `The TOTP database is unreadable or unsafe.` | Check that `panel-auth.sqlite3` is accessible and has mode 0600. |
| `The cached FastEmbed model is missing or could not load.` | Start with model download access, or set `search.mode = "basic"`. |
| `sqlite-vec failed to load.` | Reinstall Lore in the tool environment. For a SQLite warning about FTS5 or extension loading, use a Python build with both. |
| `The index has not been built.` or `The index differs from disk.` | Run `lore reindex` to rebuild the local search projection. |
| `Lore is not listening.` | Check bind and port. Start with `lore serve` or `lore service install`. |
| `The non-loopback bind address is missing from allowed_hosts.` | Add the bind IP and its port authority to `allowed_hosts`. |
| `The configured panel URL does not pass Host/Origin validation.` | Use a concrete bind IP and matching allowed hosts, or use the default loopback address with an SSH tunnel. |
| `Reading UFW status requires root.` | This informational check means you can run `sudo ufw status` manually. |
| `Watcher or reconciliation failed.` | Read `lore service logs`, check vault access, and run `lore reindex`. |
| `User service is inactive or failed.` | Run `lore service status` and inspect the journal output. |
| `No backup recorded.` | Run `lore backup`. |
| `No supported agent detected.` | Check the installation and home paths, then run `lore agents detect`. |

If an installed agent shows drift, check `lore agents status` and reinstall the affected adapter. If a sample hook fails, run `lore agents test` and check `<state_dir>/hook.log`. A passing sample does not grant hook trust in Codex. See [agent setup](agents.md) for the trust step.
