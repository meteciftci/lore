"""Verify the release documentation with the installed CLI."""

import subprocess
import sys
from pathlib import Path
from runpy import run_path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "check_docs.py"


def test_docs_check_runs():
    result = subprocess.run([sys.executable, str(SCRIPT)], check=False, capture_output=True, text=True)
    assert result.returncode == 0, result.stdout + result.stderr


def test_docs_check_reports_broken_links_and_commands(tmp_path):
    check = run_path(str(SCRIPT))["check"]
    for name in ("CHANGELOG.md", "CONTRIBUTING.md", "SECURITY.md"):
        (tmp_path / name).write_text("", encoding="utf-8")
    (tmp_path / "README.md").write_text(
        "# Quickstart\n\n[Valid](#quickstart) [Broken][missing] [No anchor](#other)\n\n"
        "[missing]: missing.md\n\n"
        "`lore agents install`\n\n```sh\nlore service unknown\nlore unknown\n"
        "lore tools timer unknown\n```\n",
        encoding="utf-8",
    )

    assert check(tmp_path) == [
        "README.md: missing link target missing.md",
        "README.md: missing link anchor #other",
        "README.md:10: unknown CLI command lore service unknown",
        "README.md:11: unknown CLI command lore unknown",
        "README.md:12: unknown CLI command lore tools timer unknown",
    ]
