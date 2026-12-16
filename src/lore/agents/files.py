"""Safe, idempotent edits of agent configuration files."""

import difflib
import glob
import json
import os
import re
import tempfile
import tomllib
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

try:
    import fcntl
except ImportError:  # not available on Windows
    fcntl = None

from lore.agent_rule import BEGIN, END, block

from .jsonedit import JsonEditError as ConfigError
from .jsonedit import append, delete, put

TOML_BEGIN = "# lore:begin (managed by `lore agents`; edits here are overwritten)"
TOML_END = "# lore:end"
_OURS = re.compile(r"-m lore\.hook\b|(?:^|[/\s'\"])lore-hook(?:[\s'\"]|$)")


@dataclass(frozen=True)
class Component:
    """One managed part of one file. `add` and `remove` map file text to file text."""

    name: str
    path: Path
    add: Callable[[str | None], str]
    remove: Callable[[str | None], str]
    mode: int = 0o600
    secret: bool = False  # the file holds the token, so it is always made 0600


@dataclass(frozen=True)
class Change:
    component: Component
    before: str | None
    after: str | None  # None deletes the file


_FENCE = re.compile(r" {0,3}(```|~~~)")


def _span(text: str, begin: str, end: str, *, fences: bool = True) -> tuple[int, int] | None:
    """Find the managed block. Markers count only as whole lines outside code fences."""
    starts, ends, fenced, offset = [], [], False, 0
    for line in text.splitlines(keepends=True):
        bare = line.rstrip("\r\n")
        if bare == begin:
            starts.append((offset, fenced))
        elif bare == end:
            ends.append((offset + len(line), fenced))
        elif fences and _FENCE.match(line):
            fenced = not fenced
        offset += len(line)
    if not starts and not ends:
        return None
    if (len(starts), len(ends)) != (1, 1) or starts[0][1] or ends[0][1] or (
        starts[0][0] >= ends[0][0]
    ):
        raise ConfigError(
            "The Lore block markers are malformed, duplicated, or inside a code fence; "
            "fix or remove them by hand."
        )
    return starts[0][0], ends[0][0]


def add_block(
    text: str | None, managed: str, begin: str, end: str, *, fences: bool = True
) -> str:
    text = text or ""
    if span := _span(text, begin, end, fences=fences):
        return text[: span[0]] + managed + text[span[1] :]
    if not text:
        return managed
    separator = "" if text.endswith("\n\n") else "\n" if text.endswith("\n") else "\n\n"
    return text + separator + managed


def remove_block(text: str | None, begin: str, end: str, *, fences: bool = True) -> str:
    text = text or ""
    span = _span(text, begin, end, fences=fences)
    if span is None:
        return text
    before, after = text[: span[0]], text[span[1] :]
    if before.endswith("\n\n") and (not after or after.startswith("\n")):
        before = before[:-1]  # drop the blank separator that install added
    return before + after


def markdown(path: Path, name: str = "instructions") -> Component:
    return Component(
        name,
        path,
        lambda text: add_block(text, block(), BEGIN, END),
        lambda text: remove_block(text, BEGIN, END),
        0o644,
    )


def _json_data(text: str | None) -> dict:
    if text is None or not text.strip():
        return {}
    try:
        data = json.loads(text)
    except ValueError:
        raise ConfigError("The file is not valid JSON.") from None
    if not isinstance(data, dict):
        raise ConfigError("The JSON file must contain an object.")
    return data


def json_entry(
    path: Path, name: str, key: list[str], entry: dict, *, secret: bool = False
) -> Component:
    """Own the value at `key` (a path of object keys) in a JSON file."""

    def add(text):
        _json_data(text)
        return put(text or "", key, entry)

    def remove(text):
        return delete(text, key) if text and text.strip() else text or ""

    return Component(name, path, add, remove, secret=secret)


def _ours(handler) -> bool:
    return isinstance(handler, dict) and bool(_OURS.search(str(handler.get("command", ""))))


def _handlers(group) -> list | None:
    handlers = group.get("hooks") if isinstance(group, dict) else None
    return handlers if isinstance(handlers, list) else None


def _positions(data: dict, event: str) -> tuple[list | None, list[tuple[int, int]]]:
    hooks = data.get("hooks", {})
    if not isinstance(hooks, dict):
        raise ConfigError("`hooks` must be a JSON object.")
    groups = hooks.get(event)
    if groups is not None and not isinstance(groups, list):
        raise ConfigError(f"`hooks.{event}` must be a JSON array.")
    found = [(g, h) for g, group in enumerate(groups or []) for h, item in
             enumerate(_handlers(group) or []) if _ours(item)]
    return groups, found


def json_hook(path: Path, event: str, matcher: str, handler: dict) -> Component:
    """Own the Lore handler of a Claude Code or Codex `{"hooks": {Event: [group]}}` file."""
    base = ["hooks", event]

    def add(text):
        groups, found = _positions(_json_data(text), event)
        text = text or ""
        if not found:
            group = {"matcher": matcher, "hooks": [handler]}
            return append(text, base, group) if groups is not None else put(text, base, [group])
        first_group, first_handler = found[0]
        by_group: dict[int, list[int]] = {}
        for g, h in found:
            by_group.setdefault(g, []).append(h)
        for g in sorted(by_group, reverse=True):  # later items first keeps indexes valid
            mine = by_group[g]
            if g != first_group and len(mine) == len(groups[g]["hooks"]):
                text = delete(text, [*base, g])
                continue
            for h in reversed(mine[1:] if g == first_group else mine):
                text = delete(text, [*base, g, "hooks", h], prune=False)
        text = put(text, [*base, first_group, "hooks", first_handler], handler)
        if all(_ours(item) for item in groups[first_group]["hooks"]):
            text = put(text, [*base, first_group, "matcher"], matcher)
        return text

    def remove(text):
        if not text or not text.strip():
            return text or ""
        groups, found = _positions(_json_data(text), event)
        for g in sorted({g for g, _ in found}, reverse=True):
            mine = [h for gg, h in found if gg == g]
            if len(mine) == len(groups[g]["hooks"]):
                text = delete(text, [*base, g])
            else:
                for h in reversed(mine):
                    text = delete(text, [*base, g, "hooks", h], prune=False)
        return text

    return Component("hook", path, add, remove)


def _split_block(text: str, table: str) -> tuple[str, str]:
    """Move tables that another program wrote inside our markers back outside them.

    Codex rewrites its own config and appends tables before trailing comments, which puts
    them between the Lore markers. Returns the text with a clean block and the moved part.
    """
    span = _span(text, TOML_BEGIN, TOML_END, fences=False)
    if span is None:
        return text, ""
    lines = text[span[0] : span[1]].splitlines(keepends=True)
    for index, line in enumerate(lines[1:-1], 1):
        header = line.strip()
        if header.startswith("[") and header != f"[{table}]" and not header.startswith(
            f"[{table}."
        ):
            while not lines[index - 1].strip():  # blank separator belongs to the other table
                index -= 1
            own = "".join(lines[:index]) + lines[-1]
            foreign = "".join(lines[index:-1])
            return text[: span[0]] + own + foreign + text[span[1] :], foreign
    return text, ""


def toml_block(path: Path, name: str, table: str, body: str) -> Component:
    """Own a marked block that defines `table` (for example `mcp_servers.lore`)."""
    managed = f"{TOML_BEGIN}\n[{table}]\n{body}\n{TOML_END}\n"

    def validate(text: str) -> None:
        try:
            tomllib.loads(text)
        except tomllib.TOMLDecodeError:
            raise ConfigError("The file is not valid TOML.") from None

    def add(text):
        original = text or ""
        text, foreign = _split_block(original, table)
        rest = remove_block(text, TOML_BEGIN, TOML_END, fences=False)
        validate(rest)
        found = tomllib.loads(rest)
        for part in table.split("."):
            found = found.get(part, {}) if isinstance(found, dict) else {}
        if found:
            raise ConfigError(f"[{table}] already exists and is not managed by Lore.")
        result = add_block(text, managed, TOML_BEGIN, TOML_END, fences=False)
        validate(result)
        # A correct block with foreign tables inside is installed; do not rewrite the file.
        return original if foreign and result == text else result

    def remove(text):
        clean, _ = _split_block(text or "", table)
        return remove_block(clean, TOML_BEGIN, TOML_END, fences=False)

    return Component(name, path, add, remove)


def script(path: Path, content: str) -> Component:
    """A small executable file that Lore owns completely."""
    return Component("helper", path, lambda text: content, lambda text: "", 0o700)


def read(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except (UnicodeDecodeError, IsADirectoryError):
        raise ConfigError(f"{path} cannot be read as UTF-8 text.") from None


def _same(left: str, right: str, path: Path) -> bool:
    if left == right:
        return True
    try:
        return path.suffix == ".json" and json.loads(left) == json.loads(right)
    except ValueError:
        return False


def is_empty(text: str, path: Path) -> bool:
    if not text.strip():
        return True
    try:
        return path.suffix == ".json" and json.loads(text) == {}
    except ValueError:
        return False


def plan(
    components: list[Component], *, install: bool, owned: frozenset[str] = frozenset()
) -> list[Change]:
    """Compute the edits. A file is deleted only if Lore created it (`owned`) and it is a
    plain file with nothing of the user's left."""
    changes = []
    for component in components:
        before = read(component.path)
        after = (component.add if install else component.remove)(before)
        if _same(after, before or "", component.path):
            continue
        if (
            not install
            and is_empty(after, component.path)
            and str(component.path) in owned
            and not component.path.is_symlink()
        ):
            after = None
        changes.append(Change(component, before, after))
    return changes


def state(component: Component) -> str:
    text = read(component.path)
    if _same(component.add(text), text or "", component.path):
        return "installed"
    return "missing" if _same(component.remove(text), text or "", component.path) else "drifted"


_BEARER = re.compile(r"(?i)(bearer\s+)[A-Za-z0-9._~+/=-]{6,}")
_FIELD = re.compile(
    r"""(?i)(["']?(?:authorization|token|secret|password|api[_-]?key)["']?\s*[:=]\s*["'])"""
    r"""[^"'\n]*(["'])"""
)


def redact(text: str, token: str | None = None) -> str:
    """Hide the token and anything that looks like a credential in text shown to the user."""
    if token:
        text = text.replace(token, "<token>")
    return _BEARER.sub(r"\1<token>", _FIELD.sub(r"\1<token>\2", text))


def diff(change: Change, redact: Callable[[str], str]) -> str:
    before = redact(change.before or "").splitlines(keepends=True)
    after = redact(change.after or "").splitlines(keepends=True)
    name = str(change.component.path)
    return "".join(
        difflib.unified_diff(
            before, after, "/dev/null" if change.before is None else name,
            "/dev/null" if change.after is None else name,
        )
    )


_KEEP_BACKUPS = 5


def _backup(path: Path) -> Path:
    """Copy `path` to a new private file; never create it wider than 0600."""
    data = path.read_bytes()
    mode = (path.stat().st_mode & 0o600) or 0o400
    stamp = datetime.now().strftime("%Y%m%dT%H%M%S")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    for number in range(1000):
        target = path.with_name(f"{path.name}.lore-bak-{stamp}" + (f"-{number}" if number else ""))
        try:
            descriptor = os.open(target, flags, 0o600)
        except FileExistsError:
            continue
        with os.fdopen(descriptor, "wb") as file:
            file.write(data)
        os.chmod(target, mode)
        old = sorted(
            path.parent.glob(glob.escape(path.name) + ".lore-bak-*"),
            key=lambda item: (item.stat().st_mtime_ns, item.name),
        )
        for stale in old[:-_KEEP_BACKUPS]:
            stale.unlink(missing_ok=True)
        return target
    raise ConfigError("Could not create a unique backup name.")


@contextmanager
def _locked(lock: Path | None):
    if lock is None or fcntl is None:
        yield
        return
    lock.parent.mkdir(parents=True, exist_ok=True)
    with open(lock, "a") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def _apply_one(change: Change) -> Path | None:
    path = change.component.path
    target = path.resolve() if path.is_symlink() else path
    if read(target) != change.before:
        raise ConfigError(
            f"{path} changed while Lore was preparing the change; nothing was written for it."
        )
    backup = _backup(target) if change.before is not None else None
    if change.after is None:
        target.unlink()
        return backup
    target.parent.mkdir(parents=True, exist_ok=True)
    mode = target.stat().st_mode & 0o777 if change.before is not None else change.component.mode
    if change.component.secret:
        mode = 0o600
    with tempfile.NamedTemporaryFile(
        "w", encoding="utf-8", dir=target.parent, prefix=".lore-", delete=False
    ) as file:
        temporary = Path(file.name)
        try:
            file.write(change.after)
            file.flush()
            os.fsync(file.fileno())
            file.close()
            os.chmod(temporary, mode)
            os.replace(temporary, target)
        finally:
            temporary.unlink(missing_ok=True)
    return backup


def apply(
    changes: list[Change], lock: Path | None = None
) -> list[tuple[Change, Path | None, str | None]]:
    """Write each change under a lock. A file that changed since `plan` is skipped."""
    results = []
    with _locked(lock):
        for change in changes:
            try:
                results.append((change, _apply_one(change), None))
            except (ConfigError, OSError) as error:
                results.append((change, None, str(error)))
    return results
