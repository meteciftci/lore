# Backup and restore

```sh
lore backup
lore backup --prune
lore backup --output "$HOME/lore-before-update.zip"
```

These commands create an unencrypted ZIP with Markdown notes, including private notes, archive and trash, a copy of supported configuration keys, and a SHA-256 manifest. The archive excludes the search index, the model cache, the MCP token file, and the TOTP database. The supported configuration can contain machine-specific paths. Keep the ZIP in storage you trust.

Default archives go to `~/lore-backups` unless you set `backup.dir`. With `--prune`, Lore retains the newest `backup.keep` recognized default backups in that directory. A custom output path must end in `.zip`, and the file must not already exist. For automatic daily backups on systemd, run `lore service install --with-backup`. The System page also creates a backup and downloads the ZIP.

The All Files page's Markdown export is a separate ZIP of eligible Markdown files. Use the backup command or the System page to create a manifest-bearing archive that the restore command can read.

## Restore to a separate vault

```sh
lore restore "$HOME/lore-before-update.zip" --target "$HOME/lore-restored" --dry-run
lore restore "$HOME/lore-before-update.zip" --target "$HOME/lore-restored"
LORE_CONFIG_PATH="$HOME/lore-restored/config.toml" lore serve
```

The dry run verifies archive contents, digests, and destination paths without writing the restore. A separate target gets its own search index in a dedicated state subdirectory. Lore creates a config file at the restore target if missing, pointing it at the restored vault and state. Review the copied settings, especially relative paths, and stop the original server first if the two configurations use the same port. Enroll TOTP with the restored configuration before using its panel and update client credentials for the restored instance.

Omit `--target` to restore into the configured vault. Stop its server and any editors before an in-place restore to avoid concurrent changes. Restore refuses to overwrite existing notes unless you specify `--force`. It writes the archived notes and rebuilds the index. Existing notes absent from the archive remain in the vault. An existing config file and existing credentials remain in place.
