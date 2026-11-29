"""Auto-update backend for a PyInstaller (onedir) desktop app released on GitLab.

Public API::

    from update_manager import UpdaterConfig, UpdateManager, UpdateCallbacks
    from update_manager.qt_bridge import QtUpdateBridge   # PySide6 signals adapter

See README.md for integration steps.

Imports are lazy on purpose: the ``updater_helper`` executable only needs
``swap``/``staging`` and stays small because PyInstaller then doesn't bundle
requests/keyring into it.
"""

from __future__ import annotations

import importlib
import logging
from typing import TYPE_CHECKING

# Library convention: stay silent unless the host app configures logging.
logging.getLogger(__name__).addHandler(logging.NullHandler())

_EXPORTS = {
    "UpdaterConfig": "config",
    "UpdateManager": "service",
    "UpdateCallbacks": "service",
    "UpdateInfo": "service",
    "UpdateState": "service",
    "UpdateError": "errors",
    "ErrorKind": "errors",
    "ensure_standard_location": "relocate",
    "remove_old_copy": "relocate",
    "create_shortcuts": "relocate",
    "RelocationResult": "relocate",
}

__all__ = list(_EXPORTS)


def __getattr__(name: str):
    module = _EXPORTS.get(name)
    if module is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    return getattr(importlib.import_module(f".{module}", __name__), name)


if TYPE_CHECKING:  # pragma: no cover - for IDEs and type checkers
    from .config import UpdaterConfig
    from .errors import ErrorKind, UpdateError
    from .relocate import RelocationResult, create_shortcuts, ensure_standard_location, remove_old_copy
    from .service import UpdateCallbacks, UpdateInfo, UpdateManager, UpdateState
