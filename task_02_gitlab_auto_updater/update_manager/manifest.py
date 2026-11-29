"""``manifest.json``: what the CI publishes next to the zips for every release.

Example::

    {
      "schema": 1,
      "app": "myapp",
      "version": "1.4.0",
      "released_at": "2026-11-29T10:00:00Z",
      "min_version": null,
      "notes": "Fixed device list refresh",
      "platforms": {
        "windows-x86_64": {"file": "MyApp-1.4.0-windows-x86_64.zip", "size": 123, "sha256": "..."},
        "linux-x86_64":   {"file": "MyApp-1.4.0-linux-x86_64.zip",   "size": 456, "sha256": "..."}
      },
      "signature": null
    }

``signature`` is reserved for a future signed-manifest check and ignored today.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from .errors import ErrorKind, UpdateError
from .version import is_newer, normalize_version

SUPPORTED_SCHEMA = 1
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_SAFE_FILE_RE = re.compile(r"^[A-Za-z0-9._+-]+$")


@dataclass(frozen=True)
class PlatformAsset:
    file: str
    size: int
    sha256: str


@dataclass(frozen=True)
class Manifest:
    version: str
    notes: str
    released_at: str | None
    min_version: str | None
    platforms: dict[str, PlatformAsset]

    def asset_for(self, platform_key: str) -> PlatformAsset:
        try:
            return self.platforms[platform_key]
        except KeyError:
            raise UpdateError(
                ErrorKind.UNSUPPORTED_PLATFORM,
                f"Release {self.version} has no build for {platform_key} "
                f"(available: {', '.join(sorted(self.platforms)) or 'none'})",
            ) from None

    def is_mandatory_for(self, current_version: str) -> bool:
        return bool(self.min_version) and is_newer(self.min_version, current_version)


def _bad(msg: str) -> UpdateError:
    return UpdateError(ErrorKind.INVALID_MANIFEST, f"Invalid manifest: {msg}")


def parse_manifest(data: object) -> Manifest:
    if not isinstance(data, dict):
        raise _bad("top level is not an object")
    schema = data.get("schema", 1)
    if schema != SUPPORTED_SCHEMA:
        raise _bad(f"unsupported schema {schema!r}")
    try:
        version = normalize_version(str(data["version"]))
    except (KeyError, ValueError) as exc:
        raise _bad(f"version: {exc}") from None

    min_version = data.get("min_version") or None
    if min_version is not None:
        try:
            min_version = normalize_version(str(min_version))
        except ValueError as exc:
            raise _bad(f"min_version: {exc}") from None

    raw_platforms = data.get("platforms")
    if not isinstance(raw_platforms, dict) or not raw_platforms:
        raise _bad("platforms missing or empty")

    platforms: dict[str, PlatformAsset] = {}
    for key, entry in raw_platforms.items():
        if not isinstance(entry, dict):
            raise _bad(f"platforms.{key} is not an object")
        file = str(entry.get("file", ""))
        sha = str(entry.get("sha256", "")).lower()
        size = entry.get("size")
        if not _SAFE_FILE_RE.match(file):
            raise _bad(f"platforms.{key}.file {file!r} is not a plain file name")
        if not _SHA256_RE.match(sha):
            raise _bad(f"platforms.{key}.sha256 is not a sha256 hex digest")
        if not isinstance(size, int) or size <= 0:
            raise _bad(f"platforms.{key}.size must be a positive integer")
        platforms[str(key)] = PlatformAsset(file=file, size=size, sha256=sha)

    return Manifest(
        version=version,
        notes=str(data.get("notes") or ""),
        released_at=data.get("released_at"),
        min_version=min_version,
        platforms=platforms,
    )
