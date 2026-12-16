"""Stream Markdown backup archives and maintain a content-free panel audit."""

import json
import os
import stat
from collections import deque
from zipfile import ZIP_DEFLATED, ZipFile

from .privacy import validate_record_write, validate_write
from .records import timestamp


def audit_file(state_dir):
    state_dir.mkdir(parents=True, exist_ok=True)
    fd = os.open(
        state_dir / "panel-audit.log",
        os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW | os.O_NONBLOCK,
        0o600,
    )
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        raise OSError("The audit log must be a regular file.")
    return os.fdopen(fd, "ab", buffering=0)


def audit(file, action, note_id=None):
    entry = {"time": timestamp(), "action": action, "note_id": note_id}
    file.write((json.dumps(entry, ensure_ascii=True) + "\n").encode())
    os.fsync(file.fileno())


class _ZipOutput:
    def __init__(self):
        self.pending = deque()

    def write(self, data):
        self.pending.append(data)
        return len(data)

    def flush(self):
        pass

    def drain(self):
        while self.pending:
            if chunk := self.pending.popleft():
                yield chunk


def export_markdown(store, credentials):
    sink = _ZipOutput()
    with ZipFile(sink, "w", compression=ZIP_DEFLATED) as archive:
        for path in store.note_paths():
            try:
                name = store.relative_path(path).as_posix()
                if ":" in name or any(ord(char) < 32 for char in name):
                    continue
                data, info = store.read_bytes(path)
                if info.st_nlink != 1 or any(secret in data or secret in name.encode() for secret in credentials):
                    continue
                validate_write(name, "normal")
                text = data.decode()
                validate_record_write(text, "normal")
                # Also check the raw file, including externally supplied frontmatter.
                validate_write(text, "normal")
            except (OSError, ValueError):
                continue
            with archive.open(name, "w", force_zip64=True) as member:
                for start in range(0, len(data), 65536):
                    member.write(data[start : start + 65536])
                    yield from sink.drain()
            yield from sink.drain()
    yield from sink.drain()
