"""Edit a JSON text in place: change one value and leave every other byte untouched."""

import json
import re
from json.decoder import scanstring

_DECODER = json.JSONDecoder()
_SPACE = " \t\r\n"


class JsonEditError(ValueError):
    pass


def _skip(text: str, index: int) -> int:
    while index < len(text) and text[index] in _SPACE:
        index += 1
    return index


def _items(text: str, start: int) -> tuple[list[tuple[str | int, int, int, int]], int]:
    """Return (key or index, item start, value start, value end) for each item and the close."""
    opener, closer = (("{", "}") if text[start] == "{" else ("[", "]"))
    items, index, position = [], _skip(text, start + 1), 0
    if text[index] == closer:
        return items, index
    while True:
        begin = index
        key: str | int = position
        if opener == "{":
            key, after = scanstring(text, index + 1)
            index = _skip(text, _skip(text, after) + 1)
        _, end = _DECODER.raw_decode(text, index)
        items.append((key, begin, index, end))
        position += 1
        index = _skip(text, end)
        if text[index] == closer:
            return items, index
        index = _skip(text, index + 1)


def _root(text: str) -> int:
    try:
        data = json.loads(text)
    except ValueError:
        raise JsonEditError("The file is not valid JSON.") from None
    if not isinstance(data, dict):
        raise JsonEditError("The JSON file must contain an object.")
    return _skip(text, 0)


def _find(text: str, path: list) -> tuple[int, int] | None:
    start = _root(text)
    span = (start, start)
    for step in path:
        if text[start] not in "{[":
            return None
        items, _ = _items(text, start)
        match = next((item for item in items if item[0] == step), None)
        if match is None:
            return None
        start, span = match[2], (match[2], match[3])
    return span


def _unit(text: str) -> str:
    match = re.search(r"\n([ \t]+)\S", text)
    return match.group(1) if match else "  "


def _line_indent(text: str, index: int) -> str:
    start = text.rfind("\n", 0, index) + 1
    prefix = text[start:index]
    return prefix if not prefix.strip() else re.match(r"[ \t]*", prefix).group()


def _render(text: str, value, indent: str) -> str:
    if "\n" not in text.strip():
        return json.dumps(value, ensure_ascii=False)
    body = json.dumps(value, indent=_unit(text), ensure_ascii=False)
    return body.replace("\n", "\n" + indent)


def _checked(result: str) -> str:
    try:
        json.loads(result)
    except ValueError:
        raise JsonEditError("The edit would produce invalid JSON.") from None
    return result


def put(text: str, path: list, value) -> str:
    """Set the value at `path`, creating missing objects. Other bytes stay the same."""
    if not text.strip():
        for step in reversed(path):
            value = {step: value} if isinstance(step, str) else [value]
        return json.dumps(value, indent=2, ensure_ascii=False) + "\n"
    found = _find(text, path)
    if found:
        indent = _line_indent(text, found[0])
        return _checked(text[: found[0]] + _render(text, value, indent) + text[found[1] :])
    depth = len(path) - 1
    while depth > 0 and _find(text, path[:depth]) is None:
        depth -= 1
    parent = _find(text, path[:depth]) if depth else (_root(text), 0)
    if text[parent[0]] != "{":
        raise JsonEditError(f"`{path[depth - 1]}` must be a JSON object.")
    for step in reversed(path[depth + 1 :]):
        value = {step: value}
    return _checked(_insert(text, parent[0], path[depth], value))


def append(text: str, path: list, value) -> str:
    found = _find(text, path)
    if found is None or text[found[0]] != "[":
        raise JsonEditError("Cannot append: the target is not a JSON array.")
    return _checked(_insert(text, found[0], None, value))


def _insert(text: str, start: int, key: str | None, value) -> str:
    items, close = _items(text, start)

    def entry(body: str) -> str:
        return body if key is None else f"{json.dumps(key)}: {body}"

    if "\n" not in text[start:close]:
        body = entry(json.dumps(value, ensure_ascii=False))
        if not items:
            return text[: start + 1] + body + text[close:]
        return text[: items[-1][3]] + ", " + body + text[items[-1][3] :]
    outer = _line_indent(text, close)
    indent = _line_indent(text, items[-1][1]) if items else outer + _unit(text)
    body = entry(_render(text, value, indent))
    if not items:
        return text[: start + 1] + f"\n{indent}{body}\n{outer}" + text[close:]
    return text[: items[-1][3]] + f",\n{indent}{body}" + text[items[-1][3] :]


def delete(text: str, path: list, *, prune: bool = True) -> str:
    """Remove the item at `path` (and parents it empties). Missing paths change nothing."""
    if not text.strip() or _find(text, path) is None:
        return text
    parent = _find(text, path[:-1]) if len(path) > 1 else (_root(text), 0)
    items, close = _items(text, parent[0])
    index = next(i for i, item in enumerate(items) if item[0] == path[-1])
    if len(items) == 1:
        result = text[: parent[0] + 1] + text[close:]
    elif index + 1 < len(items):
        result = text[: items[index][1]] + text[items[index + 1][1] :]
    else:
        result = text[: items[index - 1][3]] + text[items[index][3] :]
    if prune and len(items) == 1 and len(path) > 1:
        return delete(result, path[:-1], prune=True)
    return _checked(result)
