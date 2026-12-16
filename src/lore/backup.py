"""Create and restore versioned, verified snapshots of Markdown notes."""

import json
import os
import re
import stat
import tomllib
import zipfile
from contextlib import contextmanager
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from struct import Struct
from struct import error as StructError
from tempfile import NamedTemporaryFile
from uuid import uuid4
from zipfile import ZIP_DEFLATED, ZIP_STORED, BadZipFile, ZipFile
from zlib import MAX_WBITS, crc32, decompressobj
from zlib import error as CompressionError

from lore.config import Config, _toml_value, config_values, public_config
from lore.core.index import Index
from lore.core.store import Store
from lore.setup import write_new

_MANIFEST = "manifest.json"
_CONFIG = "config.toml"
_NAME = re.compile(r"lore-\d{8}T\d{12}Z-[0-9a-f]{8}\.zip")
_MAX_FILES = 100_000
_MAX_FILE = 64 * 1024**2
_MAX_TOTAL = 8 * 1024**3
_MAX_DIRECTORY = 64 * 1024**2
_CHUNK = 64 * 1024
_CENTRAL_HEADER = Struct("<4s24xHHH12x")
_LOCAL_HEADER = Struct("<4sHHHHHIIIHH")
_EXTRA_HEADER = Struct("<HH")
_ZIP64_SIZE = Struct("<Q")
_DESCRIPTOR = Struct("<III")
_ZIP64_DESCRIPTOR = Struct("<IQQ")


def backup_dir(config: Config) -> Path:
    directory = config.backup_dir
    if any(directory.is_relative_to(root) for root in (config.data_root, config.state_dir)):
        raise ValueError("The backup folder must be outside the data and state directories.")
    return directory


def _backups(config: Config) -> list[Path]:
    return sorted(
        (path for path in backup_dir(config).glob("lore-*.zip")
         if _NAME.fullmatch(path.name) and _is_backup(path)),
        reverse=True,
    )


def last_backup(config: Config) -> datetime | None:
    try:
        marker = config.state_dir / "last-backup"
        if not stat.S_ISREG(marker.lstat().st_mode):
            return None
        with marker.open("rb") as file:
            return datetime.fromisoformat(file.read(64).decode()).astimezone(UTC)
    except FileNotFoundError:
        try:
            backups = _backups(config)
            if backups:
                return datetime.strptime(
                    backups[0].name[5:27], "%Y%m%dT%H%M%S%fZ",
                ).replace(tzinfo=UTC)
        except (OSError, ValueError):
            pass
    except (OSError, ValueError):
        pass
    return None


def _config_bytes(path: Path | None) -> bytes:
    try:
        values = public_config(config_values(path)) if path else {}
    except FileNotFoundError:
        values = {}
    return "".join(f"{key} = {_toml_value(value)}\n" for key, value in values.items()).encode()


def _member_path(name: str) -> Path:
    path = Path(name)
    if (
        not name or name != path.as_posix() or path.is_absolute()
        or ".." in path.parts or "\\" in name or ":" in name or "\0" in name
    ):
        raise ValueError("The ZIP contains an unsafe member.")
    return path


def create_backup(config: Config, output: Path | None = None, *, prune: bool = False) -> Path:
    if not config.data_root.is_dir():
        raise ValueError("The data root is missing. Run lore init first.")
    created = datetime.now(UTC)
    directory = backup_dir(config) if output is None or prune else None
    if output is None:
        output = directory / f"lore-{created:%Y%m%dT%H%M%S%fZ}-{uuid4().hex[:8]}.zip"
    output = output.expanduser().absolute()
    if output.suffix.lower() != ".zip":
        raise ValueError("The backup output must end in .zip.")
    output.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    store = Store(config.data_root, create=False)
    hashes = {}
    total = 0
    with NamedTemporaryFile(dir=output.parent, delete=False) as file:
        temporary = Path(file.name)
        try:
            with ZipFile(file, "w", compression=ZIP_DEFLATED) as archive:
                files = [(path.as_posix(), path) for path in sorted(store.note_paths())]
                if len(files) + 2 > _MAX_FILES:
                    raise ValueError("Too many files for a Lore backup.")
                for name, path in files:
                    _member_path(name)
                    if path.parts[0] in {_MANIFEST, _CONFIG}:
                        raise ValueError("A note path conflicts with backup metadata.")
                for name, path in [(_CONFIG, None), *files]:
                    data = _config_bytes(config.config_path) if path is None else store.read_bytes(
                        path, limit=_MAX_FILE
                    )[0]
                    total += len(data)
                    if len(data) > _MAX_FILE or total > _MAX_TOTAL:
                        raise ValueError("The backup exceeds the archive size limit.")
                    archive.writestr(name, data)
                    hashes[name] = sha256(data).hexdigest()
                manifest = json.dumps({
                    "version": 1, "time": created.isoformat(),
                    "file_count": len(hashes), "sha256": hashes,
                }).encode()
                if len(manifest) > _MAX_FILE or total + len(manifest) > _MAX_TOTAL:
                    raise ValueError("The backup exceeds the archive size limit.")
                archive.writestr(_MANIFEST, manifest)
            file.flush()
            _check_directory(file)
            os.fsync(file.fileno())
            file.close()
            os.link(temporary, output)
        finally:
            temporary.unlink(missing_ok=True)
    config.state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=config.state_dir, delete=False) as file:
        temporary = Path(file.name)
        try:
            file.write(created.isoformat().encode())
            file.close()
            os.replace(temporary, config.state_dir / "last-backup")
        finally:
            temporary.unlink(missing_ok=True)
    if prune:
        for old in _backups(config)[config.backup_keep:]:
            old.unlink(missing_ok=True)
    return output


def _check_directory(source) -> None:
    # ZipFile eagerly loads the directory. Use the same ZIP/ZIP64 footer parser,
    # then traverse headers instead of trusting the footer's member count.
    footer = zipfile._EndRecData(source)
    if footer is None:
        raise BadZipFile("Missing ZIP footer.")
    size = footer[zipfile._ECD_SIZE]
    end = footer[zipfile._ECD_LOCATION]
    start = end - size
    if size > _MAX_DIRECTORY:
        raise ValueError("The ZIP exceeds the central directory size limit.")
    if start < 0:
        raise BadZipFile("Invalid ZIP directory offset.")
    source.seek(start)
    count = 0
    while source.tell() < end:
        count += 1
        if count > _MAX_FILES:
            raise ValueError("The ZIP exceeds the member count limit.")
        header = source.read(_CENTRAL_HEADER.size)
        if len(header) != _CENTRAL_HEADER.size:
            raise BadZipFile("Incomplete ZIP directory.")
        signature, name, extra, comment = _CENTRAL_HEADER.unpack(header)
        if signature != b"PK\x01\x02" or source.tell() + name + extra + comment > end:
            raise BadZipFile("Invalid ZIP directory entry.")
        source.seek(name + extra + comment, os.SEEK_CUR)
    if count != footer[zipfile._ECD_ENTRIES_TOTAL]:
        raise BadZipFile("The ZIP member count does not match its directory.")


def _local_zip64_sizes(source, length, size, compressed):
    fields = source.read(length)
    offset = 0
    while offset + _EXTRA_HEADER.size <= len(fields):
        kind, length = _EXTRA_HEADER.unpack_from(fields, offset)
        offset += _EXTRA_HEADER.size
        if kind == 1:
            data = fields[offset:offset + length]
            if size == 0xFFFFFFFF:
                size = _ZIP64_SIZE.unpack_from(data)[0]
                data = data[_ZIP64_SIZE.size:]
            if compressed == 0xFFFFFFFF:
                compressed = _ZIP64_SIZE.unpack_from(data)[0]
            return size, compressed
        offset += length
    raise BadZipFile("Missing ZIP64 sizes.")


def _member_chunks(archive: ZipFile, name: str, budget: int):
    item = archive.getinfo(name)
    if item.compress_type not in {ZIP_STORED, ZIP_DEFLATED}:
        raise BadZipFile("Unsupported ZIP member compression.")
    source = archive.fp
    # Preserve zipfile's name, header and overlap checks. Read the compressed
    # data ourselves because ZipExtFile stops at the declared uncompressed size.
    with archive.open(item):
        payload = source.tell()
    source.seek(item.header_offset)
    _, _, flags, method, _, _, checksum, compressed, size, name_size, extra_size = _LOCAL_HEADER.unpack(
        source.read(_LOCAL_HEADER.size)
    )
    if method != item.compress_type or flags != item.flag_bits:
        raise BadZipFile("ZIP member headers disagree.")
    descriptor = bool(flags & 8)
    zip64 = 0xFFFFFFFF in (size, compressed)
    if zip64:
        source.seek(name_size, os.SEEK_CUR)
        size, compressed = _local_zip64_sizes(source, extra_size, size, compressed)
    declared = (checksum, compressed, size)
    expected = (item.CRC, item.compress_size, item.file_size)
    if declared != expected and (
        not descriptor or any(value not in (0, wanted) for value, wanted in zip(declared, expected))
    ):
        raise ValueError("A ZIP member's declared size or checksum does not match its header.")
    source.seek(payload)
    decoder = decompressobj(-MAX_WBITS) if method == ZIP_DEFLATED else None
    remaining = item.compress_size
    produced = checksum = 0
    pending = b""
    limit = min(_MAX_FILE, budget)
    while remaining or pending or (decoder is not None and not decoder.eof):
        ceiling = min(_CHUNK, limit - produced + 1, item.file_size - produced + 1)
        if not pending and remaining:
            pending = source.read(min(remaining, ceiling if decoder is None else _CHUNK))
            if not pending:
                raise BadZipFile("Truncated ZIP member.")
            remaining -= len(pending)
        if decoder is None:
            chunk, pending = pending, b""
        else:
            chunk = decoder.decompress(pending, ceiling)
            pending = decoder.unconsumed_tail
            if decoder.unused_data or (decoder.eof and remaining):
                raise BadZipFile("Trailing data in compressed ZIP member.")
            if not (chunk or remaining or pending or decoder.eof):
                raise BadZipFile("Truncated compressed ZIP member.")
        produced += len(chunk)
        if produced > limit:
            raise ValueError("The ZIP exceeds the decompressed size limit.")
        if produced > item.file_size:
            raise ValueError("A ZIP member's declared size does not match its decompressed size.")
        checksum = crc32(chunk, checksum)
        yield chunk
    if produced != item.file_size or (decoder is not None and not decoder.eof):
        raise ValueError("A ZIP member's declared size does not match its decompressed size.")
    if checksum != item.CRC:
        raise BadZipFile("ZIP member checksum mismatch.")
    if descriptor:
        layout = _ZIP64_DESCRIPTOR if zip64 else _DESCRIPTOR
        data = source.read(layout.size + 4)
        offsets = (0, 4) if data.startswith(b"PK\x07\x08") else (0,)
        if not any(len(data) >= offset + layout.size
                   and layout.unpack_from(data, offset) == expected for offset in offsets):
            raise ValueError("A ZIP member's declared size or checksum does not match its descriptor.")


def _verify(archive: ZipFile) -> tuple[list[Path], dict[str, str]]:
    entries = archive.infolist()
    if len(entries) > _MAX_FILES or sum(item.file_size for item in entries) > _MAX_TOTAL:
        raise ValueError("The ZIP exceeds the archive limits.")
    if any(item.file_size > _MAX_FILE for item in entries):
        raise ValueError("A ZIP member exceeds the size limit.")
    names = set()
    offsets = set()
    notes = []
    for item in entries:
        name = item.orig_filename
        path = _member_path(name)
        if (
            item.is_dir() or name in names
            or stat.S_IFMT(item.external_attr >> 16) not in (0, stat.S_IFREG)
            or item.flag_bits & 1 or item.header_offset in offsets
            or item.compress_type not in {ZIP_STORED, ZIP_DEFLATED}
        ):
            raise ValueError("The ZIP contains an unsafe member.")
        names.add(name)
        offsets.add(item.header_offset)
        if name not in {_MANIFEST, _CONFIG}:
            if path.suffix.lower() != ".md":
                raise ValueError("The ZIP contains an unexpected member.")
            notes.append(path)
    if not {_MANIFEST, _CONFIG} <= names:
        raise ValueError("The ZIP is missing its manifest or configuration.")
    if any(parent.as_posix() in names for note in notes for parent in note.parents):
        raise ValueError("The ZIP contains conflicting paths.")
    manifest, budget = _read_manifest(archive, names)
    for name, digest in manifest["sha256"].items():
        computed = sha256()
        for chunk in _member_chunks(archive, name, budget):
            computed.update(chunk)
            budget -= len(chunk)
        if computed.hexdigest() != digest:
            raise ValueError("A backup file failed SHA-256 verification.")
    return notes, manifest["sha256"]


def _read_manifest(archive: ZipFile, names: set[str]) -> tuple[dict, int]:
    data = b"".join(_member_chunks(archive, _MANIFEST, _MAX_TOTAL))
    manifest = json.loads(data)
    if (
        not isinstance(manifest, dict) or type(manifest.get("version")) is not int
        or manifest["version"] != 1 or type(manifest.get("file_count")) is not int
        or manifest["file_count"] != len(names) - 1
        or not isinstance(manifest.get("sha256"), dict)
        or set(manifest["sha256"]) != names - {_MANIFEST}
        or not isinstance(manifest.get("time"), str)
        or datetime.fromisoformat(manifest["time"]).tzinfo is None
    ):
        raise ValueError("The backup manifest is invalid.")
    return manifest, _MAX_TOTAL - len(data)


def _read_verified(archive: ZipFile, name: str, hashes: dict[str, str]) -> bytes:
    data = b"".join(_member_chunks(archive, name, _MAX_TOTAL))
    if sha256(data).hexdigest() != hashes[name]:
        raise ValueError("A backup file failed SHA-256 verification.")
    return data


@contextmanager
def _open_archive(path: Path, *, nofollow: bool = False):
    def opener(name, flags):
        return os.open(name, flags | os.O_NOFOLLOW | os.O_NONBLOCK)

    with open(path, "rb", opener=opener if nofollow else None) as file:
        if nofollow and not stat.S_ISREG(os.fstat(file.fileno()).st_mode):
            raise BadZipFile("Expected a regular backup file.")
        _check_directory(file)
        with ZipFile(file) as archive:
            yield archive


def _is_backup(path: Path) -> bool:
    try:
        with _open_archive(path, nofollow=True) as archive:
            names = set(archive.namelist())
            if {_MANIFEST, _CONFIG} <= names and len(names) == len(archive.infolist()):
                manifest, _ = _read_manifest(archive, names)
                created = datetime.fromisoformat(manifest["time"]).astimezone(UTC)
                return path.name.startswith(f"lore-{created:%Y%m%dT%H%M%S%fZ}-")
    except (
        OSError, ValueError, BadZipFile, CompressionError, RuntimeError, StructError,
    ):
        pass
    return False


def restore_backup(
    config: Config, source: Path, target: Path | None = None, *,
    dry_run: bool = False, force: bool = False,
) -> int:
    root = target.expanduser().absolute() if target is not None else config.data_root
    if root.resolve() != root or (root.exists() and not root.is_dir()):
        raise ValueError("Restore target must be a directory without symlinks.")
    if root.is_relative_to(config.state_dir):
        raise ValueError("Restore target must be outside the state directory.")
    separate = root != config.data_root
    state = config.state_dir
    if separate:
        state = state / "restores" / sha256(os.fsencode(root)).hexdigest()
    Config(root, state)
    store = Store(root, create=False)
    try:
        with _open_archive(source.expanduser()) as archive:
            notes, hashes = _verify(archive)
            candidate = public_config(tomllib.loads(_read_verified(archive, _CONFIG, hashes).decode()))
            candidate.update(data_root=str(root), state_dir=str(state))
            config_data = "".join(
                f"{key} = {_toml_value(value)}\n" for key, value in candidate.items()
            ).encode()
            for note in notes:
                destination = store.note_path(note)
                if any(parent.exists() and not parent.is_dir() for parent in destination.parents):
                    raise ValueError("A restore destination has a parent that is not a directory.")
                if destination.exists() and (not force or not destination.is_file()):
                    raise ValueError("A note already exists. Use --force to replace existing notes.")
            if dry_run:
                return len(notes)
            root.mkdir(mode=0o700, parents=True, exist_ok=True)
            store = Store(root)
            for note in notes:
                data = _read_verified(archive, note.as_posix(), hashes)
                with store._directory(note.parent, create=True) as parent:
                    store._write_at(parent, note.name, data, overwrite=force)
            destination = root / _CONFIG if separate else config.config_path
            if destination is not None and not destination.exists():
                destination.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                try:
                    write_new(destination, config_data)
                except FileExistsError:
                    pass
    except (
        BadZipFile, CompressionError, EOFError, RuntimeError, TypeError, KeyError, StructError,
    ) as error:
        raise ValueError("The backup ZIP could not be read.") from error
    state.mkdir(mode=0o700, parents=True, exist_ok=True)
    Index(store, state).rebuild()
    return len(notes)
