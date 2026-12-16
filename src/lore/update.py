"""Check for and install verified Lore releases from GitHub Releases."""

from __future__ import annotations

import hmac
import http.client
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import tomllib
import urllib.error
import urllib.request
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from time import monotonic, sleep
from urllib.parse import urlsplit

import lore
from lore.backup import create_backup
from lore.config import Config
from lore.systemd import (
    _MARKER,
    _SERVICE,
    _TIMER,
    _TOOLS_MARKER,
    _TOOLS_TIMER,
    _owned,
    local_host,
    unit_dir,
)

REPO = "meteciftci/lore"
PACKAGE_NAME = "lore_memory"
RELEASES_API = f"https://api.github.com/repos/{REPO}/releases"
UV_INSTALL_DOCS = "https://docs.astral.sh/uv/getting-started/installation/"
RELEASES_PAGE = f"https://github.com/{REPO}/releases"

MAX_JSON_BYTES = 1 * 1024 * 1024
MAX_CHECKSUMS_BYTES = 256 * 1024
MAX_WHEEL_BYTES = 50 * 1024 * 1024
HTTP_TIMEOUT = 30
HEALTH_TIMEOUT = 10
UV_TIMEOUT = 300
MAX_REDIRECTS = 5
_CHUNK = 64 * 1024

_VERSION_RE = re.compile(r"^(\d+)\.(\d+)\.(\d+)$")
_TAG_RE = re.compile(r"^v(\d+\.\d+\.\d+)$")
_SHA256_LINE_RE = re.compile(r"^([0-9a-fA-F]{64}) [ *](.+)$")
_AGENT_STATUS_RE = re.compile(r"^([a-z0-9_-]+):\s+(\w+)\s+\((.+)\)$")


class UpdateError(ValueError):
    """Raised when an update check, download, verification, or install fails."""


@dataclass(frozen=True)
class Release:
    version: str
    tag: str
    wheel_name: str
    wheel_url: str
    checksums_url: str


def parse_version(value: str) -> tuple[int, int, int]:
    match = _VERSION_RE.fullmatch(value.strip())
    if not match:
        raise UpdateError(f"Invalid version {value!r}; expected X.Y.Z.")
    return int(match[1]), int(match[2]), int(match[3])


def _require_https(url: str, *, context: str = "URL") -> None:
    parts = urlsplit(url)
    if parts.scheme != "https" or not parts.hostname:
        raise UpdateError(f"Refusing non-HTTPS {context}: {url}")


class _StrictHttpsRedirectHandler(urllib.request.HTTPRedirectHandler):
    def __init__(self, max_redirects: int = MAX_REDIRECTS):
        self._max_redirects = max_redirects
        self._count = 0

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        self._count += 1
        if self._count > self._max_redirects:
            raise UpdateError("Too many HTTP redirects.")
        _require_https(newurl, context="redirect")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def http_get(
    url: str,
    *,
    max_bytes: int,
    accept: str | None = None,
    opener: urllib.request.OpenerDirector | None = None,
) -> bytes:
    """Fetch a bounded HTTPS response, rejecting non-HTTPS redirects and oversized payloads."""
    _require_https(url)
    headers = {"User-Agent": f"lore/{lore.__version__}"}
    if accept:
        headers["Accept"] = accept
    request = urllib.request.Request(url, headers=headers)
    if opener is None:
        opener = urllib.request.build_opener(_StrictHttpsRedirectHandler())
    try:
        with opener.open(request, timeout=HTTP_TIMEOUT) as response:
            final_url = response.geturl()
            if final_url:
                _require_https(final_url, context="response URL")
            length = response.headers.get("Content-Length") if response.headers else None
            if length is not None:
                try:
                    declared_size = int(length)
                except ValueError:
                    declared_size = None
                if declared_size is not None and declared_size > max_bytes:
                    raise UpdateError(f"Download exceeds size limit ({max_bytes} bytes).")
            chunks = bytearray()
            while True:
                chunk = response.read(_CHUNK)
                if not chunk:
                    break
                if len(chunks) + len(chunk) > max_bytes:
                    raise UpdateError(f"Download exceeds size limit ({max_bytes} bytes).")
                chunks.extend(chunk)
            return bytes(chunks)
    except UpdateError:
        raise
    except urllib.error.HTTPError as error:
        if error.code == 404:
            raise UpdateError(f"Release resource not found at {url}.") from None
        raise UpdateError(f"HTTP error {error.code} fetching {url}.") from None
    except (urllib.error.URLError, OSError, http.client.HTTPException) as error:
        raise UpdateError(f"Network error fetching {url}: {error}") from None


def _safe_asset_name(name: object) -> str:
    if (
        not isinstance(name, str)
        or not name
        or "/" in name
        or "\\" in name
        or ".." in name
        or "\0" in name
    ):
        raise UpdateError(f"Unexpected release asset name: {name!r}.")
    return name


def fetch_release(
    version: str | None = None,
    *,
    fetch=http_get,
) -> Release:
    """Query the GitHub Releases API for the latest or a specific X.Y.Z release."""
    if version is not None:
        parse_version(version)
        url = f"{RELEASES_API}/tags/v{version}"
    else:
        url = f"{RELEASES_API}/latest"

    raw = fetch(url, max_bytes=MAX_JSON_BYTES, accept="application/vnd.github+json")
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise UpdateError("Release metadata is not valid JSON.") from error
    if not isinstance(payload, dict):
        raise UpdateError("Release metadata has an unexpected format.")

    tag = payload.get("tag_name")
    if not isinstance(tag, str):
        raise UpdateError("Release metadata is missing tag_name.")
    tag_match = _TAG_RE.fullmatch(tag)
    if not tag_match:
        raise UpdateError(f"Unexpected release tag {tag!r}.")
    rel_version = tag_match[1]
    if version is not None and rel_version != version:
        raise UpdateError(f"Release tag {tag} does not match requested version {version}.")

    expected_wheel = f"{PACKAGE_NAME}-{rel_version}-py3-none-any.whl"
    assets = payload.get("assets")
    if not isinstance(assets, list):
        raise UpdateError("Release metadata is missing assets.")

    wheel_url: str | None = None
    checksums_url: str | None = None
    for asset in assets:
        if not isinstance(asset, dict):
            continue
        name = _safe_asset_name(asset.get("name"))
        download_url = asset.get("browser_download_url")
        size = asset.get("size")
        if name == expected_wheel:
            if wheel_url is not None:
                raise UpdateError(f"Duplicate wheel asset {expected_wheel}.")
            if not isinstance(download_url, str):
                raise UpdateError("Wheel asset is missing browser_download_url.")
            _require_https(download_url, context="wheel asset URL")
            if isinstance(size, int) and size > MAX_WHEEL_BYTES:
                raise UpdateError(f"Wheel asset {name} exceeds size limit.")
            wheel_url = download_url
        elif name.endswith(".whl"):
            raise UpdateError(
                f"Unexpected wheel asset {name!r}; expected {expected_wheel!r}."
            )
        elif name == "SHA256SUMS":
            if checksums_url is not None:
                raise UpdateError("Duplicate SHA256SUMS asset.")
            if not isinstance(download_url, str):
                raise UpdateError("SHA256SUMS asset is missing browser_download_url.")
            _require_https(download_url, context="SHA256SUMS asset URL")
            if isinstance(size, int) and size > MAX_CHECKSUMS_BYTES:
                raise UpdateError("SHA256SUMS asset exceeds size limit.")
            checksums_url = download_url

    if wheel_url is None:
        raise UpdateError(f"Release {tag} is missing expected wheel asset {expected_wheel}.")
    if checksums_url is None:
        raise UpdateError(f"Release {tag} is missing SHA256SUMS.")
    return Release(
        version=rel_version,
        tag=tag,
        wheel_name=expected_wheel,
        wheel_url=wheel_url,
        checksums_url=checksums_url,
    )


def parse_sha256sums(text: str) -> dict[str, str]:
    sums: dict[str, str] = {}
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        match = _SHA256_LINE_RE.fullmatch(stripped)
        if not match:
            raise UpdateError("Malformed line in SHA256SUMS.")
        digest = match[1].lower()
        name = _safe_asset_name(match[2].strip())
        if name in sums:
            raise UpdateError(f"Duplicate entry for {name} in SHA256SUMS.")
        sums[name] = digest
    return sums


def wheel_cache_dir(config: Config) -> Path:
    """Return <state_dir>/wheels, creating it with mode 0700 and refusing symlinks."""
    config.state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    directory = config.state_dir / "wheels"
    if directory.is_symlink():
        raise UpdateError(f"Refusing to use symlinked wheel cache directory: {directory}")
    directory.mkdir(mode=0o700, exist_ok=True)
    os.chmod(directory, 0o700)
    return directory


def download_and_verify(
    release: Release,
    dest_dir: Path,
    *,
    fetch=http_get,
) -> Path:
    """Download SHA256SUMS and the wheel, verify SHA-256, and atomically write the wheel."""
    sums_raw = fetch(release.checksums_url, max_bytes=MAX_CHECKSUMS_BYTES)
    try:
        sums_text = sums_raw.decode("utf-8")
    except UnicodeDecodeError as error:
        raise UpdateError("SHA256SUMS is not valid UTF-8.") from error
    sums = parse_sha256sums(sums_text)
    expected = sums.get(release.wheel_name)
    if expected is None:
        raise UpdateError(f"SHA256SUMS does not list {release.wheel_name}.")

    wheel_bytes = fetch(release.wheel_url, max_bytes=MAX_WHEEL_BYTES)
    actual = sha256(wheel_bytes).hexdigest()
    if not hmac.compare_digest(actual, expected):
        raise UpdateError(
            f"SHA-256 checksum mismatch for {release.wheel_name}: "
            f"expected {expected}, got {actual}."
        )
    wheel_path = dest_dir / release.wheel_name
    if wheel_path.is_symlink():
        raise UpdateError(f"Refusing to overwrite symlinked wheel path: {wheel_path}")
    with tempfile.NamedTemporaryFile(dir=dest_dir, prefix=".wheel-", delete=False) as tmp:
        temporary = Path(tmp.name)
        try:
            os.fchmod(tmp.fileno(), 0o600)
            tmp.write(wheel_bytes)
            tmp.flush()
            os.fsync(tmp.fileno())
            tmp.close()
            os.replace(temporary, wheel_path)
        finally:
            temporary.unlink(missing_ok=True)
    return wheel_path


def _is_directory_or_vcs_install(env_prefix: Path, package_dir: Path) -> bool:
    """Return True if uv-receipt.toml or direct_url.json shows a local directory or VCS source."""
    receipt = env_prefix / "uv-receipt.toml"
    if receipt.is_file():
        try:
            data = tomllib.loads(receipt.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = {}
        tool_table = data.get("tool")
        requirements = tool_table.get("requirements", []) if isinstance(tool_table, dict) else []
        if isinstance(requirements, list):
            for req in requirements:
                if not isinstance(req, dict):
                    continue
                if any(key in req for key in ("editable", "directory", "git")):
                    return True
                req_path = req.get("path")
                if isinstance(req_path, str) and not req_path.endswith(".whl"):
                    return True
                req_url = req.get("url")
                if (
                    isinstance(req_url, str)
                    and req_url.startswith("file://")
                    and not req_url.endswith(".whl")
                ):
                    return True

    candidate_site_dirs = [package_dir.parent]
    candidate_site_dirs.extend(env_prefix.glob("lib/python*/site-packages"))
    for site_dir in dict.fromkeys(candidate_site_dirs):
        if not site_dir.is_dir():
            continue
        for dist_info in site_dir.glob(f"{PACKAGE_NAME}-*.dist-info"):
            direct_url = dist_info / "direct_url.json"
            if not direct_url.is_file():
                continue
            try:
                info = json.loads(direct_url.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if not isinstance(info, dict):
                continue
            if "dir_info" in info or "vcs_info" in info:
                return True
            url = info.get("url")
            if isinstance(url, str) and url.startswith("file://") and not url.endswith(".whl"):
                return True
    return False


def detect_uv_tool_dir(
    *,
    package_file: Path | None = None,
    prefix: Path | None = None,
) -> Path | None:
    """Return the UV_TOOL_DIR if Lore is a uv tool release install, else None."""
    pkg = (package_file or Path(lore.__file__)).resolve().parent
    checkout = pkg.parent.parent
    if (checkout / "pyproject.toml").is_file():
        return None
    env_prefix = (prefix or Path(sys.prefix)).resolve()
    if _is_directory_or_vcs_install(env_prefix, pkg):
        return None
    if (env_prefix / "uv-receipt.toml").is_file():
        return env_prefix.parent
    tool_dir = os.environ.get("UV_TOOL_DIR")
    if tool_dir:
        try:
            resolved = Path(tool_dir).expanduser().resolve()
            if env_prefix.is_relative_to(resolved):
                return resolved
        except OSError:
            pass
    parts = env_prefix.parts
    if any(parts[i : i + 2] == ("uv", "tools") for i in range(len(parts) - 1)):
        return env_prefix.parent
    return None


def is_uv_tool_install(
    *,
    package_file: Path | None = None,
    prefix: Path | None = None,
) -> bool:
    """Return True when Lore is running from a uv tool release install."""
    return detect_uv_tool_dir(package_file=package_file, prefix=prefix) is not None


def _not_uv_tool_message() -> str:
    return (
        "Lore is not running from a uv tool release install (for example, it is running from a "
        "source checkout or an install made with `uv tool install .`).\n"
        "To update a source checkout:\n"
        "  git pull && uv sync\n"
        "  (or `git pull && uv tool install --force --python-preference only-managed --python 3.13 .`)\n"
        "To migrate to a release install:\n"
        f"  Download a release from {RELEASES_PAGE} or run `sh scripts/install.sh`, then run:\n"
        "  uv tool install --force --python-preference only-managed --python 3.13 <wheel-url>"
    )


def _run_uv_install(
    uv_bin: str,
    wheel_path: Path,
    *,
    env: dict[str, str] | None = None,
    runner=subprocess.run,
) -> None:
    try:
        result = runner(
            [uv_bin, "tool", "install", "--force", "--python-preference", "only-managed",
             "--python", "3.13", str(wheel_path)],
            check=False,
            capture_output=True,
            text=True,
            timeout=UV_TIMEOUT,
            env=env,
        )
    except (subprocess.TimeoutExpired, OSError) as error:
        raise UpdateError(f"uv tool install could not complete: {error}") from None
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip()
        suffix = f": {detail}" if detail else ""
        raise UpdateError(f"uv tool install failed (exit {result.returncode}){suffix}")


def _lore_bin() -> str:
    candidate = Path(sys.executable).with_name("lore")
    if candidate.is_file():
        return str(candidate)
    found = shutil.which("lore")
    if found:
        return found
    return sys.executable


def _run_lore(
    lore_bin: str, args: list[str], *, runner=subprocess.run
) -> subprocess.CompletedProcess:
    cmd = (
        [lore_bin, "-m", "lore.cli", *args]
        if Path(lore_bin).resolve() == Path(sys.executable).resolve()
        else [lore_bin, *args]
    )
    try:
        return runner(cmd, check=False, capture_output=True, text=True, timeout=60)
    except (subprocess.TimeoutExpired, OSError) as error:
        raise UpdateError(f"lore {' '.join(args)} could not complete: {error}") from None


def _health_version(config: Config, timeout: float = 0.5) -> str | None:
    connection = http.client.HTTPConnection(local_host(config), config.port, timeout=timeout)
    try:
        connection.request("GET", "/health")
        response = connection.getresponse()
        if response.status != 200:
            return None
        payload = json.loads(response.read(4096))
        if payload.get("status") != "ok":
            return None
        version = payload.get("version")
        return version if isinstance(version, str) else None
    except (OSError, ValueError, http.client.HTTPException):
        return None
    finally:
        connection.close()


def _wait_for_health_version(
    config: Config,
    expected_version: str,
    *,
    timeout: float = HEALTH_TIMEOUT,
    health_check=_health_version,
) -> tuple[bool, str | None]:
    deadline = monotonic() + timeout
    last_seen: str | None = None
    while (remaining := deadline - monotonic()) > 0:
        seen = health_check(config, timeout=min(0.5, remaining))
        if seen is not None:
            last_seen = seen
            if seen == expected_version:
                return True, seen
        sleep(min(0.2, max(0.0, deadline - monotonic())))
    return False, last_seen


def _systemd_installed() -> tuple[bool, bool, bool]:
    directory = unit_dir()
    service = _owned(directory / _SERVICE, _MARKER)
    backup_timer = _owned(directory / _TIMER, _MARKER)
    tools_timer = _owned(directory / _TOOLS_TIMER, _TOOLS_MARKER)
    return service, backup_timer, tools_timer


def _reinstall_and_restart_units(
    lore_bin: str,
    *,
    has_service: bool,
    has_backup_timer: bool,
    has_tools_timer: bool,
    runner=subprocess.run,
) -> None:
    if has_service:
        args = ["service", "install"]
        if has_backup_timer:
            args.append("--with-backup")
        result = _run_lore(lore_bin, args, runner=runner)
        if result.returncode != 0:
            detail = (result.stderr or result.stdout or "").strip()
            raise UpdateError(
                f"lore service install failed: {detail or f'exit {result.returncode}'}"
            )
        try:
            restart = runner(
                ["systemctl", "--user", "restart", _SERVICE],
                check=False,
                capture_output=True,
                text=True,
                timeout=30,
            )
        except (subprocess.TimeoutExpired, OSError) as error:
            raise UpdateError(
                f"systemctl --user restart {_SERVICE} could not complete: {error}"
            ) from None
        if restart.returncode != 0:
            detail = (restart.stderr or restart.stdout or "").strip()
            raise UpdateError(
                f"systemctl --user restart {_SERVICE} failed: "
                f"{detail or f'exit {restart.returncode}'}"
            )
    if has_tools_timer:
        result = _run_lore(lore_bin, ["tools", "timer", "install"], runner=runner)
        if result.returncode != 0:
            detail = (result.stderr or result.stdout or "").strip()
            raise UpdateError(
                f"lore tools timer install failed: {detail or f'exit {result.returncode}'}"
            )


def _agents_needing_refresh(status_output: str) -> list[str]:
    """Return agent names that have installed parts and drift (or a broken baked executable)."""
    needing: list[str] = []
    current_agent: str | None = None
    installed_any: dict[str, bool] = {}
    for line in status_output.splitlines():
        match = _AGENT_STATUS_RE.match(line.strip())
        if match:
            name, overall, parts_text = match[1], match[2], match[3]
            current_agent = name
            states = [
                part.split("=", 1)[1].split(" ", 1)[0]
                for part in parts_text.split(", ")
                if "=" in part
            ]
            has_installed = any(state != "missing" for state in states)
            installed_any[name] = has_installed
            if has_installed and (overall == "drifted" or "drifted" in states):
                needing.append(name)
        elif (
            current_agent
            and installed_any.get(current_agent)
            and "no longer exists" in line
            and current_agent not in needing
        ):
            needing.append(current_agent)
    return needing


def _report_agent_status(lore_bin: str, *, runner=subprocess.run) -> list[str]:
    """Report drifted agent integrations and print the manual install command."""
    try:
        status = _run_lore(lore_bin, ["agents", "status"], runner=runner)
    except UpdateError:
        return [
            ("Could not check agent integration status. "
            "Run `lore agents status` and `lore agents install` if needed.")
        ]
    if status.returncode != 0:
        return [
            ("Could not check agent integration status. "
            "Run `lore agents status` and `lore agents install` if needed.")
        ]
    drifted = _agents_needing_refresh(status.stdout)
    if drifted:
        names = ", ".join(drifted)
        return [
            f"Agent integration drift detected for: {names}.",
            ("Review with `lore agents status` and refresh with `lore agents install` "
            "(include `--url` if you use a custom server URL)."),
        ]
    return [
        ("Agent integrations look up to date. "
        "Run `lore agents install` if you want to configure additional agents.")
    ]


def _ensure_rollback_wheel(
    current: str,
    wheels_dir: Path,
    *,
    fetch=http_get,
) -> tuple[Path | None, str]:
    """Return a cached verified wheel for the current version, downloading it first if needed."""
    cached = wheels_dir / f"{PACKAGE_NAME}-{current}-py3-none-any.whl"
    if cached.is_file() and not cached.is_symlink():
        return cached, ""
    try:
        prev_release = fetch_release(current, fetch=fetch)
        return download_and_verify(prev_release, wheels_dir, fetch=fetch), ""
    except UpdateError as error:
        return None, str(error)


def _rollback(
    config: Config,
    previous_version: str,
    rollback_wheel: Path | None,
    uv_bin: str,
    lore_bin: str,
    *,
    uv_env: dict[str, str] | None,
    has_service: bool,
    has_backup_timer: bool,
    has_tools_timer: bool,
    runner=subprocess.run,
    health_check=_health_version,
    health_timeout: float = HEALTH_TIMEOUT,
) -> tuple[bool, str]:
    if rollback_wheel is None or not rollback_wheel.is_file():
        return (
            False,
            f"Automatic rollback skipped: no cached wheel for Lore {previous_version}.",
        )
    try:
        _run_uv_install(uv_bin, rollback_wheel, env=uv_env, runner=runner)
        _reinstall_and_restart_units(
            lore_bin,
            has_service=has_service,
            has_backup_timer=has_backup_timer,
            has_tools_timer=has_tools_timer,
            runner=runner,
        )
        if has_service:
            ok, seen = _wait_for_health_version(
                config,
                previous_version,
                timeout=health_timeout,
                health_check=health_check,
            )
            if not ok:
                return False, (
                    f"Rollback installed {previous_version}, but /health reported "
                    f"{seen or 'no response'}."
                )
        return True, f"Rolled back to Lore {previous_version} from cached wheel."
    except UpdateError as error:
        return False, f"Rollback to {previous_version} failed: {error}"


def run_update(
    config: Config,
    *,
    check_only: bool = False,
    target_version: str | None = None,
    yes: bool = False,
    yes_without_rollback: bool = False,
    current_version: str | None = None,
    fetch=http_get,
    runner=subprocess.run,
    uv_bin: str | None = None,
    lore_bin: str | None = None,
    uv_tool_check=None,
    uv_tool_dir_check=detect_uv_tool_dir,
    systemd_check=_systemd_installed,
    health_check=_health_version,
    health_timeout: float = HEALTH_TIMEOUT,
    backup_fn=create_backup,
    confirm=None,
) -> int:
    """Check for or install a Lore release."""
    current = current_version or lore.__version__
    current_tuple = parse_version(current)

    detected_tool_dir: Path | None = None
    if not check_only:
        if uv_tool_check is not None:
            if not uv_tool_check():
                raise UpdateError(_not_uv_tool_message())
        else:
            detected_tool_dir = uv_tool_dir_check()
            if detected_tool_dir is None:
                raise UpdateError(_not_uv_tool_message())

    release = fetch_release(target_version, fetch=fetch)
    target_tuple = parse_version(release.version)

    if check_only:
        if target_tuple > current_tuple:
            print(f"Update available: Lore {current} -> {release.version} ({release.tag}).")
        elif target_tuple == current_tuple:
            print(f"Lore {current} is up to date.")
        else:
            print(f"Lore {current} is newer than release {release.version} ({release.tag}).")
        return 0

    if target_version is None:
        if target_tuple < current_tuple:
            raise UpdateError(
                f"Refusing to downgrade from {current} to {release.version} without --version."
            )
        if target_tuple == current_tuple:
            print(f"Lore {current} is already up to date.")
            return 0

    resolved_uv = uv_bin or shutil.which("uv")
    if not resolved_uv:
        raise UpdateError(f"uv not found on PATH. Install uv from {UV_INSTALL_DOCS}")

    auto_yes = yes or yes_without_rollback
    if not auto_yes:
        prompt = f"Update Lore from {current} to {release.version}? [y/N] "
        if confirm is not None:
            approved = bool(confirm(prompt))
        else:
            if not sys.stdin.isatty():
                raise UpdateError("Confirmation required. Re-run with --yes.")
            approved = input(prompt).strip().lower() in {"y", "yes"}
        if not approved:
            print("Update cancelled.")
            return 1

    wheels_dir = wheel_cache_dir(config)
    target_wheel = download_and_verify(release, wheels_dir, fetch=fetch)
    rollback_wheel, rollback_reason = _ensure_rollback_wheel(current, wheels_dir, fetch=fetch)
    if rollback_wheel is None:
        if not yes_without_rollback:
            raise UpdateError(
                f"Could not cache a verified wheel for current version {current} "
                f"({rollback_reason}). Automatic rollback would be unavailable; "
                "re-run with --yes-without-rollback to proceed anyway."
            )
        print(
            f"Warning: no cached wheel for {current} ({rollback_reason}); "
            "automatic rollback will be unavailable.",
            file=sys.stderr,
        )

    backup_path = backup_fn(config)
    print(f"Backup created: {backup_path}")

    uv_env: dict[str, str] | None = None
    if detected_tool_dir is not None:
        uv_env = dict(os.environ)
        uv_env["UV_TOOL_DIR"] = str(detected_tool_dir)

    resolved_lore = lore_bin or _lore_bin()
    has_service, has_backup_timer, has_tools_timer = systemd_check()

    try:
        _run_uv_install(resolved_uv, target_wheel, env=uv_env, runner=runner)
        _reinstall_and_restart_units(
            resolved_lore,
            has_service=has_service,
            has_backup_timer=has_backup_timer,
            has_tools_timer=has_tools_timer,
            runner=runner,
        )
        if has_service:
            ok, seen = _wait_for_health_version(
                config,
                release.version,
                timeout=health_timeout,
                health_check=health_check,
            )
            if not ok:
                raise UpdateError(
                    f"Lore service /health did not report version {release.version} "
                    f"(last seen: {seen or 'unreachable'})."
                )
    except UpdateError as failure:
        print(f"Update failed: {failure}", file=sys.stderr)
        rolled_back, note = _rollback(
            config,
            current,
            rollback_wheel,
            resolved_uv,
            resolved_lore,
            uv_env=uv_env,
            has_service=has_service,
            has_backup_timer=has_backup_timer,
            has_tools_timer=has_tools_timer,
            runner=runner,
            health_check=health_check,
            health_timeout=health_timeout,
        )
        print(note, file=sys.stderr)
        print(f"Your pre-update backup is at: {backup_path}", file=sys.stderr)
        if not rolled_back:
            print("Run `lore service logs` and `lore doctor` to diagnose.", file=sys.stderr)
        return 1

    print(f"Updated Lore from {current} to {release.version}.")
    for line in _report_agent_status(resolved_lore, runner=runner):
        print(line)
    return 0
