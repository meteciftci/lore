"""Lore command line entry point."""

import argparse
import logging
import os
import sqlite3
from dataclasses import replace
from pathlib import Path

from lore import __version__
from lore.auth import token
from lore.config import load_config
from lore.core.index import Index
from lore.core.store import Store


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="lore")
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    subcommands = parser.add_subparsers(dest="command", required=True)
    subcommands.add_parser("reindex", help="Rebuild the search index from Markdown files.")
    serve = subcommands.add_parser("serve", help="Serve Lore over Streamable HTTP.")
    serve.add_argument("--host", help="Override the configured bind host.")
    serve.add_argument("--port", type=int, help="Override the configured bind port.")
    auth = subcommands.add_parser("token", help="Print the shared MCP bearer token.")
    auth.add_argument("--rotate", action="store_true", help="Replace the current token.")
    totp = subcommands.add_parser("totp", help="Manage panel login.")
    totp_commands = totp.add_subparsers(dest="totp_command", required=True)
    totp_commands.add_parser("setup", help="Create the panel login secret and recovery codes.")
    totp_commands.add_parser("status", help="Show whether panel login is configured.")
    reset = totp_commands.add_parser("reset", help="Replace the secret and revoke sessions.")
    reset.add_argument("--yes", action="store_true", required=True)
    agents = subcommands.add_parser("agents", help="Connect Claude Code, Codex, and agy to Lore.")
    agents.add_argument("action", choices=("detect", "install", "uninstall", "status", "test"))
    agents.add_argument("--agent", choices=("claude", "codex", "agy", "all"), default="all")
    agents.add_argument("--dry-run", action="store_true", help="Show the changes without writing.")
    agents.add_argument("--home", type=Path, help="Use this directory instead of the home folder.")
    agents.add_argument("--url", help="Server origin the agents use (default: from the config).")
    tools = subcommands.add_parser("tools", help="Maintain external agent CLIs.")
    tool_actions = tools.add_subparsers(dest="action", required=True)
    for action in ("status", "update", "list"):
        tool_actions.add_parser(action)
    timer = tool_actions.add_parser("timer", help="Manage the nightly systemd user timer.")
    timer.add_argument("timer_action", choices=("install", "uninstall"))
    subcommands.add_parser("init", help="Initialize the vault and MCP token.")
    doctor = subcommands.add_parser("doctor", help="Check this Lore installation.")
    doctor.add_argument("--json", action="store_true", help="Print a machine-readable report.")
    backup = subcommands.add_parser("backup", help="Create a private backup ZIP.")
    backup.add_argument("--output", type=Path)
    backup.add_argument("--prune", action="store_true", help="Prune older default backups.")
    restore = subcommands.add_parser("restore", help="Verify and restore a Lore backup.")
    restore.add_argument("zip", type=Path)
    restore.add_argument("--target", type=Path)
    restore.add_argument("--dry-run", action="store_true")
    restore.add_argument("--force", action="store_true", help="Allow replacing existing notes.")
    service = subcommands.add_parser("service", help="Manage the systemd user service.")
    actions = service.add_subparsers(dest="action", required=True)
    install = actions.add_parser("install")
    install.add_argument("--dry-run", action="store_true")
    install.add_argument("--with-backup", action="store_true")
    for action in ("uninstall", "status", "logs"):
        actions.add_parser(action)
    update = subcommands.add_parser("update", help="Check for or install a Lore release.")
    update.add_argument(
        "--check", action="store_true", help="Check for a newer release without installing."
    )
    update.add_argument(
        "--version", dest="target_version", help="Install a specific X.Y.Z release."
    )
    update.add_argument(
        "--yes", action="store_true", help="Install without prompting for confirmation."
    )
    update.add_argument(
        "--yes-without-rollback",
        action="store_true",
        help="Proceed even if a verified wheel for the current version cannot be cached.",
    )
    args = parser.parse_args(argv)
    journal = os.environ.get("LORE_JOURNAL_SAFE") == "1"
    if args.command == "doctor":
        from lore.diagnostics import doctor

        return doctor(json_output=args.json)
    try:
        if args.command == "init":
            from lore.setup import initialize

            initialize()
            return 0
        if args.command == "service" and args.action == "uninstall":
            from lore.systemd import uninstall

            return uninstall()
        if args.command == "tools" and args.action == "timer" and args.timer_action == "uninstall":
            from lore.systemd import uninstall_tools_timer

            return uninstall_tools_timer()
        if args.command == "tools":
            from lore.tools import command, load_tools_config

            config = load_tools_config()
            if args.action == "timer":
                from lore.systemd import install_tools_timer

                return install_tools_timer(config)
            return command(config, args.action)
        config = load_config()
        if args.command == "backup":
            from lore.backup import create_backup

            path = create_backup(config, args.output, prune=args.prune)
            print("Backup created. The ZIP includes private notes and is unencrypted.")
            if not journal:
                print(path)
            return 0
        if args.command == "restore":
            from lore.backup import restore_backup

            count = restore_backup(
                config, args.zip, args.target, dry_run=args.dry_run, force=args.force,
            )
            print(f"Verified {count} notes." if args.dry_run else f"Restored {count} notes.")
            return 0
        if args.command == "service":
            from lore.systemd import command

            return command(config, args.action, dry_run=getattr(args, "dry_run", False),
                           with_backup=getattr(args, "with_backup", False))
        if args.command == "update":
            from lore.update import run_update

            return run_update(
                config,
                check_only=args.check,
                target_version=args.target_version,
                yes=args.yes,
                yes_without_rollback=args.yes_without_rollback,
            )
        if args.command == "token":
            print(token(config.state_dir, rotate=args.rotate))
            return 0
        if args.command == "agents":
            from lore.agents import command, context

            if args.dry_run and args.action not in ("install", "uninstall"):
                parser.error("--dry-run only applies to install and uninstall")
            home = (args.home or Path.home()).expanduser().resolve()
            ctx = context(
                config, home, url=args.url, create=args.action == "install" and not args.dry_run,
                explicit_home=args.home is not None,
            )
            code, lines = command(args.action, args.agent, ctx, dry_run=args.dry_run)
            print("\n".join(lines))
            return code
        if args.command == "totp":
            from lore.web.auth import Credentials

            credentials = Credentials(config.state_dir)
            if args.totp_command == "status":
                configured, remaining = credentials.status()
                print(f"TOTP: {'configured' if configured else 'not configured'}")
                print(f"Recovery codes remaining: {remaining}")
            else:
                secret, uri, codes = credentials.configure(reset=args.totp_command == "reset")
                print(f"Secret: {secret}\n{uri}\nRecovery codes (shown only once):")
                print("\n".join(codes))
            return 0
        if args.command == "serve":
            import uvicorn

            from lore.server import create_app

            config = replace(
                config,
                host=args.host if args.host is not None else config.host,
                port=args.port if args.port is not None else config.port,
            )
            log_options = {}
            if journal:
                logging.basicConfig(
                    level=logging.INFO, format="%(levelname)s %(name)s %(funcName)s:%(lineno)d",
                )
                # A regular Formatter appends tracebacks even when its format omits the message.
                for handler in logging.getLogger().handlers:
                    handler.setFormatter(_JournalFormatter())
                log_options["log_config"] = None
            uvicorn.run(
                create_app(config),
                host=config.host,
                port=config.port,
                workers=1,
                # Agents keep MCP streams open; without a bound a stop or restart hangs until SIGKILL.
                timeout_graceful_shutdown=5,
                proxy_headers=False,
                access_log=False,
                ws="none",
                **log_options,
            )
            return 0
        count = Index(Store(config.data_root), config.state_dir).rebuild()
    except (OSError, TypeError, ValueError, sqlite3.Error) as error:
        message = "Operation failed. Run lore doctor for details." if journal else str(error)
        parser.exit(1, f"lore: {message}\n")
    print(f"Indexed {count} notes.")
    return 0


class _JournalFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        return f"{record.levelname} {record.name} {record.funcName}:{record.lineno}"


if __name__ == "__main__":
    raise SystemExit(main())
