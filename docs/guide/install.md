# Install Lore

Install [uv](https://docs.astral.sh/uv/getting-started/installation/) first. uv can provision Python 3.13 automatically. Lore requires Python 3.13 or newer with SQLite FTS5 and extension loading.

## Supported platforms

- **Linux with systemd**: supported and used daily, with optional systemd user units for the server, daily backups, and nightly external CLI updates.
- **macOS**: runs with `lore serve` in the foreground. There is no background service installer yet, and macOS support is covered only by CI.
- **Windows**: not supported natively. Use WSL2 on Windows.

## Install from a release

Download `scripts/install.sh` from the [GitHub repository](https://github.com/meteciftci/lore), review it, and run it. The installer requires `uv`, downloads the release wheel and `SHA256SUMS` over HTTPS, verifies the SHA-256 digest, saves the verified wheel under `<state_dir>/wheels/`, and runs `uv tool install`.

```sh
sh scripts/install.sh
# Or pin a specific release:
sh scripts/install.sh --version 0.2.0
```

You can also install a release wheel directly from [GitHub Releases](https://github.com/meteciftci/lore/releases) with `uv`:

```sh
uv tool install --force --python-preference only-managed --python 3.13 \
  https://github.com/meteciftci/lore/releases/download/v0.2.0/lore_memory-0.2.0-py3-none-any.whl
```

If `lore` is not on your shell's PATH, run `uv tool update-shell` and reopen your shell.

## Install from source

From a local clone of the repository:

```sh
git clone https://github.com/meteciftci/lore.git
cd lore
uv tool install --python-preference only-managed --python 3.13 .
```

For local development inside the repository checkout, use `uv sync` and run commands with `uv run lore ...`.

## Initialize Lore

```sh
lore --version
lore init
lore totp setup
lore doctor
```

The default embedding mode downloads a local FastEmbed model on first use if it is missing. For an offline installation with dependencies already available, set `search.mode = "basic"` in [configuration](configuration.md) before starting Lore.

Initialization creates the vault layout, state directory, bearer token, and a config file if one is missing. A fresh initialization chooses `~/lore` unless an existing configuration, data-root override, or legacy `~/lore-data` takes precedence. `lore totp setup` prints the secret, enrollment URI, and recovery codes. See [panel login](panel.md) for enrollment.

On an existing installation, `lore init` reports permission changes as it sets the state directory to `0700` and the configuration file and MCP token to `0600`. It also protects the default configuration directory when it is separate from the vault, and leaves the parent of a custom config file alone. Init rejects symlinks in these paths and preserves the vault's mode.

## Start the server

### Linux (systemd user service)

Run these commands as the account that owns the vault:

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

Use `lore service logs` to read recent server journal entries. `lore service uninstall` stops and removes Lore-managed units. The vault and state remain on disk.

### Foreground (macOS and Linux)

Run Lore in the foreground with `lore serve`. `lore serve --host 127.0.0.1 --port 8765` demonstrates the runtime bind overrides. Keep the configured bind and port in sync with the address your agents use. Open `http://127.0.0.1:8765/` for the panel or request `/health` for server status.

See [agent setup](agents.md) for client-specific steps and [updating](updating.md) to upgrade a release installation.
