"""Reject recognizable secrets without echoing their values."""

import re

from .records import FRONTMATTER


class PrivacyError(ValueError):
    pass


_PATTERNS = (
    ("private key", re.compile(r"-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY(?: BLOCK)?-----")),
    (
        "API token",
        re.compile(
            r"\b(?:gh[pousr]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{40,}"
            r"|sk-(?:proj-)?[A-Za-z0-9_-]{20,}|(?:AKIA|ASIA)[A-Z0-9]{16}"
            r"|xox[baprs]-[A-Za-z0-9-]{15,})\b"
        ),
    ),
    (
        "session cookie",
        re.compile(
            r"""(?im)(?<![\w-])(?:__Host-|__Secure-)?(?:session(?:id|_id|_token)?|sid|connect\.sid"""
            r"""|authjs\.session-token|next-auth\.session-token)\s*[:=]\s*["']?[\w.%+/=-]{12,}"""
        ),
    ),
    (
        "Bearer token",
        re.compile(r"(?i)\bauthorization[ \t]*:[ \t]*bearer[ \t]+[A-Za-z0-9._~+/-]+=*"),
    ),
    (
        "JWT",
        re.compile(
            r"(?<![A-Za-z0-9_.-])[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+"
            r"(?![A-Za-z0-9_-]|\.[A-Za-z0-9_-])"
        ),
    ),
    (
        "credential assignment",
        re.compile(
            r"""(?i)(?<![\w-])(?:password|passwd|secret|api_key|apikey|token)["']?"""
            r"""[ \t]*[:=][ \t]*["']?[^\s"']{8,}"""
        ),
    ),
)
_BLOCK = re.compile(r"<\s*/?\s*(?:private|secret)(?=[\s/>])", re.IGNORECASE)


def validate_record_write(text: str, visibility: str) -> None:
    if match := FRONTMATTER.match(text):
        # The reserved correlation field can hold a UUID. Still scan its value
        # for credentials and scan the entire body for session cookie assignments.
        fields = re.sub(r"(?m)^session_id:(?=[ \t])", "lore_session_reference:", match[1])
        text = fields + text[match.end() :]
    validate_write(text, visibility)


def validate_write(text: str, visibility: str) -> None:
    for label, pattern in _PATTERNS:
        if pattern.search(text):
            raise PrivacyError(f"Record contains a suspected {label}.")
    if visibility == "normal" and _BLOCK.search(text):
        raise PrivacyError("Normal records cannot contain <private> or <secret> blocks.")
