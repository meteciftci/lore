"""Convert UTC timestamps and local calendar bounds for the panel."""

import os
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


def _server_zone_name():
    key = os.environ.get("TZ")
    if key is None:
        try:
            key = Path("/etc/localtime").resolve(strict=True).as_posix()
        except OSError:
            return None
    key = key.removeprefix(":").split("/zoneinfo/", 1)[-1]
    try:
        return ZoneInfo(key).key
    except (ValueError, ZoneInfoNotFoundError):
        return None


class PanelTime:
    def __init__(self, name):
        self.zone = ZoneInfo(name) if name is not None else None

    def now(self):
        return datetime.now(UTC).astimezone(self.zone)

    def format(self, value, pattern="%d.%m.%Y %H:%M:%S"):
        if not value:
            return ""
        try:
            # A calendar date has no instant to convert.
            if len(str(value)) == 10:
                return date.fromisoformat(str(value)).strftime(pattern)
            return datetime.fromisoformat(str(value)).astimezone(self.zone).strftime(pattern)
        except (ValueError, OverflowError):
            return value

    def date_bound(self, value, *, end=False):
        if not value:
            return None
        if isinstance(value, str) and len(value) != 10:
            return value
        day = date.fromisoformat(value) if isinstance(value, str) else value
        if end:
            day += timedelta(days=1)
        instant = datetime.combine(day, time.min, tzinfo=self.zone).astimezone(UTC)
        return instant - timedelta(seconds=1) if end else instant

    def label(self):
        now = self.now()
        name = self.zone.key if self.zone else _server_zone_name() or now.tzname() or "Sunucu"
        seconds = int(now.utcoffset().total_seconds())
        hours, minutes = divmod(abs(seconds) // 60, 60)
        offset = f"UTC{'-' if seconds < 0 else '+'}{hours}"
        if minutes:
            offset += f":{minutes:02d}"
        return f"{name}, {offset}"
