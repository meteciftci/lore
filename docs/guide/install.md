# Install Lore

Install [uv](https://docs.astral.sh/uv/getting-started/installation/) and run these commands from the Lore checkout. uv can provision Python 3.13 if needed.

```sh
uv tool install --python 3.13 .
lore --version
lore init
lore totp setup
lore doctor
```

If the launcher is outside your shell's PATH, run `uv tool update-shell` and reopen the shell. Lore needs Python 3.13 or newer with SQLite FTS5 and extension loading. The default embedding mode downloads a model on first use if it is missing. For an offline installation with dependencies already available, set `search.mode = "basic"` in [configuration](configuration.md) before starting Lore.

Initialization creates the vault layout, state directory, bearer token, and a config file if one is missing. A fresh initialization chooses `~/lore` unless an existing configuration, data-root override, or legacy `~/lore-data` takes precedence. The TOTP command prints the secret, enrollment URI, and recovery codes. See [panel login](panel.md) for enrollment.

On an existing installation, `lore init` reports permission changes as it sets the state directory to `0700` and the configuration file and MCP token to `0600`. It also protects the default configuration directory when it is separate from the vault, and leaves the parent of a custom config file alone. Init rejects symlinks in these paths and preserves the vault's mode.

## Start the server

To use the Linux systemd user manager, run these commands as the account that owns the vault.

```sh
lore service install
lore service status
lore agents install
```

The installer writes a user unit, enables it, starts it, and waits for `/health`. Add `--with-backup` to the install command for the daily timer. Use `lore service install --dry-run --with-backup` to preview the generated units. To keep the user manager available after logout, check whether lingering is enabled for your account. In this example the account is `alice`.

```sh
loginctl show-user alice -p Linger
loginctl enable-linger alice
```

For a foreground process, run `lore serve` instead. `lore serve --host 127.0.0.1 --port 8765` demonstrates the runtime bind overrides. Keep the configured bind and port in sync with the address your agents use. Open `http://127.0.0.1:8765/` for the panel or request `/health` for server status. See [agent setup](agents.md) for client-specific steps.

Use `lore service logs` to read recent server journal entries. `lore service uninstall` stops and removes Lore-managed units. The vault and state remain on disk.
