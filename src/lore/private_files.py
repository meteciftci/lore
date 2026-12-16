"""Open initialization paths without following symlinks."""

import os
import stat
from contextlib import contextmanager
from pathlib import Path
from uuid import uuid4


@contextmanager
def directory(path: Path):
    path = Path(os.path.abspath(path.expanduser()))
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open(path.anchor, flags)
    try:
        for part in path.parts[1:]:
            try:
                child = os.open(part, flags, dir_fd=fd)
            except FileNotFoundError:
                try:
                    os.mkdir(part, mode=0o700, dir_fd=fd)
                except FileExistsError:
                    pass
                child = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd
    finally:
        os.close(fd)


@contextmanager
def regular_file(parent: int, name: str):
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    with os.fdopen(os.open(name, flags, dir_fd=parent), "rb") as file:
        info = os.fstat(file.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise ValueError(f"Expected a regular file: {name}")
        yield file


def tighten(fd: int, mode: int, path: Path) -> None:
    info = os.fstat(fd)
    previous = stat.S_IMODE(info.st_mode)
    if previous == mode:
        return
    if stat.S_ISREG(info.st_mode) and info.st_nlink != 1:
        raise ValueError(f"Cannot change permissions of a hard-linked file: {path}")
    os.fchmod(fd, mode)
    print(f"Permissions tightened: {path} ({previous:04o} → {mode:04o})")


def write_new_at(parent: int, name: str, content: bytes) -> None:
    temporary = f".lore-init-{uuid4().hex}.tmp"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
    fd = os.open(temporary, flags, 0o600, dir_fd=parent)
    try:
        with os.fdopen(fd, "wb") as file:
            os.fchmod(file.fileno(), 0o600)
            file.write(content)
            file.flush()
            os.fsync(file.fileno())
        os.link(temporary, name, src_dir_fd=parent, dst_dir_fd=parent, follow_symlinks=False)
    finally:
        os.unlink(temporary, dir_fd=parent)
