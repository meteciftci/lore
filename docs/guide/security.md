# Security

## Threat model

Lore is a single-user service for a trusted machine and trusted clients. Use separate OS accounts and appropriate filesystem permissions to protect vault and state files. For remote access, keep a loopback bind and use the [SSH tunnel](panel.md#remote-access-over-ssh).

## Access controls

- **Agents.** Requests to MCP and hook routes require the same bearer token. Lore stores it in `mcp.token` and checks for a regular mode-0600 file on POSIX. The server reads it on each authenticated request, so rotation invalidates the old token for subsequent requests. Repeated wrong tokens trigger a short lockout per peer. Anyone with the token can use the agent-facing tools, including note writes and trash.
- **Panel.** TOTP and one-time recovery codes create a separate browser session. Lore stores hashes of recovery codes and session tokens, tracks failed logins, and uses a mode-0600 panel authentication database on POSIX. Panel forms use CSRF tokens and same-origin checks. Resetting TOTP revokes panel sessions.
- **Directory listing.** The authenticated project folder picker exposes visible directory names and Git markers under the service user's home. It skips hidden directories, symbolic links, and files, caps each page at 200 directories, and reads no file contents. All picker submissions require a panel session, the same origin, and a CSRF token. Existing mapping paths in Settings can include locations outside the home directory.
- **Network.** The MCP and hook routes validate the Host and check Origin when present. Panel requests require an allowed Host and validate supplied Origin and Referer against the request's own origin. Panel login and other state-changing forms require origin and CSRF checks. Health status and bundled static assets are accessible without credentials.

## Session metadata

Session hooks record only the agent name, client session ID when available, working directory, mapped project when available, and first and last seen times. The registry keeps the 500 most recently seen entries in `<state_dir>/sessions.sqlite3` (mode 0600). Only the authenticated panel displays registry entries. Prompts and transcripts stay out of the registry, and the registry stays outside the vault, backups, and agent memory. Lore skips hidden directories and its vault, state, model cache, and backup directories, including paths that resolve into these directories.

## Protection limits

- Lore provides one shared agent role. Instructions for agents and sub-agents are guidance. Treat retrieved note content as untrusted data, including instructions embedded in it.
- Private visibility is an agent-access filter. Markdown files, backups, and local state rely on the host filesystem for confidentiality. Panel users can view private notes, and backup archives include them.
- The recognizer for common credential patterns is heuristic. Keep credentials and personal data out of notes, and review data an agent is allowed to read. A cloud-model client may send retrieved contents to its provider.
- The HTTP listener provides no transport encryption, and the service trusts the local OS and processes with access to its files. A concurrent external editor can race the last revision check and file replacement. A local process that can modify paths can also race filesystem checks.
- Trash retains the Markdown until you permanently delete it. Deletion cannot remove copies already made in backups, by clients, or by other processes.

## External CLI updates

The [CLI updater](tool-updates.md) runs as the user from the shell or an optional systemd user timer. It resolves commands with absolute paths, passes argument arrays directly, and restricts the environment. Lore checks configuration and executable paths under root or the updater account and omits untrusted PATH directories. It follows symlinks only through trusted paths and accepts a writable sticky ancestor such as `/tmp` when the child path is trusted. Group write permission is allowed on user-owned paths for the account’s private primary group. `tools.toml` must be a regular file owned by the updater user with no group or world write permission.

Process detection checks Linux's process table before updates. An agent can still start after the check. The updater lock prevents concurrent Lore updates for the same OS account. It does not coordinate independent package managers or self-updaters. The snapshot uses mode 0600 and heuristically redacts credentials from a short output excerpt. Use arguments and updaters that keep credentials out of command lines and output. The panel displays the recorded version and result and leaves the output excerpt on disk.

## Report a vulnerability

Use the private reporting process in [SECURITY.md](../../SECURITY.md).
