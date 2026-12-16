"""Resolve storage paths, server settings, and project mappings."""

import json
import os
import re
import tempfile
import tomllib
import zoneinfo
from collections import defaultdict, deque
from dataclasses import dataclass
from datetime import date, datetime, time
from ipaddress import ip_address
from pathlib import Path

from platformdirs import user_config_path, user_data_path

_DNS_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", re.IGNORECASE | re.ASCII)
CONFIG_FIELDS = {
    "data_root": None, "state_dir": None, "host": None, "port": None, "allowed_hosts": None,
    "agents": None, "context_budget": None, "time_zone": None,
    "server": {"host", "port", "allowed_hosts"},
    "search": {"mode", "cache_dir"},
    "backup": {"dir", "keep"},
    "projects": {"name", "paths"},
}


def _valid_allowed_host(host: object) -> bool:
    if not isinstance(host, str) or "%" in host:
        return False
    literal = host[1:-1] if host.startswith("[") and host.endswith("]") else host
    try:
        return ip_address(literal).version == 6 or literal == host
    except ValueError:
        if ":" not in host:
            return all(_DNS_LABEL.fullmatch(label) for label in host.removesuffix(".").split("."))
    address, _, port = host.rpartition(":")
    try:
        ip = ip_address(address.strip("[]"))
        return (
            address == (f"[{ip}]" if ip.version == 6 else str(ip))
            and port.isascii() and port.isdecimal() and len(port) <= 5
            and 1 <= int(port) <= 65535
        )
    except ValueError:
        return False


def config_values(path: Path) -> dict:
    with path.open("rb") as file:
        return tomllib.load(file)


def public_config(values: dict) -> dict:
    _validate_tables(values)
    result = {}
    for key, fields in CONFIG_FIELDS.items():
        if key not in values:
            continue
        value = values[key]
        if fields is None:
            result[key] = value
        elif key == "projects":
            result[key] = [{k: v for k, v in entry.items() if k in fields} for entry in value]
        else:
            result[key] = {k: v for k, v in value.items() if k in fields}
    return result


def _validate_tables(values: dict) -> None:
    projects = values.get("projects", [])
    if not isinstance(projects, list) or not all(isinstance(entry, dict) for entry in projects):
        raise ValueError("Project mappings must use [[projects]] tables.")
    for key in ("server", "search", "backup"):
        if key in values and not isinstance(values[key], dict):
            raise ValueError(f"The [{key}] settings must be a table.")


def validate_data_root(root: Path) -> None:
    package = Path(__file__).resolve().parent
    source = package.parent.parent
    code = source if (source / "pyproject.toml").is_file() else package
    if root.is_relative_to(code) or code.is_relative_to(root):
        raise ValueError("The data root and Lore source code must be separate.")


@dataclass(frozen=True)
class ProjectMapping:
    name: str
    paths: tuple[Path, ...]


@dataclass(frozen=True)
class ProjectSettings:
    mappings: tuple[ProjectMapping, ...]
    entries: list[dict] | None


class ProjectSettingsConflict(ValueError):
    pass


class TimeZoneError(ValueError):
    pass


@dataclass(frozen=True)
class Config:
    data_root: Path
    state_dir: Path
    host: str = "127.0.0.1"
    port: int = 8765
    projects: tuple[ProjectMapping, ...] = ()
    allowed_hosts: tuple[str, ...] = ()
    search_mode: str = "local"
    model_cache_dir: Path | None = None
    agents: tuple[str, ...] = ()
    context_budget: int = 4000
    config_path: Path | None = None
    backup_keep: int = 14
    backup_dir: Path | None = None
    time_zone: str | None = None

    def __post_init__(self) -> None:
        root = Path(self.data_root).expanduser().resolve()
        state = Path(os.path.abspath(Path(self.state_dir).expanduser())).resolve()
        validate_data_root(root)
        if state.is_relative_to(root):
            raise ValueError("The state directory must be outside the data root.")
        cache = Path(self.model_cache_dir or state / "models").expanduser().resolve()
        if cache.is_relative_to(root) or root.is_relative_to(cache):
            raise ValueError("The model cache must be outside the data root.")
        if type(self.context_budget) is not int or not 500 <= self.context_budget <= 32000:
            raise ValueError("Context budget must be an integer from 500 to 32000.")
        if self.time_zone is not None:
            zones = zoneinfo.available_timezones()
            if not zones:
                raise TimeZoneError("IANA time zone data is unavailable on this server.")
            if not isinstance(self.time_zone, str) or self.time_zone not in zones:
                raise TimeZoneError("Time zone must be an available IANA name.")
        if self.search_mode not in ("basic", "local"):
            raise ValueError("search.mode must be basic or local.")
        if not isinstance(self.agents, (tuple, list)) or not all(
            isinstance(agent, str) and agent.strip() for agent in self.agents
        ):
            raise ValueError("agents must be a list of nonempty names.")
        if (
            not _valid_allowed_host(self.host)
            or (":" in self.host and not _is_ip(self.host))
        ):
            raise ValueError("Server host must be a hostname or IP address.")
        if type(self.port) is not int or not 1 <= self.port <= 65535:
            raise ValueError("Server port must be between 1 and 65535.")
        if not isinstance(self.allowed_hosts, (tuple, list)) or not all(
            _valid_allowed_host(host) for host in self.allowed_hosts
        ):
            raise ValueError("allowed_hosts must contain exact hostnames or IP addresses.")
        if type(self.backup_keep) is not int or self.backup_keep < 1:
            raise ValueError("backup.keep must be a positive integer.")
        object.__setattr__(self, "data_root", root)
        object.__setattr__(self, "state_dir", state)
        object.__setattr__(self, "allowed_hosts", tuple(self.allowed_hosts))
        object.__setattr__(self, "model_cache_dir", cache)
        object.__setattr__(self, "agents", tuple(dict.fromkeys(self.agents)))
        directory = Path(self.backup_dir or Path.home() / "lore-backups").expanduser().resolve()
        object.__setattr__(self, "backup_dir", directory)


def _is_ip(value: str) -> bool:
    try:
        ip_address(value)
    except ValueError:
        return False
    return True


def is_loopback(host: str) -> bool:
    try:
        return ip_address(host.strip("[]")).is_loopback
    except ValueError:
        return host.lower() == "localhost"


def host_literal(host: str) -> str:
    return f"[{host}]" if ":" in host and not host.startswith("[") else host


def host_authority(value: str) -> bool:
    return ":" in value and not _is_ip(value) and not value.endswith("]")


def load_config(
    config_path: str | Path | None = None,
    *,
    data_root: str | Path | None = None,
    state_dir: str | Path | None = None,
    initial_root: Path | None = None,
) -> Config:
    path = (
        Path(os.path.abspath(Path(config_path).expanduser()))
        if config_path is not None
        else default_config_path()
    )
    try:
        values = config_values(path)
    except FileNotFoundError:
        if config_path is not None:
            raise
        values = {}
    return config_from_values(
        path, values, data_root=data_root, state_dir=state_dir, initial_root=initial_root,
    )


def storage_path(path: Path, values: dict, key: str, explicit=None, *, default: Path) -> Path:
    if explicit is not None:
        return Path(explicit)
    if value := os.environ.get(f"LORE_{key.upper()}"):
        return Path(value)
    if key in values:
        return path.parent / Path(values[key]).expanduser()
    return default


def default_state_dir() -> Path:
    return user_data_path("lore", appauthor=False)


def _project_mappings(path, entries):
    projects = []
    for entry in entries:
        name = entry.get("name")
        paths = entry.get("paths")
        if (
            not isinstance(name, str)
            or not name.strip()
            or not isinstance(paths, list)
            or not all(isinstance(item, str) and item for item in paths)
        ):
            raise ValueError("Project mappings require a name and a list of paths.")
        projects.append(
            ProjectMapping(
                name, tuple((path.parent / Path(item).expanduser()).resolve() for item in paths)
            )
        )
    return tuple(projects)


def config_from_values(
    path: Path, values: dict, *, data_root=None, state_dir=None, initial_root=None,
) -> Config:
    _validate_tables(values)

    server = values.get("server", {})
    search = values.get("search", {})
    backup = values.get("backup", {})
    cache_env = os.environ.get("LORE_MODEL_CACHE_DIR")
    cache = Path(cache_env) if cache_env else None
    if cache is None and "cache_dir" in search:
        cache = path.parent / Path(search["cache_dir"]).expanduser()
    return Config(
        data_root=storage_path(
            path, values, "data_root", data_root, default=initial_root or Path.home() / "lore-data",
        ),
        state_dir=storage_path(path, values, "state_dir", state_dir, default=default_state_dir()),
        host=server.get("host", values.get("host", "127.0.0.1")),
        port=server.get("port", values.get("port", 8765)),
        projects=_project_mappings(path, values.get("projects", [])),
        allowed_hosts=server.get("allowed_hosts", values.get("allowed_hosts", ())),
        search_mode=search.get("mode", "local"),
        model_cache_dir=cache,
        agents=values.get("agents", ()),
        context_budget=values.get("context_budget", 4000),
        config_path=path.absolute(),
        backup_keep=backup.get("keep", 14),
        backup_dir=path.parent / Path(backup["dir"]).expanduser() if "dir" in backup else None,
        time_zone=values.get("time_zone"),
    )


def default_config_path() -> Path:
    if path := os.environ.get("LORE_CONFIG_PATH"):
        return Path(os.path.abspath(Path(path).expanduser()))
    return Path(os.path.abspath(user_config_path("lore", appauthor=False) / "config.toml"))


def _toml_value(value):
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=False).replace("\x7f", "\\u007f")
    if type(value) is bool:
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return repr(value)
    if isinstance(value, (date, datetime, time)):
        return value.isoformat()
    if isinstance(value, dict):
        return "{ " + ", ".join(
            f"{_toml_value(key)} = {_toml_value(item)}" for key, item in value.items()
        ) + " }"
    return "[" + ", ".join(map(_toml_value, value)) + "]"


def _config_bytes(path):
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return None


def _project_settings(path, values, fallback):
    if values is None:
        return ProjectSettings(fallback, None)
    _validate_tables(values)
    entries = values.get("projects", [])
    return ProjectSettings(_project_mappings(path, entries), entries)


def read_panel_projects(config):
    path = config.config_path or default_config_path()
    data = _config_bytes(path)
    values = tomllib.loads(data.decode()) if data is not None else None
    return _project_settings(path, values, config.projects)


def _project_entries(projects, previous):
    if previous.entries is not None and projects == previous.mappings:
        return previous.entries

    aliases = defaultdict(deque)
    for mapping, entry in zip(previous.mappings, previous.entries or []):
        for path, original in zip(mapping.paths, entry["paths"], strict=True):
            aliases[mapping.name, path].append(original)

    return [
        {
            "name": mapping.name,
            "paths": [
                aliases[mapping.name, path].popleft() if aliases[mapping.name, path] else str(path)
                for path in mapping.paths
            ],
        }
        for mapping in projects
    ]


def save_panel_config(config: Config, expected_projects: ProjectSettings) -> None:
    path = config.config_path or default_config_path()
    original = _config_bytes(path)
    values = tomllib.loads(original.decode()) if original is not None else None
    current = _project_settings(path, values, expected_projects.mappings)
    if current != expected_projects:
        raise ProjectSettingsConflict("Project mappings changed on disk.")
    entries = _project_entries(config.projects, current)
    values = values or {}
    search = values.pop("search", {}) | {"mode": config.search_mode}
    values.pop("projects", None)
    values["context_budget"] = config.context_budget
    if config.time_zone is None:
        values.pop("time_zone", None)
    else:
        values["time_zone"] = config.time_zone
    lines = [f"{_toml_value(key)} = {_toml_value(value)}" for key, value in values.items()]
    lines.extend(("", "[search]"))
    lines.extend(f"{_toml_value(key)} = {_toml_value(value)}" for key, value in search.items())
    for entry in entries:
        lines.extend(("", "[[projects]]"))
        lines.extend(f"{_toml_value(key)} = {_toml_value(value)}" for key, value in entry.items())
    data = "\n".join(lines) + "\n"
    tomllib.loads(data)
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        dir=path.parent, prefix=".lore-config-", delete=False
    ) as file:
        temporary = Path(file.name)
        try:
            file.write(data.encode())
            file.flush()
            os.fsync(file.fileno())
            file.close()
            if _config_bytes(path) != original:
                raise ProjectSettingsConflict("Settings changed on disk.")
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)
