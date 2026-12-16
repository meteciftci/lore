"""Check the release docs for broken links and unknown Lore CLI commands."""

import re
from collections import defaultdict
from contextlib import redirect_stderr, redirect_stdout
from functools import cache
from html.parser import HTMLParser
from io import StringIO
from itertools import pairwise
from pathlib import Path
from urllib.parse import unquote, urlsplit

from markdown_it import MarkdownIt

from lore.cli import main as lore_main

ROOT = Path(__file__).resolve().parents[1]
MARKDOWN = MarkdownIt("commonmark")
COMMAND = re.compile(
    r"(?<![\w.-])lore[ \t]+([a-z][\w-]*)(?:[ \t]+([a-z][\w-]*)(?:[ \t]+([a-z][\w-]*))?)?"
)
ACTION_GROUPS = {"agents", "service", "tools", "totp"}


class HTMLLinks(HTMLParser):
    def __init__(self):
        super().__init__()
        self.links = []
        self.anchors = set()

    def handle_starttag(self, tag, attrs):
        for name, value in attrs:
            if value is not None:
                if name in {"href", "src"}:
                    self.links.append(value)
                elif name == "id" or (tag == "a" and name == "name"):
                    self.anchors.add(value)


def walk(tokens):
    for token in tokens:
        yield token
        if token.children:
            yield from walk(token.children)


def markdown_items(source):
    tokens = MARKDOWN.parse(source)
    html = HTMLLinks()
    links = []
    for token in walk(tokens):
        if token.type in {"link_open", "image"}:
            links.append(token.attrGet("href" if token.type == "link_open" else "src"))
        elif token.type in {"html_inline", "html_block"}:
            html.feed(token.content)
    html.close()

    anchors = html.anchors
    headings = set()
    next_suffix = defaultdict(lambda: 1)
    for token, inline in pairwise(tokens):
        if token.type == "heading_open":
            title = "".join(child.content for child in inline.children if child.type in {
                "text", "code_inline", "image",
            })
            slug = re.sub(r"[^\w -]", "", title.lower()).replace(" ", "-")
            anchor = slug
            while anchor in headings:
                anchor = f"{slug}-{next_suffix[slug]}"
                next_suffix[slug] += 1
            headings.add(anchor)
    return links + html.links, anchors | headings


@cache
def cli_command_exists(command):
    # Pass arguments directly to argparse and put help last so invalid choices are rejected.
    with redirect_stdout(StringIO()), redirect_stderr(StringIO()):
        try:
            lore_main([*command, "--help"])
        except SystemExit as error:
            return error.code == 0
    return False


def check(root):
    docs = [root / name for name in ("README.md", "CHANGELOG.md", "CONTRIBUTING.md", "SECURITY.md")]
    docs += sorted((root / "docs" / "guide").rglob("*.md"))

    @cache
    def read_items(path):
        return markdown_items(path.read_text(encoding="utf-8"))

    errors = []
    for path in docs:
        label = path.relative_to(root)
        links, _ = read_items(path)
        for href in links:
            try:
                link = urlsplit(href)
            except ValueError:
                errors.append(f"{label}: invalid link {href}")
                continue
            if link.scheme or link.netloc:
                continue
            target = (path.parent / unquote(link.path)).resolve() if link.path else path
            if not target.exists():
                errors.append(f"{label}: missing link target {href}")
            elif (
                link.fragment and target.is_file() and target.suffix.lower() in {".md", ".html"}
                and unquote(link.fragment) not in read_items(target)[1]
            ):
                errors.append(f"{label}: missing link anchor {href}")
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
            for command, action, argument in COMMAND.findall(line):
                words = (command, action) if command in ACTION_GROUPS and action else (command,)
                if words == ("tools", "timer") and argument:
                    words += (argument,)
                if not cli_command_exists(words):
                    errors.append(f"{label}:{number}: unknown CLI command lore {' '.join(words)}")
    return errors


if __name__ == "__main__":
    failures = check(ROOT)
    if failures:
        print("\n".join(failures))
        raise SystemExit(1)
    print("Documentation links and Lore commands passed.")
