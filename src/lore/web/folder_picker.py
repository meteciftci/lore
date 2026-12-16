"""Read directory names using descriptors rooted at the service user's home."""

import os
import stat
from contextlib import contextmanager
from heapq import nlargest, nsmallest

LIST_LIMIT = 200
_DIRECTORY_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW


def _visible(name):
    return not name.startswith(".") and name.isprintable()


@contextmanager
def _directory(path):
    fd = os.open(path.anchor, _DIRECTORY_FLAGS)
    try:
        for part in path.parts[1:]:
            child = os.open(part, _DIRECTORY_FLAGS, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd
    finally:
        os.close(fd)


def _name_key(name):
    return name.casefold(), name


def _names(fd, *, before="", after=""):
    with os.scandir(fd) as entries:
        names = (
            entry.name for entry in entries
            if _visible(entry.name) and entry.is_dir(follow_symlinks=False)
            and os.access(entry.name, os.R_OK | os.X_OK, dir_fd=fd, follow_symlinks=False)
        )
        if before:
            boundary = _name_key(before)
            page = nlargest(LIST_LIMIT + 1, (n for n in names if _name_key(n) < boundary),
                            key=_name_key)
            return (
                list(reversed(page[:LIST_LIMIT])),
                page[LIST_LIMIT - 1] if len(page) > LIST_LIMIT else None,
                page[0] if page else before,
            )
        if after:
            boundary = _name_key(after)
            names = (n for n in names if _name_key(n) > boundary)
        page = nsmallest(LIST_LIMIT + 1, names, key=_name_key)
        return (
            page[:LIST_LIMIT],
            (page[0] if page else after) if after else None,
            page[LIST_LIMIT - 1] if len(page) > LIST_LIMIT else None,
        )


def project_suggestions(root):
    try:
        with _directory(root / "projects") as fd:
            return _names(fd)[0]
    except OSError:
        return []


def _git(fd):
    try:
        mode = os.stat(".git", dir_fd=fd, follow_symlinks=False).st_mode
        return stat.S_ISDIR(mode) or stat.S_ISREG(mode)
    except OSError:
        return False


class FolderPicker:
    def __init__(self, home):
        self.home = home.resolve()

    def _path(self, relative):
        parts = relative.split("/") if relative else []
        if any(not part or not _visible(part) for part in parts):
            raise ValueError("Expected a visible directory relative to home.")
        return self.home.joinpath(*parts)

    def select(self, relative):
        path = self._path(relative)
        with _directory(path):
            return path

    def status(self, path):
        if not path.is_relative_to(self.home):
            return "Ev dizini dışında"
        try:
            relative = "" if path == self.home else path.relative_to(self.home).as_posix()
            self.select(relative)
        except (ValueError, OSError):
            return "Dizin bulunamadı veya erişilemiyor"
        return ""

    def browse(self, relative, *, before="", after=""):
        cursor = before or after
        if cursor and ("/" in cursor or not _visible(cursor)):
            raise ValueError("Expected a visible folder name.")
        path = self._path(relative)
        folders = []
        with _directory(path) as fd:
            names, previous, next_page = _names(fd, before=before, after=after)
            for name in names:
                try:
                    child = os.open(name, _DIRECTORY_FLAGS, dir_fd=fd)
                except OSError:
                    continue
                try:
                    folders.append((name, f"{relative}/{name}" if relative else name, _git(child)))
                finally:
                    os.close(child)
            git = _git(fd)
        parts = path.relative_to(self.home).parts
        crumbs = [(part, "/".join(parts[:index])) for index, part in enumerate(parts, start=1)]
        return {
            "relative": relative, "crumbs": crumbs, "folders": folders, "git": git,
            "previous": previous, "next": next_page,
        }
