"""Tests for lore update using fake HTTP sources and fake subprocess runners."""

from __future__ import annotations

import io
import json
import stat
import subprocess
import urllib.request
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace

import pytest

from lore import update
from lore.cli import main
from lore.config import Config


def _release_payload(
    version: str,
    *,
    wheel_name: str | None = None,
    wheel_url: str | None = None,
    sums_url: str | None = None,
    extra_assets: list[dict] | None = None,
    wheel_size: int = 128,
) -> bytes:
    tag = f"v{version}"
    name = wheel_name or f"lore_memory-{version}-py3-none-any.whl"
    assets = [
        {
            "name": name,
            "browser_download_url": wheel_url
            or f"https://github.com/meteciftci/lore/releases/download/{tag}/{name}",
            "size": wheel_size,
        },
        {
            "name": "SHA256SUMS",
            "browser_download_url": sums_url
            or f"https://github.com/meteciftci/lore/releases/download/{tag}/SHA256SUMS",
            "size": 128,
        },
    ]
    if extra_assets:
        assets.extend(extra_assets)
    return json.dumps({"tag_name": tag, "assets": assets}).encode("utf-8")


class FakeReleaseSource:
    """In-memory GitHub Releases source for tests (no real network)."""

    def __init__(self, releases: dict[str, bytes], latest: str):
        self.wheels = releases
        self.latest = latest
        self.requests: list[str] = []
        self.corrupt_checksums: set[str] = set()
        self.offline = False

    def _entry(self, version: str) -> tuple[bytes, bytes, bytes]:
        wheel_bytes = self.wheels[version]
        wheel_name = f"lore_memory-{version}-py3-none-any.whl"
        digest = sha256(wheel_bytes).hexdigest()
        if version in self.corrupt_checksums:
            digest = "0" * 64
        sums_bytes = f"{digest}  {wheel_name}\n".encode()
        meta_bytes = _release_payload(version, wheel_size=len(wheel_bytes))
        return meta_bytes, sums_bytes, wheel_bytes

    def fetch(self, url: str, *, max_bytes: int, accept: str | None = None) -> bytes:
        if self.offline:
            raise AssertionError(f"Unexpected network request after offline: {url}")
        update._require_https(url)
        self.requests.append(url)
        if url == f"{update.RELEASES_API}/latest":
            data = self._entry(self.latest)[0]
        elif url.startswith(f"{update.RELEASES_API}/tags/v"):
            version = url.rsplit("/tags/v", 1)[1]
            if version not in self.wheels:
                raise update.UpdateError(f"Release resource not found at {url}.")
            data = self._entry(version)[0]
        else:
            for version in self.wheels:
                tag = f"v{version}"
                wheel_name = f"lore_memory-{version}-py3-none-any.whl"
                base = f"https://github.com/meteciftci/lore/releases/download/{tag}"
                if url == f"{base}/SHA256SUMS":
                    data = self._entry(version)[1]
                    break
                if url == f"{base}/{wheel_name}":
                    data = self._entry(version)[2]
                    break
            else:
                raise update.UpdateError(f"Release resource not found at {url}.")
        if len(data) > max_bytes:
            raise update.UpdateError(f"Download exceeds size limit ({max_bytes} bytes).")
        return data


@pytest.fixture
def config(tmp_path: Path) -> Config:
    data_root = tmp_path / "vault"
    data_root.mkdir()
    (data_root / "note.md").write_text("---\ntitle: Demo\ntype: note\n---\nHello\n")
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    backup_dir = tmp_path / "backups"
    cfg_path = tmp_path / "config.toml"
    cfg_path.write_text('search.mode = "basic"\n')
    return Config(
        data_root=data_root,
        state_dir=state_dir,
        config_path=cfg_path,
        backup_dir=backup_dir,
        search_mode="basic",
    )


class _FakeResponse:
    def __init__(
        self,
        url: str,
        body: bytes,
        *,
        headers: dict[str, str] | None = None,
        forbid_read: bool = False,
    ):
        self._url = url
        self._stream = io.BytesIO(body)
        self.headers = headers or {}
        self._forbid_read = forbid_read

    def geturl(self) -> str:
        return self._url

    def read(self, size: int = -1) -> bytes:
        if self._forbid_read:
            raise AssertionError("Body read should not occur when Content-Length exceeds limit.")
        return self._stream.read(size)

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False


def test_http_get_rejects_non_https_and_redirects_and_oversized():
    with pytest.raises(update.UpdateError, match="non-HTTPS"):
        update.http_get("http://example.test/release", max_bytes=1024)

    redirect_handler = update._StrictHttpsRedirectHandler()
    req = urllib.request.Request("https://api.github.com/repos/meteciftci/lore/releases/latest")
    with pytest.raises(update.UpdateError, match="non-HTTPS redirect"):
        redirect_handler.redirect_request(
            req, None, 302, "Found", {}, "http://insecure.example.test/wheel.whl"
        )

    class HeaderLimitOpener:
        def open(self, request, timeout=None):
            return _FakeResponse(
                request.full_url,
                b"abc",
                headers={"Content-Length": "999999"},
                forbid_read=True,
            )

    with pytest.raises(update.UpdateError, match="size limit"):
        update.http_get(
            "https://example.test/file", max_bytes=100, opener=HeaderLimitOpener()
        )

    class InvalidHeaderOpener:
        def open(self, request, timeout=None):
            return _FakeResponse(
                request.full_url,
                b"ok",
                headers={"Content-Length": "not-a-number"},
            )

    assert (
        update.http_get("https://example.test/file", max_bytes=100, opener=InvalidHeaderOpener())
        == b"ok"
    )

    class StreamLimitOpener:
        def open(self, request, timeout=None):
            return _FakeResponse(request.full_url, b"x" * 200)

    with pytest.raises(update.UpdateError, match="size limit"):
        update.http_get(
            "https://example.test/file", max_bytes=100, opener=StreamLimitOpener()
        )


def test_fetch_release_rejects_unexpected_asset_names_and_non_https():
    def bad_wheel_fetch(url, *, max_bytes, accept=None):
        return _release_payload("0.2.0", wheel_name="other_pkg-0.2.0-py3-none-any.whl")

    with pytest.raises(update.UpdateError, match="Unexpected wheel asset"):
        update.fetch_release("0.2.0", fetch=bad_wheel_fetch)

    def traversal_fetch(url, *, max_bytes, accept=None):
        return _release_payload("0.2.0", wheel_name="../evil.whl")

    with pytest.raises(update.UpdateError, match="Unexpected release asset name"):
        update.fetch_release("0.2.0", fetch=traversal_fetch)

    def http_asset_fetch(url, *, max_bytes, accept=None):
        return _release_payload(
            "0.2.0",
            wheel_url="http://example.test/lore_memory-0.2.0-py3-none-any.whl",
        )

    with pytest.raises(update.UpdateError, match="non-HTTPS"):
        update.fetch_release("0.2.0", fetch=http_asset_fetch)


def test_check_only_reports_without_modifying_anything(config: Config, capsys):
    source = FakeReleaseSource({"0.2.0": b"wheel-0.2.0"}, latest="0.2.0")
    called = []

    rc = update.run_update(
        config,
        check_only=True,
        current_version="0.1.3",
        fetch=source.fetch,
        runner=lambda *a, **kw: called.append(a),
        uv_tool_check=lambda: False,
        backup_fn=lambda _cfg: called.append("backup"),
    )
    assert rc == 0
    assert "0.1.3 -> 0.2.0" in capsys.readouterr().out
    assert called == []


def test_refuses_non_uv_tool_install(config: Config):
    source = FakeReleaseSource({"0.2.0": b"wheel-0.2.0"}, latest="0.2.0")
    with pytest.raises(update.UpdateError) as exc:
        update.run_update(
            config,
            yes=True,
            current_version="0.1.3",
            fetch=source.fetch,
            uv_tool_check=lambda: False,
        )
    message = str(exc.value)
    assert "source checkout" in message
    assert "git pull" in message
    assert "uv tool install" in message
    assert source.requests == []


def test_detect_uv_tool_dir_distinguishes_release_and_directory_installs(tmp_path: Path):
    # 1. Source checkout is refused.
    checkout = tmp_path / "repo"
    (checkout / "src" / "lore").mkdir(parents=True)
    (checkout / "pyproject.toml").write_text('[project]\nname = "lore-memory"\n')
    pkg_file = checkout / "src" / "lore" / "__init__.py"
    pkg_file.write_text('__version__ = "0.2.0"\n')
    assert update.detect_uv_tool_dir(package_file=pkg_file, prefix=tmp_path / "venv") is None

    # 2. Wheel install in a custom UV_TOOL_DIR returns its parent directory.
    custom_tools = tmp_path / "custom-uv-tools"
    tool_prefix = custom_tools / "lore-memory"
    site_pkg = tool_prefix / "lib" / "python3.13" / "site-packages"
    (site_pkg / "lore").mkdir(parents=True)
    installed_pkg = site_pkg / "lore" / "__init__.py"
    installed_pkg.write_text('__version__ = "0.2.0"\n')
    (tool_prefix / "uv-receipt.toml").write_text(
        '[tool]\nrequirements = [{ name = "lore-memory", '
        'path = "/home/alice/.local/share/lore/wheels/lore_memory-0.2.0-py3-none-any.whl" }]\n'
    )
    assert update.detect_uv_tool_dir(package_file=installed_pkg, prefix=tool_prefix) == custom_tools

    # 3. `uv tool install .` detected via uv-receipt.toml directory path is refused.
    (tool_prefix / "uv-receipt.toml").write_text(
        '[tool]\nrequirements = [{ name = "lore-memory", path = "/home/alice/lore" }]\n'
    )
    assert update.detect_uv_tool_dir(package_file=installed_pkg, prefix=tool_prefix) is None

    # 4. `uv tool install .` detected via PEP 610 direct_url.json dir_info is refused.
    (tool_prefix / "uv-receipt.toml").write_text("[tool]\n")
    dist_info = site_pkg / "lore_memory-0.2.0.dist-info"
    dist_info.mkdir()
    (dist_info / "direct_url.json").write_text(
        json.dumps({"url": "file:///home/alice/lore", "dir_info": {"editable": False}})
    )
    assert update.detect_uv_tool_dir(package_file=installed_pkg, prefix=tool_prefix) is None


def test_refuses_checksum_mismatch_before_backup_or_install(config: Config):
    source = FakeReleaseSource({"0.2.0": b"wheel-0.2.0"}, latest="0.2.0")
    source.corrupt_checksums.add("0.2.0")
    ran = []

    with pytest.raises(update.UpdateError, match="SHA-256 checksum mismatch"):
        update.run_update(
            config,
            yes=True,
            current_version="0.1.3",
            fetch=source.fetch,
            uv_bin="/fake/uv",
            uv_tool_check=lambda: True,
            backup_fn=lambda _cfg: ran.append("backup"),
            runner=lambda *a, **kw: ran.append(a),
        )
    assert ran == []


def test_refuses_downgrade_without_version_flag(config: Config):
    source = FakeReleaseSource({"0.1.3": b"wheel-0.1.3"}, latest="0.1.3")
    with pytest.raises(update.UpdateError, match="Refusing to downgrade"):
        update.run_update(
            config,
            yes=True,
            current_version="0.2.0",
            fetch=source.fetch,
            uv_bin="/fake/uv",
            uv_tool_check=lambda: True,
        )


def test_allows_downgrade_with_explicit_version_and_respects_cancel(config: Config, capsys):
    source = FakeReleaseSource(
        {"0.1.3": b"wheel-0.1.3", "0.2.0": b"wheel-0.2.0"}, latest="0.2.0"
    )
    commands: list[list[str]] = []

    rc = update.run_update(
        config,
        target_version="0.1.3",
        yes=False,
        current_version="0.2.0",
        fetch=source.fetch,
        uv_bin="/fake/uv",
        uv_tool_check=lambda: True,
        confirm=lambda _prompt: False,
        runner=lambda cmd, **_kw: commands.append(list(cmd)),
    )
    assert rc == 1
    assert "cancelled" in capsys.readouterr().out.lower()
    assert commands == []

    rc = update.run_update(
        config,
        target_version="0.1.3",
        yes=True,
        current_version="0.2.0",
        fetch=source.fetch,
        uv_bin="/fake/uv",
        lore_bin="/fake/lore",
        uv_tool_check=lambda: True,
        systemd_check=lambda: (False, False, False),
        runner=lambda cmd, **_kw: (
            commands.append(list(cmd)) or subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        ),
    )
    assert rc == 0
    assert commands[0][-1].endswith("lore_memory-0.1.3-py3-none-any.whl")


def test_full_update_caches_wheels_passes_uv_tool_dir_and_never_auto_runs_agents_install(
    config: Config, tmp_path: Path, capsys
):
    source = FakeReleaseSource(
        {"0.1.3": b"wheel-0.1.3", "0.2.0": b"wheel-0.2.0"}, latest="0.2.0"
    )
    custom_tool_dir = tmp_path / "custom-tools"
    commands: list[tuple[list[str], dict | None]] = []

    def fake_runner(cmd, **kwargs):
        commands.append((list(cmd), kwargs.get("env")))
        if cmd[-2:] == ["agents", "status"]:
            return subprocess.CompletedProcess(
                cmd,
                0,
                stdout=(
                    "claude: installed (mcp=installed, hook=installed, instructions=installed)\n"
                    "codex: drifted (helper=installed, mcp=installed, hook=drifted, "
                    "instructions=installed)\n"
                    "agy: missing (mcp=missing, hook=missing, instructions=missing)\n"
                ),
                stderr="",
            )
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    rc = update.run_update(
        config,
        yes=True,
        current_version="0.1.3",
        fetch=source.fetch,
        runner=fake_runner,
        uv_bin="/fake/uv",
        lore_bin="/fake/lore",
        uv_tool_dir_check=lambda: custom_tool_dir,
        systemd_check=lambda: (True, True, True),
        health_check=lambda _cfg, timeout=0.5: "0.2.0",
        health_timeout=1.0,
    )
    assert rc == 0
    out = capsys.readouterr().out
    assert "Backup created:" in out
    assert "Updated Lore from 0.1.3 to 0.2.0." in out
    assert "Agent integration drift detected for: codex." in out
    assert "lore agents install" in out

    # Wheels cached persistently in <state_dir>/wheels (mode 0700).
    wheels_dir = config.state_dir / "wheels"
    assert stat.S_IMODE(wheels_dir.stat().st_mode) == 0o700
    assert (wheels_dir / "lore_memory-0.1.3-py3-none-any.whl").read_bytes() == b"wheel-0.1.3"
    assert (wheels_dir / "lore_memory-0.2.0-py3-none-any.whl").read_bytes() == b"wheel-0.2.0"

    # UV_TOOL_DIR was passed to uv tool install.
    uv_cmd, uv_env = commands[0]
    assert uv_cmd[:8] == ["/fake/uv", "tool", "install", "--force",
                          "--python-preference", "only-managed", "--python", "3.13"]
    assert Path(uv_cmd[8]) == wheels_dir / "lore_memory-0.2.0-py3-none-any.whl"
    assert uv_env is not None and uv_env["UV_TOOL_DIR"] == str(custom_tool_dir)

    assert commands[1][0] == ["/fake/lore", "service", "install", "--with-backup"]
    assert commands[2][0] == ["systemctl", "--user", "restart", "lore.service"]
    assert commands[3][0] == ["/fake/lore", "tools", "timer", "install"]
    assert commands[4][0] == ["/fake/lore", "agents", "status"]
    # Must NEVER auto-run `lore agents install`.
    assert len(commands) == 5


def test_missing_rollback_wheel_requires_flag(config: Config, capsys):
    # Only 0.2.0 exists in releases; current 0.1.3 is not cached and not downloadable.
    source = FakeReleaseSource({"0.2.0": b"wheel-0.2.0"}, latest="0.2.0")
    ran = []

    with pytest.raises(update.UpdateError, match="--yes-without-rollback"):
        update.run_update(
            config,
            yes=True,
            current_version="0.1.3",
            fetch=source.fetch,
            uv_bin="/fake/uv",
            uv_tool_check=lambda: True,
            backup_fn=lambda _cfg: ran.append("backup"),
            runner=lambda cmd, **_kw: ran.append(cmd),
        )
    assert ran == []

    # With --yes-without-rollback, it warns and proceeds.
    rc = update.run_update(
        config,
        yes_without_rollback=True,
        current_version="0.1.3",
        fetch=source.fetch,
        uv_bin="/fake/uv",
        lore_bin="/fake/lore",
        uv_tool_check=lambda: True,
        systemd_check=lambda: (False, False, False),
        runner=lambda cmd, **_kw: (
            ran.append(list(cmd)) or subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        ),
    )
    assert rc == 0
    assert "automatic rollback will be unavailable" in capsys.readouterr().err
    assert ran[0][:3] == ["/fake/uv", "tool", "install"]


def test_rollback_uses_cached_wheel_offline_on_health_failure(config: Config, capsys):
    source = FakeReleaseSource(
        {"0.1.3": b"wheel-0.1.3", "0.2.0": b"wheel-0.2.0"},
        latest="0.2.0",
    )
    installed_versions: list[str] = []
    current_health = {"version": "0.1.3"}

    def fake_runner(cmd, **_kwargs):
        if cmd[:3] == ["/fake/uv", "tool", "install"]:
            # Cut off network once install begins to prove rollback uses cached wheel only.
            source.offline = True
            wheel_name = Path(cmd[-1]).name
            ver = wheel_name.split("-")[1]
            installed_versions.append(ver)
            current_health["version"] = "0.1.3" if ver == "0.1.3" else "0.1.3-broken"
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    rc = update.run_update(
        config,
        yes=True,
        current_version="0.1.3",
        fetch=source.fetch,
        runner=fake_runner,
        uv_bin="/fake/uv",
        lore_bin="/fake/lore",
        uv_tool_check=lambda: True,
        systemd_check=lambda: (True, False, False),
        health_check=lambda _cfg, timeout=0.5: current_health["version"],
        health_timeout=0.05,
    )
    assert rc == 1
    assert installed_versions == ["0.2.0", "0.1.3"]
    err = capsys.readouterr().err
    assert "Update failed:" in err
    assert "Rolled back to Lore 0.1.3 from cached wheel." in err
    assert "pre-update backup" in err


def test_uv_timeout_and_systemctl_oserror_trigger_rollback_without_traceback(
    config: Config, capsys
):
    source = FakeReleaseSource(
        {"0.1.3": b"wheel-0.1.3", "0.2.0": b"wheel-0.2.0"},
        latest="0.2.0",
    )
    installed_versions: list[str] = []

    def timeout_on_new_uv(cmd, **_kwargs):
        if cmd[:3] == ["/fake/uv", "tool", "install"]:
            ver = Path(cmd[-1]).name.split("-")[1]
            installed_versions.append(ver)
            if ver == "0.2.0":
                raise subprocess.TimeoutExpired(cmd, 300)
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    rc = update.run_update(
        config,
        yes=True,
        current_version="0.1.3",
        fetch=source.fetch,
        runner=timeout_on_new_uv,
        uv_bin="/fake/uv",
        lore_bin="/fake/lore",
        uv_tool_check=lambda: True,
        systemd_check=lambda: (True, False, False),
        health_check=lambda _cfg, timeout=0.5: "0.1.3",
        health_timeout=0.1,
    )
    assert rc == 1
    assert installed_versions == ["0.2.0", "0.1.3"]
    assert "Rolled back to Lore 0.1.3" in capsys.readouterr().err

    # Also verify OSError on systemctl restart triggers rollback cleanly.
    installed_versions.clear()
    restart_calls = {"count": 0}

    def oserror_on_first_restart(cmd, **_kwargs):
        if cmd[:3] == ["/fake/uv", "tool", "install"]:
            installed_versions.append(Path(cmd[-1]).name.split("-")[1])
        if cmd[:3] == ["systemctl", "--user", "restart"]:
            restart_calls["count"] += 1
            if restart_calls["count"] == 1:
                raise OSError("systemctl missing")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    rc = update.run_update(
        config,
        yes=True,
        current_version="0.1.3",
        fetch=source.fetch,
        runner=oserror_on_first_restart,
        uv_bin="/fake/uv",
        lore_bin="/fake/lore",
        uv_tool_check=lambda: True,
        systemd_check=lambda: (True, False, False),
        health_check=lambda _cfg, timeout=0.5: "0.1.3",
        health_timeout=0.1,
    )
    assert rc == 1
    assert installed_versions == ["0.2.0", "0.1.3"]
    assert "Rolled back to Lore 0.1.3" in capsys.readouterr().err


def test_cli_wires_update_flags(monkeypatch, config: Config):
    captured = SimpleNamespace(calls=[])

    def fake_run_update(cfg, **kwargs):
        captured.calls.append(kwargs)
        return 0

    monkeypatch.setattr("lore.cli.load_config", lambda: config)
    monkeypatch.setattr("lore.update.run_update", fake_run_update)

    assert main(["update", "--check"]) == 0
    assert main(["update", "--version", "0.2.0", "--yes"]) == 0
    assert main(["update", "--yes-without-rollback"]) == 0
    assert captured.calls == [
        {
            "check_only": True,
            "target_version": None,
            "yes": False,
            "yes_without_rollback": False,
        },
        {
            "check_only": False,
            "target_version": "0.2.0",
            "yes": True,
            "yes_without_rollback": False,
        },
        {
            "check_only": False,
            "target_version": None,
            "yes": False,
            "yes_without_rollback": True,
        },
    ]
