"""Version parsing and comparison (git tags look like ``v1.4.0``)."""

from __future__ import annotations

from packaging.version import InvalidVersion, Version


def parse_version(value: str) -> Version:
    """Parse ``"v1.4.0"`` / ``"1.4.0"`` into a comparable ``Version``.

    Raises ``ValueError`` for anything that is not a valid PEP 440 version.
    """
    text = (value or "").strip()
    if text[:1] in ("v", "V"):
        text = text[1:]
    try:
        return Version(text)
    except InvalidVersion as exc:
        raise ValueError(f"Not a valid version: {value!r}") from exc


def normalize_version(value: str) -> str:
    """``"v1.4.0"`` -> ``"1.4.0"`` (the form used in the package registry)."""
    return str(parse_version(value))


def is_newer(candidate: str, current: str) -> bool:
    return parse_version(candidate) > parse_version(current)
