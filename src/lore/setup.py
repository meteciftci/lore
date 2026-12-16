"""Initialize a vault without replacing existing files."""

import os
import tomllib
from pathlib import Path
from tempfile import NamedTemporaryFile

from lore.auth import initialize_token
from lore.config import (
    _toml_value,
    config_from_values,
    default_config_path,
    default_state_dir,
    storage_path,
)
from lore.core.store import Store
from lore.private_files import directory, regular_file, tighten, write_new_at

_DEFAULTS = """\
# host = "127.0.0.1"
# port = 8765
# allowed_hosts = ["127.0.0.1", "127.0.0.1:8765"]

# [[projects]]
# name = "example"
# paths = ["~/projects/example"]

[search]
# mode = "local"

[backup]
# dir = "~/lore-backups"
# keep = 14
"""


def write_new(path: Path, content: bytes) -> None:
    with NamedTemporaryFile(dir=path.parent, delete=False) as file:
        temporary = Path(file.name)
        try:
            file.write(content)
            file.flush()
            os.fsync(file.fileno())
            file.close()
            os.link(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)


def initialize() -> None:
    path = default_config_path()
    legacy = Path.home() / "lore-data"
    with directory(path.parent) as config_dir:
        try:
            with regular_file(config_dir, path.name) as file:
                tighten(file.fileno(), 0o600, path)
                values = tomllib.load(file)
        except FileNotFoundError:
            fresh_root = None if legacy.exists() else Path.home() / "lore"
            starter = config_from_values(path, {}, initial_root=fresh_root)
            content = f"data_root = {_toml_value(str(starter.data_root))}\n\n{_DEFAULTS}"
            try:
                write_new_at(config_dir, path.name, content.encode())
            except FileExistsError:
                # Initialize the winning configuration instead of applying stale defaults.
                with regular_file(config_dir, path.name) as file:
                    tighten(file.fileno(), 0o600, path)
                    values = tomllib.load(file)
            else:
                values = tomllib.loads(content)

        state_path = storage_path(path, values, "state_dir", default=default_state_dir())
        config = config_from_values(path, values, state_dir=state_path)
        if config.state_dir == Path(config.state_dir.anchor):
            raise ValueError("The filesystem root cannot be used as Lore's state directory.")
        if not os.environ.get("LORE_CONFIG_PATH") and not config.data_root.is_relative_to(
            path.parent.resolve()
        ):
            tighten(config_dir, 0o700, path.parent)
        with directory(state_path) as state_dir:
            tighten(state_dir, 0o700, config.state_dir)
            initialize_token(state_dir, config.state_dir)

        config.data_root.mkdir(mode=0o700, parents=True, exist_ok=True)
        Store(config.data_root)
    print("Lore is initialized. Next steps:")
    print("  lore totp setup\n  lore service install\n  lore agents install")
