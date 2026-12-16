"""Verify the paths the external tool updater trusts to supply executable code."""

import grp
import os
import pwd
import stat
from collections import deque
from functools import cached_property
from pathlib import Path


class ToolPaths:
    def __init__(self):
        self.uid = os.getuid()

    @cached_property
    def private_gid(self):
        try:
            account = pwd.getpwuid(self.uid)
            group = grp.getgrgid(account.pw_gid)
        except KeyError:
            return None
        if (
            group.gr_name == account.pw_name and set(group.gr_mem) <= {account.pw_name}
            and not any(other.pw_gid == account.pw_gid and other.pw_uid != self.uid
                        for other in pwd.getpwall())
        ):
            return account.pw_gid
        return None

    def _trusted(self, info, *, ancestor):
        if info.st_uid not in (0, self.uid):
            return False
        if stat.S_ISLNK(info.st_mode):
            return True  # The containing directory and target chain are checked separately.
        writable = info.st_mode & 0o022
        if not writable:
            return True
        if ancestor and stat.S_ISDIR(info.st_mode) and info.st_mode & stat.S_ISVTX:
            # A sticky ancestor (such as /tmp) protects the trusted child checked next.
            return True
        return (writable == 0o020 and info.st_uid == self.uid
                and info.st_gid == self.private_gid)

    def checked(self, path, *, directory=False, create=False):
        """Return a trusted target, or None. Inspect every hop before following a symlink."""
        path = Path(path)
        if not path.is_absolute():
            return None
        current = Path(path.anchor)
        pending = deque(path.parts[1:])
        links = 0
        try:
            if not self._trusted(current.lstat(), ancestor=bool(pending)):
                return None
            while pending:
                part = pending.popleft()
                if part == "..":
                    current = current.parent
                    continue
                candidate = current / part
                try:
                    info = candidate.lstat()
                except FileNotFoundError:
                    if not create:
                        return None
                    try:
                        candidate.mkdir(mode=0o700)
                    except FileExistsError:
                        pass
                    info = candidate.lstat()
                if not self._trusted(info, ancestor=bool(pending)):
                    return None
                if stat.S_ISLNK(info.st_mode):
                    links += 1
                    if links > 40:
                        return None
                    target = candidate.readlink()
                    if target.is_absolute():
                        current = Path(target.anchor)
                        pending.extendleft(reversed(target.parts[1:]))
                    else:
                        pending.extendleft(reversed(target.parts))
                    continue
                want_directory = directory or bool(pending)
                if not (stat.S_ISDIR(info.st_mode) if want_directory
                        else stat.S_ISREG(info.st_mode)):
                    return None
                current = candidate
            # A link ending in "." or ".." may land on a previously checked ancestor.
            info = current.lstat()
        except OSError:
            return None

        want_type = stat.S_ISDIR if directory else stat.S_ISREG
        return current if want_type(info.st_mode) and self._trusted(info, ancestor=False) else None
