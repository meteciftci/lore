# Update Lore

Lore checks for and installs official releases only when you run `lore update`. It never contacts GitHub in the background.

## Check for a new release

```sh
lore update --check
```

This queries the GitHub Releases API over HTTPS and compares the latest release tag against the installed version without changing files or creating a backup.

## Install an update

```sh
lore update
lore update --yes
lore update --version 0.2.1 --yes
lore update --yes-without-rollback
```

`--yes-without-rollback` also skips the confirmation prompt.

Only the Lore wheel is cached. Installing or rolling back still resolves Python dependencies from PyPI or uv's cache, so a rollback is not guaranteed to work offline.

Before changing the installation, `lore update` performs these steps:

1. Verifies that Lore is running from a `uv tool` release installation (refusing source checkouts and installs made from a local directory with `uv tool install .`) and preserves a custom `UV_TOOL_DIR` when detected via `uv-receipt.toml`.
2. Fetches release metadata, `SHA256SUMS`, and the target wheel over HTTPS (rejecting non-HTTPS redirects, unexpected asset names, oversized downloads, checksum mismatches, and downgrades unless `--version` is given) and stores the verified wheel in `<state_dir>/wheels/` (mode `0700`).
3. Ensures a verified wheel for the currently installed version is cached in `<state_dir>/wheels/` so rollback does not have to download the previous Lore wheel after a failure. If the current version's wheel is neither cached nor downloadable, Lore aborts unless you pass `--yes-without-rollback`.
4. Creates a normal [backup](backup-restore.md) of your vault and configuration.
5. Installs the verified wheel with `uv tool install --force --python-preference only-managed --python 3.13 <wheel>`. If Lore's systemd user service is installed, reinstalls the service unit (preserving `--with-backup` when the backup timer is installed), restarts `lore.service`, reinstalls `lore-tools-update.timer` if present, and checks `/health` for the new version.
6. If installation, unit restart, or `/health` verification fails, rolls back using the cached wheel for the previous version, restarts the service, and prints the pre-update backup path.
7. Runs `lore agents status` to report any drifted agent integrations and prints `lore agents install` so you can review and refresh manually without overwriting custom URLs or hand edits.

## Updating a source checkout

`lore update` refuses to overwrite a source checkout or an install built from a local directory (`uv tool install .`). To update a checkout directly:

```sh
git pull
uv sync
```

If you installed the checkout as a `uv tool`, reinstall it from the updated directory:

```sh
git pull
uv tool install --force --python-preference only-managed --python 3.13 .
```

To migrate from a source checkout to a release installation, download a verified release with `scripts/install.sh` or install the release wheel URL with `uv tool install --force --python-preference only-managed --python 3.13 <wheel-url>`. See [installation](install.md) for details.
