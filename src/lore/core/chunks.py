"""Split Markdown sections into model-sized passages."""

import re
from collections.abc import Callable, Iterator
from dataclasses import dataclass

_HEADING = re.compile(r"^ {0,3}(#{1,6})[ \t]+(.+?)[ \t]*#*[ \t]*$")
_SETEXT = re.compile(r"^ {0,3}(=+|-+)[ \t]*$")
_FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")


@dataclass(frozen=True)
class Chunk:
    note_id: str
    index: int
    heading: tuple[str, ...]
    text: str


def _sections(body: str) -> Iterator[tuple[tuple[str, ...], str]]:
    headings: dict[int, str] = {}
    lines = []
    fence = ""
    for line in body.splitlines():
        if marker := _FENCE.match(line):
            if not fence:
                fence = marker[1]
            elif marker[1].startswith(fence) and not marker[2].strip():
                fence = ""
            lines.append(line)
            continue
        heading = _HEADING.match(line) if not fence else None
        underline = _SETEXT.match(line) if not fence and lines and lines[-1].strip() else None
        if heading or underline:
            level, title = (
                (len(heading[1]), heading[2]) if heading else
                (1 if underline[1][0] == "=" else 2, lines.pop().strip())
            )
            yield tuple(headings.values()), "\n".join(lines).strip()
            headings = {key: value for key, value in headings.items() if key < level}
            headings[level] = title
            lines.clear()
        else:
            lines.append(line)
    yield tuple(headings.values()), "\n".join(lines).strip()


def _fit(text: str, budget: int, count: Callable[[str], int]) -> Iterator[str]:
    while text:
        if count(text) <= budget:
            yield text
            return
        low, high = 1, len(text)
        while low < high:
            middle = (low + high + 1) // 2
            if count(text[:middle]) <= budget:
                low = middle
            else:
                high = middle - 1
        # Prefer a word or line boundary within the available space.
        boundary = max(text.rfind(" ", 0, low + 1), text.rfind("\n", 0, low + 1))
        end = boundary if boundary > low // 2 else low
        yield text[:end].strip()
        text = text[end:].lstrip()


def chunk_note(
    note_id: str, title: str, tags: list[str], body: str, count: Callable[[str], int],
    *, limit: int,
) -> Iterator[Chunk]:
    prefix = "\n".join(filter(None, (title, ", ".join(tags))))
    index = 0
    for heading, section in _sections(body):
        if not section and body.strip() and not heading:
            continue
        header = "\n".join(filter(None, (prefix, " > ".join(heading))))
        header = next(_fit(header, limit // 3, count), "")
        if header:
            header += "\n\n"
        budget = limit - count(header) - 2
        pending = ""
        for paragraph in re.split(r"\n[ \t]*\n+", section):
            for part in _fit(paragraph.strip(), budget, count):
                combined = f"{pending}\n\n{part}" if pending else part
                if pending and count(header + combined) > limit:
                    yield Chunk(note_id, index, heading, header + pending)
                    index += 1
                    combined = part
                pending = combined
        yield Chunk(note_id, index, heading, (header + pending).strip())
        index += 1
