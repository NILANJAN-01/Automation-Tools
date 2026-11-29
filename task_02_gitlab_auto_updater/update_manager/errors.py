"""Error types raised by the update manager.

Every failure the UI might need to react to is an ``UpdateError`` with a
``kind``. The UI decides what to show based on the kind, e.g. stay silent on
``OFFLINE`` during a background check, show a sign-in prompt on ``AUTH``.
"""

from __future__ import annotations

import enum


class ErrorKind(str, enum.Enum):
    OFFLINE = "offline"                    # GitLab unreachable (no VPN, no network, timeout)
    AUTH = "auth"                          # no token, token expired/revoked, no project access
    NOT_FOUND = "not_found"                # no release / manifest / file on GitLab
    INVALID_MANIFEST = "invalid_manifest"  # manifest.json malformed
    UNSUPPORTED_PLATFORM = "unsupported_platform"  # no build for this OS/arch in the release
    CHECKSUM = "checksum"                  # downloaded file does not match sha256
    DISK = "disk"                          # not enough free space
    PERMISSION = "permission"              # install folder not writable
    NOT_PACKAGED = "not_packaged"          # running from source, refusing to self-update
    CANCELLED = "cancelled"                # user cancelled the operation
    BUSY = "busy"                          # another operation is running
    UNKNOWN = "unknown"


class UpdateError(Exception):
    def __init__(self, kind: ErrorKind, message: str, *, quiet: bool = False):
        super().__init__(message)
        self.kind = kind
        self.message = message
        # quiet=True means "a background operation failed in an expected way";
        # the UI should usually not show a popup for it.
        self.quiet = quiet

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"UpdateError({self.kind.value!r}, {self.message!r}, quiet={self.quiet})"
