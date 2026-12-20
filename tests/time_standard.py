"""Checks that CLI payloads follow the output time standard (see ms_teams.timefmt)."""

from __future__ import annotations

import os
import re
import time

from ms_teams import timefmt

LOCAL = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}[+-]\d{2}:\d{2}")
UTC = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z")
DATE = re.compile(r"\d{4}-\d{2}-\d{2}")
TIMESTAMP = re.compile(r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(?::\d{2})?(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?")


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


def _leaf(name, value, path: str) -> list[str]:
    if isinstance(value, int) and not isinstance(value, bool) and value >= timefmt.EPOCH_S:
        return [f"{path}: epoch {value} under local key"] if _is_local(name) else []
    if not isinstance(value, str) or not TIMESTAMP.fullmatch(value) or DATE.fullmatch(value):
        return []
    if isinstance(name, str) and name.endswith("_utc"):
        return [] if UTC.fullmatch(value) else [f"{path}: not UTC form: {value}"]
    if _is_local(name):
        return [] if LOCAL.fullmatch(value) else [f"{path}: not local form: {value}"]
    return [f"{path}: time value under key {name!r} without _at or _utc: {value}"]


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
