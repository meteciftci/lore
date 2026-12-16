# External agent CLI updates

Run these commands on the server as the OS user who owns the agent installations.

```sh
lore tools list
lore tools status
lore tools update
```

`list` shows the tool definitions and whether each is enabled. `status` probes installed, enabled CLIs for their current versions and reports the last recorded update result. `update` checks the version before and after each update. It skips missing or disabled CLIs and reports `skipped: running` when it finds a matching process owned by the same user. If the initial version cannot be verified, it records the failure and moves on to the next tool. An unsafe executable, failed update, or failed integration test makes the command exit with status 1.

## Configure tool definitions

A tool may set `ignore_paths` (absolute or `~` directories): processes running from there do not count as the tool being in use. The Codex default ignores its separately installed background app server.

The first use creates `tools.toml` next to `config.toml` if the file is missing. The defaults run `claude update`, `codex update`, and `agy update`. Edit the existing file to accommodate installations that use a different command. Use `enabled = false` to keep an entry out of version probes and updates. Add a table to support another CLI.

```toml
[tools.example]
executable = "/home/alice/.local/bin/example"
version_args = ["--version"]
update_args = ["self-update", "--quiet"]
enabled = true
```

Use an absolute executable path or a name on the updater's PATH. Lore omits untrusted PATH directories and checks the executable and symlink target chain before launching it. User-owned paths writable by the account’s private primary group are accepted. Pass each argument as a separate item. The version command should print a dotted version such as `1.2.3`. Lore runs the CLI from the service user's home with a small environment, no terminal, and closed input. A version probe has a 10-second timeout and an update has a five-minute timeout.

Lore writes the latest attempt for each tool to `<state_dir>/tools-state.json`. The mode-0600 snapshot includes before and after versions, the last observed version, result, UTC timestamp, and a short redacted output excerpt. When the version of Claude, Codex, or agy changes, Lore tests any existing integration and includes the result in the snapshot. A CLI without Lore integration records a skipped test. The panel's **Yeniden tara** action reads the integration files and snapshot again.

## Nightly systemd timer

```sh
lore tools timer install
lore tools timer uninstall
```

Installation enables `lore-tools-update.timer`. It schedules `lore-tools-update.service` at local midnight with up to an hour of randomized delay and catches up on missed runs once the user manager starts. The units are independent of `lore.service`. The existing integration test may fail when Lore's MCP endpoint is unavailable. To keep the systemd user manager running after logout, enable lingering for that account where appropriate.

Inspect the runner's summary with `journalctl --user -u lore-tools-update.service`. Uninstalling the timer removes its two unit files and preserves tool definitions and the last status snapshot.
