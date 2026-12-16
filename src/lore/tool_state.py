"""Read the updater's private snapshot without probing any executable."""

import json
import os

from lore.private_files import regular_file

STATE_FILE = "tools-state.json"


def read_tool_state(state_dir):
    try:
        parent = os.open(state_dir, os.O_RDONLY | os.O_DIRECTORY)
        try:
            with regular_file(parent, STATE_FILE) as file:
                if os.fstat(file.fileno()).st_mode & 0o077:
                    return {}
                data = json.load(file)
        finally:
            os.close(parent)
    except (OSError, ValueError, RecursionError):
        return {}
    return data if isinstance(data, dict) else {}
