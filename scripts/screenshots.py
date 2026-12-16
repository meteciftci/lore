"""Generate README screenshots from a self-contained temporary Lore instance.

Run with:
    uv run --with playwright python scripts/screenshots.py

Set LORE_CHROMIUM_EXECUTABLE (or CHROMIUM_EXECUTABLE) to use a system Chromium binary.
"""

from __future__ import annotations

import http.client
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from lore.web.auth import Credentials, totp_code

ROOT = Path(__file__).resolve().parents[1]
OUT_DIR = ROOT / "docs" / "images"
VIEWPORT = {"width": 1440, "height": 900}

DEMO_NOTES: dict[str, str] = {
    "projects/observatory/overview.md": """\
---
id: 11111111-1111-4111-8111-111111111101
title: "Observatory: Architecture Overview"
type: summary
project: observatory
status: verified
source: user
tags: [architecture, telemetry, local-first]
created: 2026-12-02T09:00:00Z
updated: 2026-12-16T08:40:00Z
---
Observatory is a lightweight telemetry collector for local services.

- Stores structured events in append-only daily logs and mirrors key metrics into SQLite.
- Keeps query latency under 50 ms on a laptop with zero external broker dependencies.
- See [[projects/observatory/decisions/sqlite-projection|SQLite projection decision]] and [[projects/observatory/tasks|open tasks]].
""",
    "projects/observatory/tasks.md": """\
---
id: 11111111-1111-4111-8111-111111111102
title: "Observatory: Open Tasks"
type: task
project: observatory
status: verified
source: claude-code
tags: [roadmap, sqlite]
created: 2026-12-04T10:15:00Z
updated: 2026-12-16T09:10:00Z
---
- [ ] Add rolling retention policy for archived SQLite partitions
- [ ] Benchmark FTS5 query planner with 50,000 synthetic spans
- [ ] Document loopback-only deployment and SSH port forwarding
- [x] Implement idempotent schema migration on startup
- [x] Add nightly verified ZIP snapshot job
""",
    "projects/observatory/decisions/sqlite-projection.md": """\
---
id: 11111111-1111-4111-8111-111111111103
title: "Use SQLite FTS5 as a Rebuildable Search Projection"
type: decision
project: observatory
status: verified
source: claude-code
tags: [sqlite, search, architecture]
created: 2026-12-06T14:20:00Z
updated: 2026-12-15T17:30:00Z
---
## Context

Plain Markdown files are easy to read, edit, diff, and back up, but scanning thousands of files on every agent query is too slow.

## Decision

Keep Markdown files as the single source of truth and maintain a local SQLite FTS5 projection for instant keyword and faceted search.

- The index can be deleted and rebuilt from disk at any time with `lore reindex`.
- File changes are reconciled automatically by the background watcher.
- Private notes remain excluded from the agent-facing index.

## Consequences

- Backups stay small and human-readable because they exclude the SQLite cache.
- Search stays fast even when semantic embeddings are disabled or still warming up.
""",
    "projects/observatory/decisions/local-first-sync.md": """\
---
id: 11111111-1111-4111-8111-111111111104
title: "Keep Sync Out of Core Storage"
type: decision
project: observatory
status: verified
source: codex
tags: [storage, backup]
created: 2026-12-08T11:00:00Z
updated: 2026-12-14T16:10:00Z
---
Core storage writes plain files atomically and relies on verified ZIP backups instead of embedding a custom sync protocol.
""",
    "projects/observatory/sessions/2026-12-15-query-planner.md": """\
---
id: 11111111-1111-4111-8111-111111111105
title: "2026-12-15: SQLite Query Planner Review"
type: session
project: observatory
status: verified
source: claude-code
tags: [sqlite, performance]
created: 2026-12-15T18:00:00Z
updated: 2026-12-15T18:45:00Z
---
Reviewed `EXPLAIN QUERY PLAN` output for faceted search queries. Adding the composite `(area, updated DESC, path)` index cut median search latency to 12 ms.
""",
    "projects/harbor/overview.md": """\
---
id: 11111111-1111-4111-8111-111111111201
title: "Harbor: Release Automation"
type: summary
project: harbor
status: verified
source: user
tags: [release, packaging]
created: 2026-12-03T12:00:00Z
updated: 2026-12-15T14:20:00Z
---
Harbor manages reproducible wheel builds, SHA-256 verification manifests, and tagged releases.
""",
    "projects/harbor/tasks.md": """\
---
id: 11111111-1111-4111-8111-111111111202
title: "Harbor: Release Checklist"
type: task
project: harbor
status: verified
source: codex
tags: [release]
created: 2026-12-10T09:00:00Z
updated: 2026-12-16T07:50:00Z
---
- [ ] Verify SHA256SUMS generation on macOS and Linux runners
- [x] Pin Python 3.13 in tool installation instructions
""",
    "projects/harbor/decisions/zero-downtime-deploy.md": """\
---
id: 11111111-1111-4111-8111-111111111203
title: "Verify Health Endpoint Before Completing Upgrades"
type: decision
project: harbor
status: verified
source: codex
tags: [release, reliability]
created: 2026-12-11T15:30:00Z
updated: 2026-12-15T11:05:00Z
---
Every automated upgrade creates a backup first, restarts the service, and checks `/health` for the expected version before declaring success.
""",
    "projects/compass/overview.md": """\
---
id: 11111111-1111-4111-8111-111111111301
title: "Compass: CLI Documentation Index"
type: summary
project: compass
status: unverified
source: antigravity
tags: [docs, cli]
created: 2026-12-12T08:00:00Z
updated: 2026-12-14T19:00:00Z
---
Tracks command-line guides, link integrity checks, and onboarding examples for new contributors.
""",
    "projects/compass/sessions/2026-12-14-api-triage.md": """\
---
id: 11111111-1111-4111-8111-111111111302
title: "2026-12-14: Documentation Triage"
type: session
project: compass
status: verified
source: antigravity
tags: [docs]
created: 2026-12-14T19:15:00Z
updated: 2026-12-14T19:30:00Z
---
Audited installation guides and removed platform-specific assumptions from the quickstart section.
""",
    "knowledge/backup-verification.md": """\
---
id: 11111111-1111-4111-8111-111111111401
title: "Verifying Backup Archives Before Restore"
type: knowledge
status: verified
source: user
tags: [backup, sqlite, operations]
created: 2026-12-05T09:00:00Z
updated: 2026-12-15T09:00:00Z
---
Run `lore restore backup.zip --target /tmp/check --dry-run` to validate manifest hashes and archive structure without modifying the live vault.
""",
    "daily/2026-12-16.md": """\
---
id: 11111111-1111-4111-8111-111111111501
title: "2026-12-16"
type: daily
status: verified
source: user
tags: [daily]
created: 2026-12-16T08:00:00Z
updated: 2026-12-16T09:30:00Z
---
- Finalized SQLite projection benchmarks for Observatory.
- Prepared release notes and verified installation guide links.
""",
    "profile/working-style.md": """\
---
id: 11111111-1111-4111-8111-111111111601
title: "Engineering Conventions"
type: preference
status: verified
source: user
pinned: true
tags: [preferences]
created: 2026-12-01T08:00:00Z
updated: 2026-12-13T10:00:00Z
---
- Prefer plain Markdown and SQLite over external daemons.
- Keep examples fictional and free of personal hostnames or credentials.
""",
}

FAKE_TOOL_STATE = {
    "claude": {
        "old_version": "2.1.12",
        "new_version": "2.1.14",
        "version": "2.1.14",
        "result": "updated",
        "output": "",
        "agent_test": {"result": "passed", "output": ""},
        "timestamp": "2026-12-16T03:12:00+00:00",
    },
    "codex": {
        "old_version": "0.42.0",
        "new_version": "0.42.0",
        "version": "0.42.0",
        "result": "unchanged",
        "output": "",
        "agent_test": None,
        "timestamp": "2026-12-16T03:12:15+00:00",
    },
    "agy": {
        "old_version": "1.8.2",
        "new_version": "1.8.3",
        "version": "1.8.3",
        "result": "updated",
        "output": "",
        "agent_test": {"result": "passed", "output": ""},
        "timestamp": "2026-12-16T03:12:30+00:00",
    },
}


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _isolated_env(
    fake_home: Path, config_path: Path, data_root: Path, state_dir: Path
) -> dict[str, str]:
    env = dict(os.environ)
    for key in ("CLAUDE_CONFIG_DIR", "CODEX_HOME", "LORE_JOURNAL_SAFE"):
        env.pop(key, None)
    env.update(
        {
            "HOME": str(fake_home),
            "XDG_CONFIG_HOME": str(fake_home / ".config"),
            "XDG_DATA_HOME": str(fake_home / ".local" / "share"),
            "XDG_CACHE_HOME": str(fake_home / ".cache"),
            "XDG_STATE_HOME": str(fake_home / ".local" / "state"),
            "LORE_CONFIG_PATH": str(config_path),
            "LORE_DATA_ROOT": str(data_root),
            "LORE_STATE_DIR": str(state_dir),
        }
    )
    return env


def _wait_for_server(port: int, timeout: float = 15.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=0.5)
        try:
            conn.request("GET", "/health")
            resp = conn.getresponse()
            body = resp.read(4096)
            reconcile = resp.getheader("X-Lore-Reconcile", "")
            if (
                resp.status == 200
                and json.loads(body).get("status") == "ok"
                and reconcile == "ready"
            ):
                return
        except (OSError, ValueError, http.client.HTTPException):
            pass
        finally:
            conn.close()
        time.sleep(0.2)
    raise RuntimeError("Timed out waiting for temporary Lore server /health to become ready.")


def _chromium_executable() -> str | None:
    for var in (
        "LORE_CHROMIUM_EXECUTABLE",
        "CHROMIUM_EXECUTABLE",
        "PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH",
    ):
        value = os.environ.get(var, "").strip()
        if value:
            return value
    return None


def main() -> int:
    from playwright.sync_api import sync_playwright

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    port = int(os.environ.get("LORE_DEMO_PORT") or _free_port())
    base_url = f"http://127.0.0.1:{port}"

    with tempfile.TemporaryDirectory(prefix="lore-screenshots-") as tmp:
        fake_home = Path(tmp) / "home"
        fake_home.mkdir(mode=0o700)
        config_dir = fake_home / ".config" / "lore"
        config_dir.mkdir(mode=0o700, parents=True)
        config_path = config_dir / "config.toml"
        data_root = fake_home / "lore"
        state_dir = fake_home / ".local" / "share" / "lore"

        for project in ("observatory", "harbor", "compass"):
            (fake_home / "projects" / project).mkdir(parents=True, exist_ok=True)

        config_path.write_text(
            f'data_root = "{data_root}"\n'
            f'state_dir = "{state_dir}"\n'
            'context_budget = 4000\n'
            'time_zone = "UTC"\n\n'
            "[server]\n"
            'host = "127.0.0.1"\n'
            f"port = {port}\n\n"
            "[search]\n"
            'mode = "basic"\n\n'
            '[[projects]]\nname = "observatory"\npaths = ["~/projects/observatory"]\n\n'
            '[[projects]]\nname = "harbor"\npaths = ["~/projects/harbor"]\n\n'
            '[[projects]]\nname = "compass"\npaths = ["~/projects/compass"]\n',
            encoding="utf-8",
        )
        config_path.chmod(0o600)

        env = _isolated_env(fake_home, config_path, data_root, state_dir)

        subprocess.run([sys.executable, "-m", "lore.cli", "init"], env=env, check=True)

        for rel_path, body in DEMO_NOTES.items():
            note_file = data_root / rel_path
            note_file.parent.mkdir(parents=True, exist_ok=True)
            note_file.write_text(body, encoding="utf-8")

        subprocess.run([sys.executable, "-m", "lore.cli", "reindex"], env=env, check=True)

        # Populate fake agent integrations inside the temporary HOME only.
        for agent_name in ("claude", "codex", "agy"):
            subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "lore.cli",
                    "agents",
                    "install",
                    "--agent",
                    agent_name,
                    "--home",
                    str(fake_home),
                    "--url",
                    base_url,
                ],
                env=env,
                check=True,
                stdout=subprocess.DEVNULL,
            )

        tools_state_path = state_dir / "tools-state.json"
        tools_state_path.write_text(json.dumps(FAKE_TOOL_STATE, indent=2), encoding="utf-8")
        tools_state_path.chmod(0o600)

        secret, _uri, _codes = Credentials(state_dir).configure()

        server = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "lore.cli",
                "serve",
                "--host",
                "127.0.0.1",
                "--port",
                str(port),
            ],
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            _wait_for_server(port)
            launch_kwargs: dict = {"headless": True}
            executable = _chromium_executable()
            if executable:
                launch_kwargs["executable_path"] = executable

            with sync_playwright() as playwright:
                # A browser already running elsewhere (for hosts without Chromium's libraries).
                cdp = os.environ.get("LORE_CDP_URL", "").strip()
                browser = (playwright.chromium.connect_over_cdp(cdp) if cdp
                           else playwright.chromium.launch(**launch_kwargs))
                try:
                    context = browser.new_context(viewport=VIEWPORT)
                    page = context.new_page()

                    page.goto(f"{base_url}/giris", wait_until="networkidle")
                    code = totp_code(secret, int(time.time()) // 30)
                    page.fill("#code", code)
                    page.click('button[type="submit"]')
                    page.wait_for_url(f"{base_url}/", timeout=10000)
                    page.wait_for_load_state("networkidle")

                    note_path = "projects/observatory/decisions/sqlite-projection.md"
                    captures = [
                        ("home.png", f"{base_url}/"),
                        ("project-detail.png", f"{base_url}/proje-detay?proje=observatory"),
                        ("search.png", f"{base_url}/arama?q=sqlite"),
                        ("note-view.png", f"{base_url}/editor?dosya={note_path}"),
                        ("agents.png", f"{base_url}/ajanlar"),
                    ]
                    for filename, target_url in captures:
                        page.goto(target_url, wait_until="networkidle")
                        dest = OUT_DIR / filename
                        page.screenshot(path=str(dest), full_page=False)
                        print(f"Saved {dest.relative_to(ROOT)}")
                finally:
                    browser.close()
        finally:
            server.terminate()
            try:
                server.wait(timeout=5)
            except subprocess.TimeoutExpired:
                server.kill()
                server.wait(timeout=5)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
