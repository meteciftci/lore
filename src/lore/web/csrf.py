"""Require a same-origin request and an unpredictable form token."""

import hmac
from urllib.parse import parse_qs, urlsplit

from .auth import is_token

SAFE = {"GET", "HEAD", "OPTIONS"}


def same_origin(request):
    host = request.headers.get("host", "")

    def authority(value, *, origin=False):
        try:
            parsed = urlsplit(value)
            if (
                parsed.scheme not in {"http", "https"}
                or not parsed.hostname
                or parsed.username is not None
                or parsed.password is not None
            ):
                return None
            if origin and (parsed.path or parsed.query or parsed.fragment):
                return None
            port = parsed.port or (443 if parsed.scheme == "https" else 80)
            return parsed.scheme, parsed.hostname, port
        except ValueError:
            return None

    expected = authority(f"{request.scope['scheme']}://{host}", origin=True)
    origins = request.headers.getlist("origin")
    referers = request.headers.getlist("referer")
    return (
        expected is not None
        and len(origins) <= 1
        and len(referers) <= 1
        and (bool(origins or referers) or request.method in SAFE)
        and all(authority(value, origin=True) == expected for value in origins)
        and all(authority(value) == expected for value in referers)
    )


async def fields(request, *, limit=4096, max_fields=8):
    if request.headers.get("content-type", "").split(";")[0] != (
        "application/x-www-form-urlencoded"
    ):
        return {}
    data = bytearray()
    async for part in request.stream():
        if len(data) + len(part) > limit:
            return {}
        data.extend(part)
    try:
        parsed = parse_qs(data.decode(), keep_blank_values=True, max_num_fields=max_fields, errors="strict")
    except ValueError:
        return {}
    return {key: values[0] for key, values in parsed.items() if len(values) == 1}


def valid_token(request, fields, expected):
    value = request.headers.get("x-csrf-token", fields.get("csrf", ""))
    return is_token(value) and is_token(expected) and hmac.compare_digest(value, expected)
