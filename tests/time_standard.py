"""Checks that CLI payloads follow the output time standard (see ms_teams.timefmt)."""

from __future__ import annotations

import json
import os
import re
import time

from ms_teams import timefmt

LOCAL = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}[+-]\d{2}:\d{2}")
UTC = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z")
DATE = re.compile(r"\d{4}-\d{2}-\d{2}")
TIMESTAMP = re.compile(r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(?::\d{2})?(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?")
ZERO_OFFSET = re.compile(r"[+-]00:00$")
# Keys whose value is a calendar date by contract: all-day meetings, echoed inputs, day buckets.
DATE_KEYS = frozenset({"start", "end", "since", "until", "day"})
# The compact meeting range that calendar/inbox text mode prints in place of a timestamp.
MEETING_LABEL = re.compile(
    r"\[(?:all-day [\d-]+(?: -> [\d-]+)?|\d{4}-\d{2}-\d{2} \d{2}:\d{2}(?::\d{2})?"
    r"(?: -> (?:\d{4}-\d{2}-\d{2} )?\d{2}:\d{2}(?::\d{2})?)? [+-]\d{2}:\d{2})\]"
)


def pin_tz(test, name: str = "Asia/Shanghai") -> None:
    """Pin the machine timezone for one test and restore it afterwards."""
    previous = os.environ.get("TZ")
    os.environ["TZ"] = name
    time.tzset()

    def restore():
        if previous is None:
            os.environ.pop("TZ", None)
        else:
            os.environ["TZ"] = previous
        time.tzset()

    test.addCleanup(restore)


def _is_local(name) -> bool:
    return isinstance(name, str) and (name in timefmt.LOCAL_KEYS or name.endswith("_at"))


def _is_utc_key(name) -> bool:
    return isinstance(name, str) and name.endswith("_utc")


def _holds_dates(name) -> bool:
    return isinstance(name, str) and (name in DATE_KEYS or name == "day_utc" or name.endswith(("_day", "_date")))


def _is_utc_machine() -> bool:
    """Whether the machine itself is on UTC now and half a year on, so that +00:00 is its local form."""
    now = time.time()
    return time.localtime(now).tm_gmtoff == 0 and time.localtime(now + 180 * 86400).tm_gmtoff == 0


def _leaf(name, value, path: str) -> list[str]:
    if isinstance(value, int) and not isinstance(value, bool):
        if value < timefmt.EPOCH_S:
            return []  # a count, an index or an id
        if _is_utc_key(name):
            return [f"{path}: epoch {value} under key {name!r}"]
        return [f"{path}: epoch {value} under local key"] if _is_local(name) else []
    if not isinstance(value, str):
        return []
    if DATE.fullmatch(value):
        return [] if _holds_dates(name) else [f"{path}: bare date under key {name!r}, which holds instants: {value}"]
    if not TIMESTAMP.fullmatch(value):
        return []
    if _is_utc_key(name):
        return [] if UTC.fullmatch(value) else [f"{path}: not UTC form: {value}"]
    if _is_local(name):
        if not LOCAL.fullmatch(value):
            return [f"{path}: not local form: {value}"]
        if ZERO_OFFSET.search(value) and not _is_utc_machine():
            return [f"{path}: UTC value under a local key, never converted: {value}"]
        return []
    return [f"{path}: time value under key {name!r} without _at or _utc: {value}"]


def text_violations(text: str) -> list[str]:
    """Lines of a text-mode output that print a timestamp which is not in the standard form."""
    found = []
    for number, line in enumerate(text.splitlines(), 1):
        for match in TIMESTAMP.finditer(MEETING_LABEL.sub("[meeting]", line)):
            token = match.group(0)
            if LOCAL.fullmatch(token) and not (ZERO_OFFSET.search(token) and not _is_utc_machine()):
                continue
            before = line[max(0, match.start() - 24):match.start()]
            if UTC.fullmatch(token) and re.search(r"""_utc["']?\s*[:=]\s*["']?$""", before):
                continue
            found.append(f"L{number}: {token} | {line.strip()[:110]}")
    return found


def output_violations(text: str) -> list[str]:
    """Check any CLI output, JSON or text, whichever it is."""
    try:
        return violations(json.loads(text))
    except ValueError:
        return text_violations(text)


def violations(payload, path: str = "$", name=None) -> list[str]:
    """Paths of every time value in payload that is not in the standard form."""
    if isinstance(payload, dict):
        columns = payload.get("columns")
        found = []
        for key, value in payload.items():
            if key == "rows" and isinstance(value, list) and isinstance(columns, list):
                for i, row in enumerate(value):
                    if isinstance(row, list):
                        found += [
                            problem
                            for j, cell in enumerate(row)
                            for problem in _leaf(
                                columns[j] if j < len(columns) else None, cell, f"{path}.rows[{i}][{j}]"
                            )
                        ]
                    else:
                        found += violations(row, f"{path}.rows[{i}]")
            else:
                found += violations(value, f"{path}.{key}", key)
        return found
    if isinstance(payload, list):
        return [problem for i, item in enumerate(payload) for problem in violations(item, f"{path}[{i}]", name)]
    return _leaf(name, payload, path)
