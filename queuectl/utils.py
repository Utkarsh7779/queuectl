"""Small shared helpers: UTC timestamps and formatting.

Timestamps are stored as fixed-width ISO-8601 UTC strings so that plain
lexicographic comparison in SQL (`run_at <= ?`) is equivalent to chronological
comparison. This keeps scheduling queries index-friendly without needing a
custom SQLite collation.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

ISO_FORMAT = "%Y-%m-%dT%H:%M:%S.%fZ"


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def to_iso(dt: datetime) -> str:
    """Render a datetime as a fixed-width, sortable UTC string."""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).strftime(ISO_FORMAT)


def now_iso() -> str:
    return to_iso(utcnow())


def iso_in(seconds: float) -> str:
    """ISO timestamp `seconds` in the future (negative values look backwards)."""
    return to_iso(utcnow() + timedelta(seconds=seconds))


def parse_iso(value: str) -> datetime:
    """Parse timestamps we wrote, plus common user-supplied ISO variants."""
    if value is None:
        raise ValueError("empty timestamp")
    text = value.strip()
    try:
        return datetime.strptime(text, ISO_FORMAT).replace(tzinfo=timezone.utc)
    except ValueError:
        pass
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    dt = datetime.fromisoformat(text)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def humanize_age(iso_value: str) -> str:
    """Compact relative age, e.g. `3s`, `4m`, `2h`, `5d`."""
    try:
        delta = (utcnow() - parse_iso(iso_value)).total_seconds()
    except Exception:
        return "-"
    delta = max(delta, 0)
    if delta < 60:
        return f"{int(delta)}s"
    if delta < 3600:
        return f"{int(delta // 60)}m"
    if delta < 86400:
        return f"{int(delta // 3600)}h"
    return f"{int(delta // 86400)}d"


def truncate(text: str, limit: int) -> str:
    """Cap captured job output so a chatty command cannot bloat the database."""
    if text is None:
        return ""
    if limit <= 0 or len(text) <= limit:
        return text
    return text[:limit] + f"\n... [truncated, {len(text) - limit} more bytes]"
