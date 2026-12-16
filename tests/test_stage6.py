import io
import json
import logging
import os
import re
import sqlite3
import tomllib
from contextlib import closing
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from stat import S_IFLNK, S_IMODE
from struct import pack_into
from time import time
from types import SimpleNamespace
from zipfile import ZIP_DEFLATED, ZIP_STORED, ZipFile, ZipInfo
from zlib import crc32

import pytest
from starlette.testclient import TestClient

from lore import backup, diagnostics, setup, systemd
from lore.auth import read_token
from lore.backup import last_backup
from lore.cli import _JournalFormatter, main
from lore.config import load_config
from lore.core import embeddings
from lore.core.index import Index
from lore.core.store import Store
from lore.server import create_app
from lore.web.auth import Credentials, totp_code

TOKEN = "A" * 42 + "B"
SECRET = "GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ"
SESSION = "test-session-secret-value"
BASE_CONFIG = 'data_root = "test vault"\nstate_dir = "test state"\n'
ORIGIN = "http://127.0.0.1"


@pytest.fixture
def home(tmp_path, monkeypatch):
    home = tmp_path / "home with spaces"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / ".config"))
    monkeypatch.setenv("XDG_DATA_HOME", str(home / ".local/share"))
    for var in (
        "LORE_DATA_ROOT", "LORE_STATE_DIR", "LORE_CONFIG_PATH", "LORE_MODEL_CACHE_DIR",
        "LORE_JOURNAL_SAFE", "CODEX_HOME", "CLAUDE_CONFIG_DIR",
    ):
        monkeypatch.delenv(var, raising=False)
    # Every systemd command in this test module must resolve to a fake or be stubbed.
    binary = tmp_path / "bin"
    binary.mkdir()
    monkeypatch.setenv("PATH", str(binary))
    return home


@pytest.fixture
def initialized(home, capsys):
    path = home / ".config/lore/config.toml"
    path.parent.mkdir(parents=True)
    path.write_text(BASE_CONFIG + '[search]\nmode = "basic"\n[backup]\nkeep = 2\n')
    assert main(["init"]) == 0
    config = load_config()
    (config.state_dir / "mcp.token").write_text(TOKEN)
    credentials = Credentials(config.state_dir)
    credentials.configure()
    with credentials.connect() as db:
        db.execute("UPDATE totp SET secret = ?", (SECRET,))
        db.execute("INSERT INTO sessions VALUES (?, ?, ?, ?)", (SESSION, SESSION, 0, 1))
    capsys.readouterr()
    return config


def safe_output(capsys):
    output = capsys.readouterr()
    for secret in (TOKEN, SECRET, SESSION):
        assert secret not in output.out
        assert secret not in output.err
    return output


def cli_failure(arguments, capsys, match):
    with pytest.raises(SystemExit) as exc:
        main(arguments)
    assert exc.value.code == 1
    assert match in safe_output(capsys).err


def test_init_new_home_and_idempotence(home, capsys):
    assert main(["init"]) == 0
    original = safe_output(capsys).out
    for command in ("lore totp setup", "lore service install", "lore agents install"):
        assert command in original
    config = load_config()
    paths = [config.config_path, config.state_dir / "mcp.token"]
    snapshots = [(p.read_bytes(), p.stat().st_mtime_ns) for p in paths]
    assert config.data_root == home / "lore"
    assert all((config.data_root / folder).is_dir() for folder in ("knowledge", "personal", "inbox"))
    assert config.search_mode == "local"
    assert (config.host, config.port) == ("127.0.0.1", 8765)
    assert b"# [[projects]]" in snapshots[0][0] and b"# allowed_hosts" in snapshots[0][0]
    assert all(S_IMODE(path.stat().st_mode) == 0o600 for path in paths)
    assert S_IMODE(config.state_dir.stat().st_mode) == 0o700
    assert main(["init"]) == 0
    assert [(p.read_bytes(), p.stat().st_mtime_ns) for p in paths] == snapshots
    assert read_token(config.state_dir) not in safe_output(capsys).out


@pytest.mark.parametrize("entry", ["regular", "symlink", "fifo"])
def test_init_checks_config_created_between_read_and_write(home, capsys, monkeypatch, entry):
    config_path = home / ".config/lore/config.toml"
    target = home / "outside"
    target.write_text("# leave this alone\n")
    target.chmod(0o644)
    write_new_at = setup.write_new_at

    def concurrent_write(parent, name, content):
        if entry == "symlink":
            os.symlink(target, name, dir_fd=parent)
        elif entry == "fifo":
            os.mkfifo(name, dir_fd=parent)
        else:
            config_path.write_text(BASE_CONFIG)
            config_path.chmod(0o644)
        return write_new_at(parent, name, content)

    monkeypatch.setattr(setup, "write_new_at", concurrent_write)
    if entry == "regular":
        assert main(["init"]) == 0
        assert config_path.read_text() == BASE_CONFIG
        config = load_config()
        assert read_token(config.state_dir) and (config.data_root / "inbox").is_dir()
        assert not (home / "lore").exists()
        assert S_IMODE(config_path.stat().st_mode) == 0o600
        assert f"{config_path} (0644 → 0600)" in safe_output(capsys).out
    else:
        cli_failure(["init"], capsys, "config.toml")
    assert target.read_text() == "# leave this alone\n"
    assert S_IMODE(target.stat().st_mode) == 0o644


def test_init_normalizes_parent_segments_without_creating_canceled_dirs(home, capsys, monkeypatch):
    config_path = home / ".config/staging/../lore/config.toml"
    monkeypatch.setenv("LORE_CONFIG_PATH", str(config_path))
    monkeypatch.setenv("LORE_STATE_DIR", str(home / "missing/../state"))
    assert main(["init"]) == 0
    assert (home / ".config/lore/config.toml").is_file()
    assert read_token(home / "state")
    assert load_config(config_path).state_dir == home / "state"
    assert not (home / ".config/staging").exists()
    assert not (home / "missing").exists()


def test_init_tightens_existing_permissions(home, capsys, monkeypatch):
    vault = home / "vault"
    vault.mkdir(mode=0o755)
    monkeypatch.setenv("LORE_DATA_ROOT", str(vault))
    assert main(["init"]) == 0
    config = load_config()
    capsys.readouterr()
    targets = {
        config.state_dir: 0o700,
        config.config_path.parent: 0o700,
        config.config_path: 0o600,
        config.state_dir / "mcp.token": 0o600,
    }
    original_token = read_token(config.state_dir)
    for target in targets:
        target.chmod(0o755)

    assert main(["init"]) == 0
    output = capsys.readouterr().out
    for target, mode in targets.items():
        assert S_IMODE(target.stat().st_mode) == mode
        assert f"{target} (0755 → {mode:04o})" in output
    assert S_IMODE(vault.stat().st_mode) == 0o755
    assert read_token(config.state_dir) == original_token and original_token not in output
    assert main(["init"]) == 0
    assert "Permissions tightened" not in capsys.readouterr().out


@pytest.mark.parametrize("entry", ["state", "state-parent", "config", "config-parent", "token"])
def test_init_rejects_symlinks(home, capsys, monkeypatch, entry):
    outside = home / "outside"
    outside.mkdir(mode=0o755)
    target = outside / "original"
    target.write_text(TOKEN)
    target.chmod(0o644)
    config = home / ".config/lore/config.toml"
    state = home / "state"
    monkeypatch.setenv("LORE_STATE_DIR", str(state))
    if entry == "state-parent":
        monkeypatch.setenv("LORE_STATE_DIR", str(state / "nested"))
    if entry in {"state", "state-parent"}:
        state.symlink_to(outside, target_is_directory=True)
    elif entry == "token":
        state.mkdir()
        (state / "mcp.token").symlink_to(target)
    else:
        config.parent.parent.mkdir()
        if entry == "config-parent":
            config.parent.symlink_to(outside, target_is_directory=True)
        else:
            config.parent.mkdir()
            config.symlink_to(target)

    cli_failure(["init"], capsys, "lore:")
    assert S_IMODE(outside.stat().st_mode) == 0o755
    assert S_IMODE(target.stat().st_mode) == 0o644
    assert list(outside.iterdir()) == [target]
    assert target.read_text() == TOKEN


def test_init_preserves_legacy_vault(home, capsys):
    legacy = home / "lore-data"
    legacy.mkdir()
    (legacy / "existing.md").write_text("Existing")
    assert main(["init"]) == 0
    assert load_config().data_root == legacy
    assert (legacy / "existing.md").read_text() == "Existing"
    safe_output(capsys)


def populate(config):
    store = Store(config.data_root)
    note = store.create("Example note")
    private = store.create("Private example", visibility="private")
    (store.root / "archive" / "old.MD").write_text("Archived Markdown")
    (store.root / ".trash" / "removed.md").write_text("Trashed Markdown")
    (store.root / "ignored.txt").write_text("Ignored")
    return store, note, private


def test_backup_restore_round_trip(initialized, home, capsys):
    config = initialized
    store, note, private = populate(config)
    with config.config_path.open("a") as file:
        file.write(f'\ntoken = "{TOKEN}"\ntotp_secret = "{SECRET}"\nsessions = ["{SESSION}"]\n')
    source = home / "custom.zip"
    assert main(["backup", "--output", str(source)]) == 0
    assert S_IMODE(source.stat().st_mode) == 0o600
    assert last_backup(config) is not None
    with ZipFile(source) as archive:
        assert set(archive.namelist()) == {
            note.path.as_posix(), private.path.as_posix(), "archive/old.MD", ".trash/removed.md",
            "manifest.json", "config.toml",
        }
        manifest = json.loads(archive.read("manifest.json"))
        assert manifest["file_count"] == 5
        assert datetime.fromisoformat(manifest["time"]).tzinfo is not None
        for member in archive.namelist():
            data = archive.read(member)
            assert all(secret.encode() not in data for secret in (TOKEN, SECRET, SESSION))
        assert tomllib.loads(archive.read("config.toml").decode())["backup"] == {"keep": 2}

    target = home / "restored vault"
    arguments = ["restore", str(source), "--target", str(target)]
    assert main([*arguments, "--dry-run"]) == 0
    assert not target.exists()
    assert not (config.state_dir / "restores").exists()
    assert main(arguments) == 0
    assert (target / "archive/old.MD").read_text() == "Archived Markdown"
    assert (target / private.path).read_bytes() == store.read_bytes(private.path)[0]
    assert (target / "config.toml").exists()
    [index] = list((config.state_dir / "restores").glob("*/index.sqlite3"))
    restored = load_config(target / "config.toml")
    assert restored.data_root == target and restored.state_dir == index.parent
    with closing(sqlite3.connect(index)) as db:
        assert db.execute("SELECT count(*) FROM notes").fetchone() == (1,)
    assert not (config.state_dir / "index.sqlite3").exists()
    (target / note.path).write_text("Local edit")
    cli_failure(arguments, capsys, "already exists")
    assert (target / note.path).read_text() == "Local edit"
    assert main([*arguments, "--force"]) == 0
    assert (target / note.path).read_bytes() == store.read_bytes(note.path)[0]
    safe_output(capsys)


@pytest.mark.parametrize("member", ["../escape.md", "/absolute.md", "C:/drive.md",
                                     "docs\\escape.md", "docs/../escape.md", "symlink", "tamper"])
def test_restore_rejects_invalid_zip(member, initialized, home, capsys):
    config = initialized
    _, note, _ = populate(config)
    source = home / "good.zip"
    damaged = home / "bad.zip"
    assert main(["backup", "--output", str(source)]) == 0
    with ZipFile(source) as old, ZipFile(damaged, "w") as new:
        for name in old.namelist():
            data = b"Tampered" if member == "tamper" and name == note.path.as_posix() else old.read(name)
            new.writestr(name, data)
        if member == "symlink":
            link = ZipInfo("other.md")
            link.create_system = 3
            link.external_attr = (S_IFLNK | 0o777) << 16
            new.writestr(link, "/etc/passwd")
        elif member != "tamper":
            new.writestr(member, "Unexpected")
    target = home / "restored"
    cli_failure(["restore", str(damaged), "--target", str(target)], capsys,
                "SHA-256" if member == "tamper" else "unsafe member")
    assert not target.exists()


def test_default_backup_prune_keeps_newest(initialized, home, capsys):
    config = initialized
    for _ in range(3):
        assert main(["backup"]) == 0
    directory = home / "lore-backups"
    initial = sorted(directory.glob("*.zip"))
    assert len(initial) == 3
    unrelated = directory / "unrelated.zip"
    unrelated.write_bytes(b"Unrelated")
    outside = home / "outside.zip"
    outside.write_bytes(b"Outside")
    link = directory / "lore-20000101T000000000000Z-00000000.zip"
    link.symlink_to(outside)
    unrelated_named = directory / "lore-20000101T000000000000Z-11111111.zip"
    with ZipFile(unrelated_named, "w") as archive:
        archive.writestr("photo.txt", "Unrelated archive")
    assert main(["backup", "--prune"]) == 0
    remaining = sorted(set(directory.glob("lore-*.zip")) - {link, unrelated_named})
    assert len(remaining) == 2
    assert remaining[0] == initial[-1]
    assert remaining[1] > initial[-1]
    assert link.is_symlink() and outside.read_bytes() == b"Outside"
    assert unrelated.read_bytes() == b"Unrelated"
    with ZipFile(unrelated_named) as archive:
        assert archive.read("photo.txt") == b"Unrelated archive"
    assert not directory.is_relative_to(config.data_root)
    assert not directory.is_relative_to(config.state_dir)
    safe_output(capsys)


def archive_fixture(path, files, *, manifest_files=None):
    with ZipFile(path, "w", compression=ZIP_DEFLATED) as archive:
        for name, data in files:
            archive.writestr(name, data)
        hashes = {name: sha256(data).hexdigest() for name, data in (manifest_files or files)}
        archive.writestr("manifest.json", json.dumps({
            "version": 1, "time": datetime.now(UTC).isoformat(),
            "file_count": len(hashes), "sha256": hashes,
        }))


def test_restore_rejects_duplicate_names(initialized, home, capsys):
    path = home / "duplicate.zip"
    with pytest.warns(UserWarning, match="Duplicate name"):
        archive_fixture(path, [("note.md", b"one"), ("note.md", b"two"), ("config.toml", b"")])
    cli_failure(["restore", str(path), "--dry-run"], capsys, "unsafe member")


@pytest.mark.parametrize("case", ["declared-size", "hidden-expansion", "high-ratio", "total", "count"])
def test_restore_rejects_zip_bombs(case, initialized, home, monkeypatch, capsys):
    path = home / "bomb.zip"
    config = ("config.toml", b"")
    note = ("note.md", b"A" * 16384)
    files = {
        "declared-size": [note],
        "hidden-expansion": [note],
        "high-ratio": [note],
        "total": [("one.md", b"A" * 3000), ("two.md", b"B" * 3000)],
        "count": [(f"{i}.md", b"") for i in range(5)],
    }[case]
    spoofed = case in {"hidden-expansion", "declared-size"}
    declared = [("note.md", b"A"), config]
    archive_fixture(path, [*files, config], manifest_files=declared if spoofed else None)
    if spoofed:
        with ZipFile(path) as archive:
            local = archive.getinfo("note.md").header_offset
            central = archive.start_dir
        binary = bytearray(path.read_bytes())
        assert binary[central:central + 4] == b"PK\x01\x02"
        for offset in (local + 14, central + 16):
            pack_into("<I", binary, offset, crc32(b"A"))
            pack_into("<I", binary, offset + 8, 1)
        path.write_bytes(binary)
        with ZipFile(path) as archive:
            assert archive.read("note.md") == b"A"
    if case == "count":
        monkeypatch.setattr(backup, "_MAX_FILES", 5)
        binary = bytearray(path.read_bytes())
        end = binary.rindex(b"PK\x05\x06")
        pack_into("<HH", binary, end + 8, 1, 1)
        path.write_bytes(binary)
        def reject_eager_parse(*args, **kwargs):
            pytest.fail("ZipFile ran before the member count was checked")

        monkeypatch.setattr(backup, "ZipFile", reject_eager_parse)
    monkeypatch.setattr(backup, "_MAX_FILE", 20000 if case == "declared-size" else 4096)
    monkeypatch.setattr(backup, "_MAX_TOTAL", 5000 if case == "total" else 100000)
    cli_failure(["restore", str(path), "--dry-run"], capsys,
                "size does not match" if spoofed else "limit")


@pytest.mark.parametrize("method", [ZIP_STORED, ZIP_DEFLATED])
@pytest.mark.parametrize("force_zip64", [False, True])
def test_restore_streams_valid_large_members(initialized, home, capsys, method, force_zip64):
    class Nonseekable(io.BytesIO):
        def seek(self, *args):
            raise OSError("not seekable")

    note = b"Example note\n" * backup._CHUNK
    contents = [("note.md", note), ("config.toml", b"")]
    output = Nonseekable()
    with ZipFile(output, "w", compression=method) as archive:
        for name, data in contents:
            with archive.open(name, "w", force_zip64=force_zip64) as member:
                member.write(data)
        archive.writestr("manifest.json", json.dumps({
            "version": 1, "time": datetime.now(UTC).isoformat(), "file_count": len(contents),
            "sha256": {name: sha256(data).hexdigest() for name, data in contents},
        }))
    path = home / "streamed.zip"
    path.write_bytes(output.getvalue())
    assert main(["restore", str(path), "--dry-run"]) == 0
    safe_output(capsys)


@pytest.mark.parametrize("setting", ["search = 1", "server = []", "backup = true", 'projects = ["x"]'])
def test_backup_and_restore_reject_malformed_tables(setting, initialized, home, capsys):
    bad = home / "bad.zip"
    archive_fixture(bad, [("config.toml", setting.encode()), ("note.md", b"note")])
    target = home / "restored"
    cli_failure(["restore", str(bad), "--target", str(target)], capsys, "table")
    assert not target.exists()
    # The panel passes its already-loaded configuration to the backup writer.
    initialized.config_path.write_text(setting)
    with pytest.raises(ValueError, match="table"):
        backup.create_backup(initialized)
    cli_failure(["backup"], capsys, "table")


@pytest.mark.parametrize("mode", [0o755, 0o750])
def test_doctor_rejects_state_access(mode, initialized, monkeypatch, capsys):
    initialized.state_dir.chmod(mode)
    monkeypatch.setattr(systemd, "health", lambda _: None)
    assert main(["doctor"]) == 1
    output = safe_output(capsys).out
    assert "FAIL state_dir:" in output
    assert "chmod 700" in output


def test_restore_blocks_existing_symlink_even_with_force(initialized, home, capsys):
    store, note, _ = populate(initialized)
    source = home / "original.zip"
    assert main(["backup", "--output", str(source)]) == 0
    outside = home / "outside"
    outside.write_text("Outside")
    path = store.root / note.path
    path.unlink()
    path.symlink_to(outside)
    cli_failure(["restore", str(source), "--force"], capsys, "Symlinks")
    assert outside.read_text() == "Outside"


def diagnostic_snapshot(root):
    return {
        path: (path.stat().st_mtime_ns, path.read_bytes() if path.is_file() else None)
        for path in root.rglob("*")
    }


def doctor_json(capsys):
    code = main(["doctor", "--json"])
    output = safe_output(capsys)
    assert not output.err
    data = json.loads(output.out)
    assert set(data) == {"ok", "checks"}
    assert all(set(item) == {"name", "status", "message", "hint"} for item in data["checks"])
    assert all(item["status"] == "OK" or item["hint"] for item in data["checks"])
    return code, {item["name"]: item["status"] for item in data["checks"]}


def test_doctor_empty_is_read_only(home, monkeypatch, capsys):
    monkeypatch.setattr(systemd, "health", lambda _: None)
    monkeypatch.setattr(systemd, "linger_status", lambda: ("off", "Run loginctl enable-linger test."))
    snapshots = diagnostic_snapshot(home)
    code, states = doctor_json(capsys)
    assert code == 1
    assert states["config"] == states["totp"] == states["firewall"] == "WARN"
    assert states["data_root"] == states["state_dir"] == states["token"] == "FAIL"
    assert diagnostic_snapshot(home) == snapshots
    assert main(["doctor"]) == 1
    assert "loginctl enable-linger test" in safe_output(capsys).out


def test_doctor_healthy_and_broken(initialized, home, monkeypatch, capsys):
    config = initialized
    store, _, _ = populate(config)
    assert Index(store, config.state_dir).rebuild() == 1
    assert main(["backup"]) == 0
    safe_output(capsys)
    monkeypatch.setattr(systemd, "health", lambda _: ("active", "ready"))
    monkeypatch.setattr(systemd, "service_state", lambda: {"ActiveState": "active"})
    monkeypatch.setattr(systemd, "linger_status", lambda: ("on", ""))
    monkeypatch.setattr(diagnostics, "_firewall", lambda: "active")
    monkeypatch.setattr(diagnostics, "command", lambda *_: (0, [f"codex: installed {TOKEN}"]))
    snapshot = diagnostic_snapshot(home)
    code, states = doctor_json(capsys)
    assert code == 0 and set(states.values()) == {"OK"}
    assert diagnostic_snapshot(home) == snapshot

    # Keep most checks working even when some parts of the installation drift.
    store.create("Missing from index")
    store.root.chmod(0o777)
    config.state_dir.chmod(0o777)
    (config.state_dir / "mcp.token").chmod(0o644)
    (config.state_dir / "panel-auth.sqlite3").chmod(0o644)
    (config.state_dir / "last-backup").write_text((datetime.now(UTC) - timedelta(days=3)).isoformat())
    config.config_path.write_text(
        BASE_CONFIG + f'host = "0.0.0.0"\ntoken = "{TOKEN}"\n[search]\nmode = "local"\n'
    )
    monkeypatch.setattr(diagnostics.sys, "version_info", (3, 12, 0))
    monkeypatch.setattr(diagnostics, "load_extension", lambda _: (_ for _ in ()).throw(OSError(SECRET)))
    monkeypatch.setattr(diagnostics, "_free_space", lambda *_: 1)
    monkeypatch.setattr(diagnostics, "_firewall", lambda: "inactive")
    monkeypatch.setattr(systemd, "health", lambda _: ("stopped", "failed"))
    monkeypatch.setattr(systemd, "service_state", lambda: {"ActiveState": "failed"})
    monkeypatch.setattr(systemd, "linger_status", lambda: ("off", "Run loginctl enable-linger test."))
    monkeypatch.setattr(diagnostics, "command", lambda *_: (0, [f"codex: drifted ({SECRET})"]))
    code, states = doctor_json(capsys)
    assert code == 1
    assert {name for name, status in states.items() if status == "FAIL"} == {
        "python", "config", "sqlite_vec", "data_root", "state_dir", "token", "totp",
        "index", "disk", "panel", "watcher", "agents", "systemd",
    }
    assert {name for name, status in states.items() if status == "WARN"} == {
        "fastembed", "backup", "bind", "firewall", "linger",
    }
    assert main(["doctor"]) == 1
    assert "WARN bind:" in safe_output(capsys).out


def test_doctor_mcp_and_sqlite_errors(initialized, monkeypatch, capsys):
    def broken(*args, **kwargs):
        raise sqlite3.OperationalError(SECRET)

    monkeypatch.setattr(sqlite3, "connect", broken)
    monkeypatch.setattr(systemd, "health", broken)
    code, states = doctor_json(capsys)
    assert code == 1
    assert states["sqlite"] == states["mcp"] == "FAIL"


@pytest.mark.parametrize("content", [f"[[{TOKEN}\n", f'[server]\nport = "{SECRET}"\n',
                                      f'[[projects]]\nname = "example"\npaths = []\n{TOKEN} = 1'])
def test_doctor_config_parse_types_and_nested_unknown(initialized, monkeypatch, capsys, content):
    initialized.config_path.write_text(content)
    monkeypatch.setattr(systemd, "health", lambda _: None)
    code, states = doctor_json(capsys)
    assert code == 1
    assert states["config"] == "FAIL"


@pytest.fixture
def fake_manager(home, tmp_path, monkeypatch):
    binaries = Path(os.environ["PATH"])
    calls = tmp_path / "manager calls"
    monkeypatch.setenv("CALLS", str(calls))
    monkeypatch.setenv("FAKE_JOURNAL", f"Lore started\n{TOKEN} {SECRET}\n")
    scripts = {
        "systemctl": """
printf '%s\n' "$*" >> "$CALLS"
if [ "$2" = "${FAIL_SYSTEMCTL:-}" ]; then
    printf '%s\n' "$FAKE_JOURNAL" >&2
    exit 2
fi
if [ "$2" = show ]; then
    printf '%s\n' 'ActiveState=active' 'ActiveEnterTimestampMonotonic=1000000'
fi
if [ "$2" = is-active ]; then
    exit "${FAKE_ACTIVE_EXIT:-3}"
fi
""",
        "journalctl": """
printf '%s\n' "$*" >> "$CALLS"
printf '%s' "$FAKE_JOURNAL"
exit "${FAIL_JOURNAL:-0}"
""",
        "loginctl": 'printf "%s\n" "unexpected loginctl call" >> "$CALLS"; exit 7',
        "sudo": 'printf "%s\n" "unexpected sudo call" >> "$CALLS"; exit 7',
    }
    for name, script in scripts.items():
        path = binaries / name
        path.write_text("#!/bin/sh\n" + script)
        path.chmod(0o700)
    monkeypatch.setattr(systemd, "linger_status", lambda: ("off", "Run loginctl enable-linger test."))
    return calls


def test_service_preview_and_lifecycle(initialized, fake_manager, monkeypatch, capsys):
    config = initialized
    python = config.data_root.parent / "virtual env/bin/python"
    monkeypatch.setattr(systemd.sys, "executable", str(python))
    monkeypatch.setattr(systemd, "health", lambda *args, **kwargs: ("active", "ready"))
    assert main(["service", "install", "--dry-run", "--with-backup"]) == 0
    output = safe_output(capsys)
    assert [line for line in output.out.splitlines() if line.startswith("ExecStart=")] == [
        f'ExecStart="{python}" -m lore.cli serve',
        f'ExecStart="{python}" -m lore.cli backup --prune',
    ]
    assert f'"{config.data_root}"' in output.out
    assert f'"{config.state_dir}"' in output.out
    assert f'"{config.model_cache_dir}"' in output.out
    assert f'Environment="LORE_CONFIG_PATH={config.config_path}"' in output.out
    assert all(line in output.out for line in (
        "NoNewPrivileges=yes", "UMask=0077",
        "Restart=on-failure", "RestartSec=3", "OnCalendar=daily", "Persistent=true",
        "StandardOutput=journal", "Type=oneshot", "-m lore.cli backup --prune",
    ))
    assert all(
        directive + "=" not in output.out
        for directive in ("PrivateUsers", "PrivateTmp", "ProtectSystem", "ProtectHome")
    )
    read_write = [line for line in output.out.splitlines() if line.startswith("ReadWritePaths=")]
    assert str(config.model_cache_dir) in read_write[0]
    assert all(f'"{Path.home() / "lore-backups"}"' in line for line in read_write)
    assert "loginctl enable-linger test" in output.err
    assert not systemd.unit_dir().exists()
    assert not fake_manager.exists()

    assert main(["service", "install", "--with-backup"]) == 0
    directory = systemd.unit_dir()
    assert sorted(p.name for p in directory.glob("*")) == [
        "lore-backup.service", "lore-backup.timer", "lore.service",
    ]
    assert main(["service", "status"]) == 0
    assert main(["service", "logs"]) == 0
    output = safe_output(capsys).out
    assert "State: active" in output and "Uptime:" in output and "Lore started" in output
    assert "[redacted] [redacted]" in output

    (directory / "another.service").write_text("Unmanaged unit")
    assert main(["service", "uninstall"]) == 0
    assert main(["service", "uninstall"]) == 0
    assert main(["service", "status"]) == 0
    assert sorted(p.name for p in directory.glob("*")) == ["another.service"]
    assert fake_manager.read_text().splitlines() == [
        "--user daemon-reload", "--user enable --now lore.service",
        "--user enable --now lore-backup.timer",
        "--user show lore.service -p ActiveState -p ActiveEnterTimestampMonotonic",
        "--user -u lore.service -n 20 --no-pager -o short-iso",
        "--user -u lore.service -n 20 --no-pager -o short-iso",
        "--user disable --now lore-backup.timer", "--user disable --now lore.service",
        "--user stop lore-backup.service", "--user daemon-reload",
    ]
    safe_output(capsys)


@pytest.mark.parametrize("status", [0, 3])
def test_service_reinstall_applies_changed_settings(status, initialized, fake_manager, monkeypatch, capsys):
    config = initialized
    monkeypatch.setattr(systemd, "health", lambda *args, **kwargs: ("active", "ready"))
    assert main(["service", "install"]) == 0
    monkeypatch.setenv("FAKE_ACTIVE_EXIT", str(status))
    unit = systemd.unit_dir() / "lore.service"
    original = unit.read_bytes()
    config.config_path.write_text(BASE_CONFIG + '[search]\nmode = "local"\n')
    assert main(["service", "install"]) == 0
    assert unit.read_bytes() != original
    calls = fake_manager.read_text().splitlines()
    assert calls[:2] == ["--user daemon-reload", "--user enable --now lore.service"]
    assert calls[2:] == [
        "--user daemon-reload", "--user is-active --quiet lore.service",
        *(["--user enable lore.service", "--user restart lore.service"] if status == 0 else
          ["--user enable --now lore.service"]),
    ]
    # An identical install still enables the service, without restarting it.
    assert main(["service", "install"]) == 0
    assert fake_manager.read_text().splitlines()[len(calls):] == [
        "--user daemon-reload", "--user enable --now lore.service",
    ]
    safe_output(capsys)


def test_service_uses_configured_backup_and_model_paths(initialized, fake_manager, monkeypatch, capsys):
    config = initialized
    config.config_path.write_text(
        BASE_CONFIG + '[search]\nmode = "basic"\ncache_dir = "model cache"\n'
        '[backup]\ndir = "daily backups"\n'
    )
    monkeypatch.setattr(systemd, "health", lambda *args, **kwargs: ("active", "ready"))
    assert main(["service", "install"]) == 0
    backup_path = config.config_path.parent / "daily backups"
    model_path = config.config_path.parent / "model cache"
    unit = (systemd.unit_dir() / "lore.service").read_text()
    paths = next(line for line in unit.splitlines() if line.startswith("ReadWritePaths="))
    assert f'"{backup_path}"' in paths and backup_path.is_dir()
    assert f'"{model_path}"' in paths and model_path.is_dir()
    assert main(["backup"]) == 0
    assert len(list(backup_path.glob("lore-*.zip"))) == 1
    safe_output(capsys)


def test_service_failure_paths(initialized, fake_manager, monkeypatch, capsys):
    monkeypatch.setenv("FAIL_SYSTEMCTL", "daemon-reload")
    cli_failure(["service", "install"], capsys, "daemon-reload failed")
    unit = systemd.unit_dir() / "lore.service"
    assert unit.exists()
    assert fake_manager.read_text().splitlines() == ["--user daemon-reload"]

    monkeypatch.setenv("FAIL_SYSTEMCTL", "enable")
    cli_failure(["service", "install"], capsys, "enable failed")
    monkeypatch.setenv("FAIL_SYSTEMCTL", "show")
    cli_failure(["service", "status"], capsys, "did not report the service state")
    monkeypatch.setenv("FAIL_SYSTEMCTL", "disable")
    cli_failure(["service", "uninstall"], capsys, "disable failed")
    assert unit.exists()
    monkeypatch.delenv("FAIL_SYSTEMCTL")
    monkeypatch.setenv("FAIL_JOURNAL", "1")
    cli_failure(["service", "logs"], capsys, "could not read the Lore user journal")

    checks = []
    monkeypatch.setattr(systemd, "health", lambda *args, **kwargs: checks.append(kwargs))
    ticks = iter(range(20))
    monkeypatch.setattr(systemd, "monotonic", lambda: next(ticks))
    monkeypatch.setattr(systemd, "sleep", lambda seconds: None)
    cli_failure(["service", "install"], capsys, "within 10 seconds")
    assert checks and all(0 < call["timeout"] <= 0.5 for call in checks)
    assert main(["service", "uninstall"]) == 0
    assert not unit.exists()
    safe_output(capsys)


def test_service_leaves_unmanaged_unit_and_symlink(initialized, fake_manager, capsys):
    directory = systemd.unit_dir()
    directory.mkdir(parents=True)
    managed_name = directory / "lore.service"
    unmanaged = directory / "custom.service"
    unmanaged.write_text("# Custom\n")
    managed_name.symlink_to(unmanaged)
    cli_failure(["service", "install"], capsys, "unmanaged")
    assert main(["service", "uninstall"]) == 0
    assert unmanaged.read_text() == "# Custom\n" and managed_name.is_symlink()
    assert not fake_manager.exists()


def test_journal_formatter_omits_messages_and_tracebacks():
    try:
        raise ValueError(SECRET)
    except ValueError:
        import sys

        record = logging.LogRecord(
            "lore.server", logging.ERROR, __file__, 1, TOKEN, (), sys.exc_info(), "serve",
        )
    assert _JournalFormatter().format(record) == "ERROR lore.server serve:1"


def test_doctor_offline_model_uses_cached_path_only(initialized, monkeypatch, capsys):
    cache = initialized.model_cache_dir
    model_name = embeddings.MODEL
    description = {
        "model": model_name, "sources": {"hf": "Test/Model"}, "model_file": "model.onnx",
    }
    import fastembed

    monkeypatch.setattr(fastembed.TextEmbedding, "list_supported_models", lambda: [description])
    cache.mkdir()
    assert not embeddings.probe_cached_model(cache)
    model = cache / "models--test--model/snapshots/revision"
    model.mkdir(parents=True)
    (model / "model.onnx").write_bytes(b"offline model fixture")

    def model_init(cache_path, *, cached_model):
        assert cache_path == cache and cached_model == model
        return SimpleNamespace(dimension=1, embed=lambda _: [b"data"])

    monkeypatch.setattr(embeddings, "FastEmbedder", model_init)

    def offline_probe(*args, timeout):
        assert "probe_cached_model" in args[-2]
        return SimpleNamespace(returncode=int(not embeddings.probe_cached_model(Path(args[-1]))))

    monkeypatch.setattr(systemd, "run", offline_probe)
    monkeypatch.setattr(diagnostics, "_firewall", lambda: "unknown")
    monkeypatch.setattr(systemd, "health", lambda _: None)
    initialized.config_path.write_text(BASE_CONFIG)
    assert doctor_json(capsys)[1]["fastembed"] == "OK"


@pytest.mark.parametrize("stdout,code,status", [
    ("Status: active\n", 0, "active"), ("Status: inactive\n", 0, "inactive"),
    ("Status: inactive\n", 1, "unknown"),
])
def test_firewall_read_only(stdout, code, status, monkeypatch):
    def run(*args, **kwargs):
        assert args == ("ufw", "status")
        return SimpleNamespace(stdout=stdout, stderr="", returncode=code)

    monkeypatch.setattr(systemd, "run", run)
    assert diagnostics._firewall() == status


@pytest.mark.parametrize("privileged, expected", [(True, "active"), (False, "root-required")])
def test_firewall_uses_c_locale_in_child_only(home, monkeypatch, privileged, expected):
    monkeypatch.setenv("LC_ALL", "tr_TR.UTF-8")
    binary = Path(os.environ["PATH"]) / "ufw"
    if privileged:
        english, localized, code = "Status: active", "Durum: etkin", 0
    else:
        english, localized, code = "ERROR: You need to be root", "HATA: Yetki gerekiyor", 1
    binary.write_text(
        f'#!/bin/sh\nif [ "$LC_ALL" = C ]; then\nprintf "%s\\n" "{english}"\n'
        f'else\nprintf "%s\\n" "{localized}"\nfi\nexit {code}\n'
    )
    binary.chmod(0o700)
    assert diagnostics._firewall() == expected
    assert os.environ["LC_ALL"] == "tr_TR.UTF-8"


def test_doctor_firewall_root_required_is_informational(initialized, monkeypatch, capsys):
    run = systemd.run

    def root_required(*args, **kwargs):
        if args == ("ufw", "status"):
            return SimpleNamespace(
                returncode=1, stdout="", stderr="ERROR: You need to be root to run this script",
            )
        return run(*args, **kwargs)

    monkeypatch.setattr(systemd, "run", root_required)
    main(["doctor", "--json"])
    checks = json.loads(safe_output(capsys).out)["checks"]
    firewall = next(check for check in checks if check["name"] == "firewall")
    assert firewall["status"] == "INFO" and "requires root" in firewall["message"]
    assert "sudo ufw status" in firewall["hint"]


def test_ip_authority_and_authenticated_panel_backup(initialized, capsys):
    config = initialized
    config.config_path.write_text(
        BASE_CONFIG + 'host = "192.0.2.20"\nport = 8765\n'
        'allowed_hosts = ["192.0.2.20", "192.0.2.20:8765"]\n[search]\nmode = "basic"\n'
    )
    config = load_config()
    _, note, _ = populate(config)
    app = create_app(config)
    origin = "http://192.0.2.20:8765"

    def csrf(response):
        return re.search(r'name="csrf"[^>]* value="([^"]+)"', response.text)[1]

    with TestClient(app, base_url=origin, follow_redirects=False) as client:
        health = client.get("/health")
        assert health.headers["X-Lore-Watcher"] == "active"
        assert health.headers["X-Lore-Reconcile"] == "ready"
        assert client.post("/sistem/yedek", headers={"Origin": origin}).status_code == 303
        assert client.post(
            "/giris", headers={"Origin": origin},
            data={"csrf": csrf(client.get("/giris")), "code": totp_code(SECRET, int(time()) // 30)},
        ).status_code == 303
        system = client.get("/sistem")
        assert "Yedek al" in system.text and "Henüz alınmadı" in system.text
        assert "Son yedek" in system.text
        assert client.post("/sistem/yedek", headers={"Origin": origin}).status_code == 403
        assert client.post(
            "/sistem/yedek", headers={"Origin": ORIGIN}, data={"csrf": csrf(system)},
        ).status_code == 403
        response = client.post(
            "/sistem/yedek", headers={"Origin": origin}, data={"csrf": csrf(system)},
        )
        assert response.status_code == 200
        assert response.headers["content-type"] == "application/zip"
        with ZipFile(io.BytesIO(response.content)) as archive:
            assert note.path.as_posix() in archive.namelist()
            assert all(
                secret.encode() not in archive.read(name)
                for name in archive.namelist() for secret in (TOKEN, SECRET, SESSION)
            )
        assert "Henüz alınmadı" not in client.get("/sistem").text
    safe_output(capsys)
