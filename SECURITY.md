# Security policy

## Supported versions

Submit reports against the current release, 0.1.2, or current source. Include the version or commit in your report.

## Directory listing

The authenticated panel folder picker exposes visible directory names and Git repository markers within the service user's home, subject to OS permissions. It skips symbolic links, hidden directories, and files, and caps each page at 200 directories. Browsing and selecting use same-origin, CSRF-protected forms. Settings display paths from existing mappings even when those paths are outside the picker.

## Reporting a vulnerability

Use the repository host's private vulnerability reporting feature when available. If the repository does not offer it, use a private channel you already have for reaching a maintainer. Keep vulnerability details out of public issues and discussion threads while the report is being investigated.

Include the affected version, configuration needed to observe the issue, expected and observed behavior, and likely impact. Use a fictional test vault and redact credentials, notes, and personal data from all attachments. Coordinate public disclosure with the maintainer after triage.

See the [security guide](docs/guide/security.md) for the deployment threat model and access controls.
