"""Classify how large the step between two versions is.

The monitor uses the same rules. Both sides check them against tests/version_steps.json.
"""

from __future__ import annotations

import re

PATCH, MINOR, MAJOR, UNKNOWN = "patch", "minor", "major", "unknown"
# These may only be installed with the additional consent for large steps.
LARGE = frozenset({MAJOR, UNKNOWN})

_VERSION = re.compile(r"v?([0-9]{1,8}(?:\.[0-9]{1,8}){0,3})")
_CALENDAR = 2000


def _parse(value: str | None) -> tuple[int, ...] | None:
    """Accept plain numbers only: pre-releases and hashes stay unknown."""
    if value is None or not (match := _VERSION.fullmatch(value)):
        return None
    parts = [int(part) for part in match[1].split(".")]
    return tuple(parts + [0] * (4 - len(parts)))


def version_step(category: str, installed: str | None, target: str | None) -> str:
    """Return patch, minor, major or unknown. Unknown counts as large."""
    old, new = _parse(installed), _parse(target)
    if old is None or new is None or new <= old:
        return UNKNOWN
    if max(old[0], new[0]) >= _CALENDAR:
        if old[:2] == new[:2]:
            return PATCH
        # Only Home Assistant Core promises what a monthly release means.
        return MAJOR if category == "core" and old[0] >= _CALENDAR else UNKNOWN
    if category == "core":
        return UNKNOWN
    if old[0] != new[0]:
        return MAJOR
    if old[1] != new[1]:
        return MAJOR if old[0] == 0 else MINOR
    return PATCH
