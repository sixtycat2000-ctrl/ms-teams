"""Output time standard. Every instant the CLI prints is machine-local ISO 8601.

The field name carries the form:
  at, *_at, start, end, since, until, last_seen, first_poll, last_poll
      local time with a numeric offset, whole seconds: 2026-12-21T16:30:00+08:00
  *_utc                      UTC with a Z suffix: 2026-12-21T08:30:00Z
  *_epoch, *_ms, *_ts_ms     epoch numbers for machine use, left alone
  *_day, day_utc, day        dates, left alone

normalize() runs once in formatting.emit() on a copy, so command logic keeps
sorting, hashing and budgeting on raw upstream, database and epoch values.
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone

LOCAL_KEYS = frozenset({"at", "since", "until", "start", "end", "last_seen", "first_poll", "last_poll"})
# 1e9 seconds is 2001 and 1e11 milliseconds is 1973. Smaller numbers are offsets, counters and ids.
EPOCH_S = 10**9
EPOCH_MS = 10**11
EPOCH_MAX = 10**14
_INSTANT_RE = re.compile(
    r"(?P<date>\d{4}-\d{2}-\d{2})[T ](?P<time>\d{2}:\d{2})(?::(?P<sec>\d{2})(?:\.\d+)?)?"
    r"(?P<zone>Z|[+-]\d{2}:?\d{2})?"
)


def parse_instant(value) -> datetime | None:
    """Every instant form the CLI handles; naive values are UTC. None when the value is not an instant."""
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        if EPOCH_MS <= value < EPOCH_MAX:
            return datetime.fromtimestamp(value // 1000, timezone.utc)
        return datetime.fromtimestamp(value, timezone.utc) if EPOCH_S <= value < EPOCH_MS else None
    if not isinstance(value, str):
        return None
    match = _INSTANT_RE.fullmatch(value.strip())
    if not match:
        return None
    zone = match["zone"]
    offset = None
    if zone and zone != "Z":
        hours, minutes = int(zone[1:3]), int(zone[-2:])
        if hours > 23 or minutes > 59:
            return None
        offset = timedelta(hours=hours, minutes=minutes)
        if zone[0] == "-":
            offset = -offset
    year, month, day = (int(part) for part in match["date"].split("-"))
    hour, minute = (int(part) for part in match["time"].split(":"))
    try:
        return datetime(
            year, month, day, hour, minute, int(match["sec"] or 0),
            tzinfo=timezone.utc if offset is None else timezone(offset),
        )
    except ValueError:
        return None


def local_iso(value) -> str | None:
    """Local wall clock with a numeric offset, whole seconds."""
    parsed = parse_instant(value)
    return None if parsed is None else parsed.astimezone().replace(microsecond=0).isoformat()


def utc_iso(value) -> str | None:
    """UTC with a Z suffix, whole seconds."""
    parsed = parse_instant(value)
    if parsed is None:
        return None
    return parsed.astimezone(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _normalize_member(key, value):
    name = key if isinstance(key, str) else ""
    if isinstance(value, dict):
        return normalize(value)
    if isinstance(value, (list, tuple)):
        # List members share the key, so a list of instants converts like one instant.
        return [_normalize_member(key, item) for item in value]
    if name.endswith("_utc"):
        return utc_iso(value) or value
    if name.endswith("_at") or name in LOCAL_KEYS:
        return local_iso(value) or value
    return normalize(value)


def normalize(value):
    """Copy of value with every instant in standard form. Never mutates its input."""
    if isinstance(value, datetime):
        return local_iso(value)
    if isinstance(value, (list, tuple)):
        return [normalize(item) for item in value]
    if not isinstance(value, dict):
        return value
    columns, rows = value.get("columns"), value.get("rows")
    compact = isinstance(rows, list) and isinstance(columns, list) and all(isinstance(c, str) for c in columns)
    out = {key: _normalize_member(key, item) for key, item in value.items() if not (compact and key == "rows")}
    if compact:
        # Compact shape: row cells are positional and named by columns.
        out["rows"] = [
            [normalize(cell) if i >= len(columns) else _normalize_member(columns[i], cell) for i, cell in enumerate(row)]
            if isinstance(row, (list, tuple))
            else normalize(row)
            for row in rows
        ]
    return out
