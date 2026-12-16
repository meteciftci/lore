"""Store Markdown records and guard changes with content revisions."""

import ctypes
import errno
import hashlib
import os
import re
import stat
import sys
import unicodedata
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import replace
from pathlib import Path
from threading import Lock
from uuid import uuid4
from weakref import WeakValueDictionary

from lore.config import validate_data_root

from .privacy import validate_record_write
from .records import Record, parse, serialize, timestamp, validate_note_fields


class UnsafePathError(ValueError):
    pass


class ConflictError(ValueError):
    pass


class NoteTooLargeError(ValueError):
    pass


class ProtectedFolderError(UnsafePathError):
    pass


class FolderNotEmptyError(ValueError):
    pass


_LAYOUT = (
    "personal",
    "projects",
    "knowledge",
    "people",
    "inbox/review",
    "daily",
    "archive",
    ".trash",
)
_BUILTIN_FOLDERS = {Path(directory).parts[0] for directory in _LAYOUT}
_INACTIVE = {"archive", ".trash"}
_PROJECT_TYPES = {"decision": "decisions", "session": "sessions"}
_FOLDERS = {
    "profile": "personal",
    "preference": "personal",
    "person": "people",
    "knowledge": "knowledge",
    "solution": "knowledge",
}
_LOCKS = WeakValueDictionary()
_LOCKS_GUARD = Lock()
_TURKISH_CASE = str.maketrans("İI", "iı")


def _note_lock(path: Path):
    with _LOCKS_GUARD:
        if (lock := _LOCKS.get(path)) is None:
            lock = Lock()
            _LOCKS[path] = lock
        return lock


def _slug(title: str) -> str:
    lower = unicodedata.normalize("NFC", title).translate(_TURKISH_CASE).lower()
    name = (
        re.sub(r"[^\w]+", "-", lower.replace("\u0307", "")).strip("-_")[:80].rstrip("-") or "note"
    )
    if getattr(os.path, "isreserved", lambda _: False)(f"{name}.md"):
        return f"note-{name}"
    return name


def _rename_directory(source_parent: int, source: str, target_parent: int, target: str) -> None:
    # Unlike os.rename, these operations reject even an empty existing target atomically.
    # Linux has renameat2(RENAME_NOREPLACE); macOS has renameatx_np(RENAME_EXCL).
    name, exclusive = (
        ("renameatx_np", 0x4) if sys.platform == "darwin" else ("renameat2", 0x1)
    )
    try:
        rename = getattr(ctypes.CDLL(None, use_errno=True), name)
    except AttributeError:
        raise OSError(errno.ENOSYS, "Exclusive directory renames are unavailable.") from None
    rename.argtypes = (ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint)
    rename.restype = ctypes.c_int
    if rename(source_parent, os.fsencode(source), target_parent, os.fsencode(target),
              exclusive) != 0:
        code = ctypes.get_errno()
        raise OSError(code, os.strerror(code))


class Store:
    def __init__(self, root: str | Path, *, create: bool = True):
        self.root = Path(root).expanduser().resolve()
        validate_data_root(self.root)
        if create:
            for directory in _LAYOUT:
                self._path(directory).mkdir(parents=True, exist_ok=True)

    def relative_path(self, path: str | Path) -> Path:
        raw = os.fspath(path)
        relative = Path(raw)
        if (
            relative.anchor
            or (os.sep != "\\" and "\\" in raw)
            or (os.name == "nt" and ":" in raw)
            or "\0" in raw
            or ".." in relative.parts
            or not relative.parts
            or getattr(os.path, "isreserved", lambda _: False)(raw)
        ):
            raise UnsafePathError("Expected a safe path relative to the data root.")
        return relative

    def _path(self, path: str | Path) -> Path:
        relative = self.relative_path(path)
        absolute = self.root
        if absolute.is_symlink() or absolute.resolve() != absolute:
            raise UnsafePathError("The data root cannot be replaced with a symlink.")
        for part in relative.parts:
            absolute /= part
            if absolute.is_symlink() or absolute.is_junction():
                raise UnsafePathError("Symlinks and junctions are not allowed in note paths.")
        return absolute

    def note_path(self, path: str | Path) -> Path:
        absolute = self._path(path)
        if absolute.suffix.lower() != ".md":
            raise UnsafePathError("Note paths must end in .md.")
        return absolute

    def active_paths(self, prefix: Path | None = None) -> Iterator[Path]:
        yield from self.note_paths(prefix, include_inactive=False)

    def note_paths(
        self, prefix: Path | None = None, *, include_inactive=True, on_directory=None,
    ) -> Iterator[Path]:
        if not include_inactive and prefix is not None and prefix.parts[0].lower() in _INACTIVE:
            return
        start = self._path(prefix) if prefix is not None else self.root
        if self.root.resolve() != self.root:
            return
        if start.is_file():
            if start.suffix.lower() == ".md":
                yield start.relative_to(self.root)
            return

        def on_error(error):
            if not isinstance(error, (FileNotFoundError, NotADirectoryError)):
                raise error

        for directory, folders, files in start.walk(on_error=on_error):
            if on_directory is not None and directory != self.root:
                on_directory(directory.relative_to(self.root))
            folders[:] = [
                name
                for name in folders
                if (include_inactive or directory != self.root or name.lower() not in _INACTIVE)
                and not (directory / name).is_symlink()
                and not (directory / name).is_junction()
            ]
            for name in files:
                candidate = directory / name
                if candidate.suffix.lower() == ".md" and not candidate.is_symlink():
                    yield candidate.relative_to(self.root)

    @contextmanager
    def _directory(self, relative: Path, *, create: bool = False):
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        fd = os.open(self.root.anchor, flags)
        try:
            for index, part in enumerate((*self.root.parts[1:], *relative.parts)):
                if create and index >= len(self.root.parts) - 1:
                    try:
                        os.mkdir(part, dir_fd=fd)
                    except FileExistsError:
                        pass
                try:
                    child = os.open(part, flags, dir_fd=fd)
                except NotADirectoryError:
                    raise UnsafePathError("Expected a directory without symlinks.") from None
                os.close(fd)
                fd = child
            yield fd
        finally:
            os.close(fd)

    def create_folder(self, path: str | Path) -> Path:
        relative = self.relative_path(path)
        with self._directory(relative.parent) as parent:
            os.mkdir(relative.name, dir_fd=parent)
        return relative

    def _editable_folder(self, path: str | Path) -> Path:
        relative = self.relative_path(path)
        parts = tuple(part.casefold() for part in relative.parts)
        if (parts[0] in _INACTIVE or parts[:2] == ("inbox", "review")
                or len(parts) == 1 and parts[0] in _BUILTIN_FOLDERS):
            raise ProtectedFolderError("Lore's built-in folders are protected.")
        return relative

    def can_edit_folder(self, path: str | Path) -> bool:
        try:
            with self._directory(self._editable_folder(path)):
                return True
        except (OSError, UnsafePathError):
            return False

    def delete_folder(self, path: str | Path) -> Path:
        relative = self._editable_folder(path)
        with self._directory(relative.parent) as parent:
            try:
                os.rmdir(relative.name, dir_fd=parent)
            except OSError as error:
                if error.errno in {errno.ENOTEMPTY, errno.EEXIST}:
                    raise FolderNotEmptyError("Only empty folders can be deleted.") from None
                raise
        return relative

    def move_folder(self, path: str | Path, destination: str | Path) -> Path:
        source = self._editable_folder(path)
        target = self._editable_folder(destination)
        if target.is_relative_to(source):
            raise UnsafePathError("A folder cannot be moved into itself.")
        with self._directory(source.parent) as old_parent, self._directory(target.parent) as new_parent:
            info = os.stat(source.name, dir_fd=old_parent, follow_symlinks=False)
            if not stat.S_ISDIR(info.st_mode):
                raise UnsafePathError("Expected a directory without symlinks.")
            _rename_directory(old_parent, source.name, new_parent, target.name)
        return target

    def read_bytes(self, path: str | Path, *, limit: int | None = None) -> tuple[bytes, os.stat_result]:
        relative = self.relative_path(path)
        self.note_path(relative)
        with self._directory(relative.parent) as parent:
            return self._read_at(parent, relative.name, limit=limit)

    @staticmethod
    def _read_at(parent: int, name: str, *, limit: int | None = None) -> tuple[bytes, os.stat_result]:
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
        with os.fdopen(os.open(name, flags, dir_fd=parent), "rb") as file:
            info = os.fstat(file.fileno())
            if not stat.S_ISREG(info.st_mode):
                raise FileNotFoundError("Note is missing or is not a regular file.")
            data = file.read() if limit is None else file.read(limit + 1)
            if limit is not None and len(data) > limit:
                raise NoteTooLargeError("The note exceeds the archive size limit.")
            return data, info

    def read(
        self, path: str | Path, *, check_secrets: bool = False, limit: int | None = None,
    ) -> Record:
        data, _ = self.read_bytes(path, limit=limit)
        record = parse(data, self.relative_path(path))
        if check_secrets:
            validate_record_write(data.decode("utf-8"), record.visibility)
        return record

    def _write(
        self,
        path: Path,
        data: bytes,
        *,
        expected_revision: str | None = None,
        read_limit: int | None = None,
    ) -> None:
        self.note_path(path)
        with self._directory(path.parent, create=True) as parent:
            self._write_at(
                parent, path.name, data, expected_revision=expected_revision, read_limit=read_limit,
            )

    def _write_at(self, parent, name, data, *, expected_revision=None, overwrite=False,
                  read_limit=None):
        temporary = f".lore-{uuid4().hex}.tmp"
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
        fd = os.open(temporary, flags, 0o600, dir_fd=parent)
        try:
            with os.fdopen(fd, "wb") as file:
                file.write(data)
                file.flush()
                os.fsync(file.fileno())
            if expected_revision is None and not overwrite:
                os.link(temporary, name, src_dir_fd=parent, dst_dir_fd=parent)
            else:
                if expected_revision is not None:
                    self._verify_revision(
                        self._read_at(parent, name, limit=read_limit)[0], expected_revision,
                    )
                os.replace(temporary, name, src_dir_fd=parent, dst_dir_fd=parent)
        finally:
            try:
                os.unlink(temporary, dir_fd=parent)
            except FileNotFoundError:
                pass

    @staticmethod
    def _verify_revision(data, expected_revision):
        if hashlib.sha256(data).hexdigest() != expected_revision:
            raise ConflictError("The note changed since it was read.")
        return data

    def _check_revision(self, path: Path, expected_revision: str, *, limit=None) -> bytes:
        try:
            data, _ = self.read_bytes(path, limit=limit)
        except FileNotFoundError:
            raise ConflictError("The note no longer exists.") from None
        return self._verify_revision(data, expected_revision)

    def create(
        self,
        title: str,
        type: str = "note",
        content: str = "",
        *,
        project: str | None = None,
        directory: str | Path | None = None,
        **fields,
    ) -> Record:
        validate_note_fields(title=title, session_id=fields.get("session_id"))
        now = timestamp()
        metadata = {
            "id": str(uuid4()),
            "title": title,
            "type": type,
            "project": project,
            "status": fields.get("status", "unverified"),
            "source": fields.get("source", "user"),
            "created": now,
            "updated": now,
            "tags": fields.get("tags", []),
            "visibility": fields.get("visibility", "normal"),
            "pinned": fields.get("pinned", False),
        }
        metadata.update({key: value for key, value in fields.items() if key not in metadata})
        data = serialize(metadata, content)
        validate_record_write(data.decode("utf-8"), metadata["visibility"])
        if directory is None:
            if project:
                project_path = self.relative_path(project)
                if len(project_path.parts) != 1:
                    raise UnsafePathError("A project must be a single directory name.")
                directory = Path("projects") / project_path / _PROJECT_TYPES.get(type, "notes")
            else:
                directory = _FOLDERS.get(type, "inbox")
        folder = self.relative_path(directory)
        stem = _slug(title)
        number = 1
        while True:
            path = folder / (f"{stem}.md" if number == 1 else f"{stem}-{number}.md")
            with _note_lock(self.note_path(path)):
                try:
                    self._write(path, data)
                except FileExistsError:
                    if not self.note_path(path).exists():
                        raise
                else:
                    return replace(parse(data, path), collision=number > 1)
            number += 1

    def update(
        self,
        path: str | Path,
        *,
        expected_revision: str,
        content: str | None = None,
        edit_dates: bool = False,
        read_limit: int | None = None,
        **fields,
    ) -> Record:
        relative = self.relative_path(path)
        with _note_lock(self.note_path(relative)):
            record = parse(self._check_revision(relative, expected_revision, limit=read_limit),
                           relative)
            if "id" in fields or (not edit_dates and {"created", "updated"}.intersection(fields)):
                raise ValueError("Lore manages the id, created, and updated fields.")
            validate_note_fields(title=fields.get("title"), session_id=fields.get("session_id"))
            metadata = record.metadata | fields
            body = record.content if content is None else content
            if metadata == record.metadata and body == record.content:
                return record
            now = timestamp()
            defaults = {
                "id": str(uuid4()),
                "title": record.title,
                "type": "note",
                "project": None,
                "status": "unverified",
                "source": "user",
                "created": now,
                "updated": now,
                "tags": [],
                "visibility": "normal",
                "pinned": False,
            }
            if not metadata.get("id"):
                metadata["id"] = defaults["id"]
            metadata.update({key: value for key, value in defaults.items() if key not in metadata})
            if fields.get("updated") in (None, record.metadata.get("updated")):
                metadata["updated"] = now
            data = serialize(metadata, body)
            validate_record_write(data.decode("utf-8"), metadata["visibility"])
            self._write(relative, data, expected_revision=expected_revision, read_limit=read_limit)
            return parse(data, relative)

    def move(
        self,
        path: str | Path,
        destination: str | Path,
        *,
        expected_revision: str | None = None,
        metadata_changes: dict | None = None,
    ) -> Record:
        return self._move(
            path, destination, expected_revision=expected_revision, metadata_changes=metadata_changes
        )

    def _move(
        self,
        path: str | Path,
        destination: str | Path,
        *,
        expected_revision: str | None,
        metadata_changes: dict | None = None,
    ) -> Record:
        source_path = self.relative_path(path)
        target_path = self.relative_path(destination)
        source = self.note_path(source_path)
        target = self.note_path(target_path)
        with ExitStack() as stack:
            for name in sorted({source, target}):
                stack.enter_context(_note_lock(name))
            source_dir = stack.enter_context(self._directory(source_path.parent))
            try:
                data, _ = self._read_at(source_dir, source_path.name)
            except FileNotFoundError:
                if expected_revision is not None:
                    raise ConflictError("The note no longer exists.") from None
                raise
            if expected_revision is not None:
                self._verify_revision(data, expected_revision)
            record = parse(data, source_path)
            if source == target:
                return record
            destination_dir = stack.enter_context(self._directory(target_path.parent, create=True))
            revision = record.revision
            if metadata_changes is not None:
                metadata = record.metadata | metadata_changes
                if metadata.get("forgotten_reason") is None:
                    metadata.pop("forgotten_reason", None)
                metadata.update(id=record.id, title=record.title)
                data = serialize(metadata, record.content)
                validate_record_write(data.decode("utf-8"), record.visibility)
                record = parse(data, target_path)
                self._write_at(destination_dir, target_path.name, data)
            else:
                os.link(
                    source_path.name, target_path.name, src_dir_fd=source_dir,
                    dst_dir_fd=destination_dir, follow_symlinks=False,
                )
            try:
                self._verify_revision(self._read_at(source_dir, source_path.name)[0], revision)
                os.unlink(source_path.name, dir_fd=source_dir)
            except (OSError, ConflictError):
                os.unlink(target_path.name, dir_fd=destination_dir)
                raise
            return replace(record, path=target_path)

    def rename(
        self,
        path: str | Path,
        filename: str,
        *,
        expected_revision: str | None = None,
    ) -> Record:
        name = self.relative_path(filename)
        if len(name.parts) != 1:
            raise UnsafePathError("A file name cannot contain directories.")
        return self.move(
            path, self.relative_path(path).with_name(name.name), expected_revision=expected_revision
        )

    def soft_delete(
        self,
        path: str | Path,
        *,
        expected_revision: str | None = None,
        reason: str | None = None,
        metadata_changes: dict | None = None,
    ) -> Record:
        relative = self.relative_path(path)
        if relative.parts[0].lower() == ".trash":
            raise ValueError("The note is already in the trash.")
        forgotten = (metadata_changes or {}) | {"forgotten_at": timestamp(), "forgotten_reason": None}
        if reason is not None:
            forgotten["forgotten_reason"] = reason
        return self._move(
            relative,
            Path(".trash") / uuid4().hex / relative,
            expected_revision=expected_revision,
            metadata_changes=forgotten,
        )

    def restore(self, path: str | Path, *, expected_revision: str | None = None) -> Record:
        relative = self.relative_path(path)
        if relative.parts[0].lower() == ".trash" and len(relative.parts) > 2:
            original = Path(*relative.parts[2:])
        elif relative.parts[0].lower() == "archive" and len(relative.parts) > 1:
            original = Path(*relative.parts[1:])
        else:
            raise ValueError("The note must be in the trash or archive.")
        target = original
        number = 1
        while True:
            try:
                return self.move(relative, target, expected_revision=expected_revision)
            except FileExistsError:
                if not self.note_path(target).exists():
                    raise
                number += 1
                target = original.with_stem(f"{original.stem}-{number}")


    def delete_trashed(self, records: list[Record], on_delete) -> None:
        with ExitStack() as stack:
            paths = sorted((self.relative_path(record.path), record) for record in records)
            for path, _ in paths:
                if path.parts[0] != ".trash":
                    raise ValueError("Only trashed notes can be permanently deleted.")
                stack.enter_context(_note_lock(self.note_path(path)))
            ready = []
            for path, record in paths:
                parent = stack.enter_context(self._directory(path.parent))
                self._verify_revision(self._read_at(parent, path.name)[0], record.revision)
                ready.append((parent, path.name, record))
            for parent, name, record in ready:
                os.unlink(name, dir_fd=parent)
                on_delete(record)
