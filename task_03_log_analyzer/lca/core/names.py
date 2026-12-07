"""How a package or process name in a profile or pack matches a name seen on the device.

A pattern matches a name when:
- they are equal;
- the name is one of the package's own processes: "com.x.app" matches "com.x.app:remote";
- the pattern has wildcards (fnmatch): "com.x.testpilot*" matches "com.x.testpilot.ui";
- the name is a 15-character process name that `ps` cut short from the pattern.
"""
from __future__ import annotations

import fnmatch
from typing import Iterable

PS_NAME_LIMIT = 15


def is_pattern(p: str) -> bool:
    return any(c in p for c in "*?[")


def name_matches(pattern: str, name: str) -> bool:
    if not pattern or not name:
        return False
    if name == pattern or name.startswith(pattern + ":"):
        return True
    if is_pattern(pattern):
        return fnmatch.fnmatchcase(name, pattern) or fnmatch.fnmatchcase(name.split(":", 1)[0], pattern)
    return len(name) == PS_NAME_LIMIT and pattern.startswith(name)


def any_matches(patterns: Iterable[str], name: str) -> bool:
    return any(name_matches(p, name) for p in patterns)
