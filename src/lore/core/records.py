"""Parse and serialize Markdown records without dropping custom metadata."""

import hashlib
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from uuid import NAMESPACE_URL, uuid5

import yaml

STATUSES = {"verified", "unverified", "superseded"}
WIKILINK = re.compile(r"\[\[([^\]\n]+)\]\]")
VISIBILITIES = {"normal", "private"}
FRONTMATTER = re.compile(
    r"\A\ufeff?---[ \t]*\r?\n(.*?)^---[ \t]*(?:\r?\n|\Z)", re.MULTILINE | re.DOTALL
)


def timestamp(value: datetime | None = None) -> str:
    return (value or datetime.now(UTC)).astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


@dataclass(frozen=True)
class Record:
    path: Path
    metadata: dict
    content: str
    revision: str
    has_frontmatter: bool
    collision: bool = False

    @property
    def id(self) -> str:
        return self.metadata.get("id") or str(uuid5(NAMESPACE_URL, self.path.as_posix()))

    @property
    def title(self) -> str:
        return self.metadata.get("title") or self.path.stem

    @property
    def visibility(self) -> str:
        return self.metadata.get("visibility", "normal")

    @property
    def pinned(self) -> bool:
        return self.metadata.get("pinned", False)


def validate_metadata(metadata: dict) -> None:
    if "pinned" in metadata and not isinstance(metadata["pinned"], bool):
        raise ValueError("Record field pinned must be a boolean.")
    for key in ("id", "title", "type", "project", "status", "visibility", "session_id"):
        if key in metadata and metadata[key] is not None and not isinstance(metadata[key], str):
            raise ValueError(f"Record field {key} must be a string.")
    if metadata.get("status", "unverified") not in STATUSES:
        raise ValueError("Record status must be verified, unverified, or superseded.")
    if metadata.get("visibility", "normal") not in VISIBILITIES:
        raise ValueError("Record visibility must be normal or private.")
    tags = metadata.get("tags")
    if tags is not None and (
        not isinstance(tags, list) or not all(isinstance(tag, str) for tag in tags)
    ):
        raise ValueError("Record tags must be a list of strings.")


def validate_note_fields(*, title: str | None = None, session_id: str | None = None) -> None:
    if title is not None and (not isinstance(title, str) or not title.strip()):
        raise ValueError("Record title must be a nonempty string.")
    if session_id is not None and (not isinstance(session_id, str) or not session_id.strip()):
        raise ValueError("Session ID must be a nonempty string.")


def parse(data: bytes, path: Path, *, revision: str | None = None) -> Record:
    text = data.decode("utf-8")
    match = FRONTMATTER.match(text)
    metadata = {}
    if match:
        loaded = yaml.safe_load(match[1])
        if loaded is not None and not isinstance(loaded, dict):
            raise ValueError("Record frontmatter must be a YAML mapping.")
        metadata = loaded or {}
        for key in ("created", "updated"):
            value = metadata.get(key)
            if isinstance(value, datetime) and value.tzinfo is not None:
                metadata[key] = timestamp(value)
        validate_metadata(metadata)
    metadata.setdefault("pinned", False)
    return Record(
        path,
        metadata,
        text[match.end() :] if match else text,
        revision or hashlib.sha256(data).hexdigest(),
        match is not None,
    )


def serialize(metadata: dict, content: str) -> bytes:
    validate_metadata(metadata)
    fields = yaml.safe_dump(metadata, sort_keys=False, allow_unicode=True)
    return f"---\n{fields}---\n{content}".encode()


def wiki_parts(value: str) -> tuple[str, str]:
    target, _, alias = value.partition("|")
    target = target.split("#", 1)[0].strip()
    return target, alias.strip() or target
