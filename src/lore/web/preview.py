"""Render inert CommonMark and resolve local wikilinks."""

from pathlib import PurePosixPath
from urllib.parse import unquote, urlencode, urlsplit

from markdown_it import MarkdownIt
from markupsafe import Markup

from lore.core.records import WIKILINK, wiki_parts


def _wiki(state, silent):
    match = WIKILINK.match(state.src, state.pos, state.posMax)
    if not match or state.linkLevel:
        return False
    if not silent:
        token = state.push("wikilink", "", 0)
        token.meta["target"], token.content = wiki_parts(match[1])
    state.pos = match.end()
    return True


def _safe_link(value):
    try:
        parsed = urlsplit(value)
    except ValueError:
        return False
    return parsed.scheme.lower() in {"", "http", "https", "mailto"} and not (
        not parsed.scheme and parsed.netloc
    ) and not any(c in value for c in "\\\r\n\t")


def _note_link(path):
    return "/editor?" + urlencode({"dosya": path})


def render_preview(record, find_targets):
    parent = PurePosixPath(record.path.parent)
    md = MarkdownIt("commonmark", {"html": False, "linkify": False, "maxNesting": 20})
    md.disable("image")
    md.validateLink = _safe_link
    md.inline.ruler.before("link", "wikilink", _wiki)
    tokens = md.parse(record.content)
    children = [child for token in tokens for child in token.children or []]
    targets = set()
    for token in children:
        if token.type == "wikilink":
            targets.add(token.meta["target"])
        elif token.type == "link_open":
            link = urlsplit(token.attrGet("href"))
            path = PurePosixPath(unquote(link.path))
            if (
                not link.scheme and not link.netloc and path.suffix.lower() == ".md"
                and not path.is_absolute() and ".." not in path.parts
            ):
                token.meta["target"] = str(parent / path)
                targets.add(token.meta["target"])
    resolved = find_targets(targets, parent) if targets else {}
    for token in children:
        if token.type == "link_open":
            if row := resolved.get(token.meta.get("target")):
                token.attrSet("href", _note_link(row["path"]))
            token.attrSet("rel", "noopener noreferrer")

    def wiki(tokens, index, options, env):
        token = tokens[index]
        if row := resolved.get(token.meta["target"]):
            marker = (
                Markup(' <span class="st st-sup">geçersiz</span>')
                if row["status"] == "superseded" else ""
            )
            return Markup('<a class="wiki" href="{}" rel="noopener noreferrer">{}</a>{}').format(
                _note_link(row["path"]), token.content, marker,
            )
        return Markup('<span class="muted">{}</span>').format(token.content)

    md.renderer.rules.update(
        wikilink=wiki, strong_open=lambda *_: "<b>", strong_close=lambda *_: "</b>",
    )
    return Markup(md.renderer.render(tokens, md.options, {}))
