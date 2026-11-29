"""PySide6 adapter: turns ``UpdateManager`` callbacks into Qt signals.

Signals emitted from the updater's worker thread are delivered to slots in the
GUI thread automatically (queued connection), so slots may touch widgets.

    bridge = QtUpdateBridge(config)
    bridge.update_available.connect(window.show_update_banner)
    bridge.progress.connect(window.set_progress)
    bridge.ready_to_install.connect(window.ask_restart)
    bridge.auth_required.connect(window.show_sign_in)
    bridge.error.connect(window.on_update_error)
    bridge.quit_requested.connect(QApplication.instance().quit)
    bridge.start()                        # background checks
    ...
    bridge.download()                     # "Update" button
    bridge.install_and_restart()          # "Restart now" button -> emits quit_requested
"""

from __future__ import annotations

from PySide6.QtCore import QObject, Signal, Slot

from .config import UpdaterConfig
from .errors import UpdateError
from .service import UpdateCallbacks, UpdateInfo, UpdateManager, UpdateState


class QtUpdateBridge(QObject):
    state_changed = Signal(str)                 # UpdateState value
    update_available = Signal(object)           # UpdateInfo
    no_update = Signal()
    progress = Signal("qint64", "qint64")       # bytes done, bytes total (files can be > 2 GB)
    ready_to_install = Signal(object)           # UpdateInfo
    auth_required = Signal()
    signed_in = Signal()
    error = Signal(object)                      # UpdateError (check .kind / .quiet / .message)
    quit_requested = Signal()                   # connect to QApplication.quit

    def __init__(self, config: UpdaterConfig, parent: QObject | None = None, **manager_kwargs):
        super().__init__(parent)
        callbacks = UpdateCallbacks(
            on_state_changed=lambda s: self.state_changed.emit(s.value),
            on_update_available=self.update_available.emit,
            on_no_update=self.no_update.emit,
            on_progress=self.progress.emit,
            on_ready_to_install=self.ready_to_install.emit,
            on_auth_required=self.auth_required.emit,
            on_signed_in=self.signed_in.emit,
            on_error=self.error.emit,
        )
        self.manager = UpdateManager(config, callbacks, **manager_kwargs)

    # convenience pass-throughs ------------------------------------------------
    @property
    def state(self) -> UpdateState:
        return self.manager.state

    @property
    def available_update(self) -> UpdateInfo | None:
        return self.manager.available_update

    @property
    def oauth_available(self) -> bool:
        return self.manager.auth.oauth_available

    @Slot()
    def start(self) -> None:
        self.manager.start()

    @Slot()
    def stop(self) -> None:
        self.manager.stop()

    @Slot()
    def check_now(self) -> None:
        self.manager.check_now(user_initiated=True)

    @Slot()
    def download(self) -> None:
        self.manager.download()

    @Slot()
    def cancel(self) -> None:
        self.manager.cancel()

    @Slot(str)
    def set_personal_token(self, token: str) -> None:
        self.manager.set_personal_token(token)

    @Slot()
    def sign_in_with_browser(self) -> None:
        self.manager.sign_in_with_browser()

    @Slot()
    def sign_out(self) -> None:
        self.manager.sign_out()

    @Slot(str)
    def skip_version(self, version: str) -> None:
        self.manager.skip_version(version)

    @Slot()
    def report_healthy(self) -> None:
        self.manager.report_healthy()

    def consume_last_update_result(self) -> dict | None:
        return self.manager.consume_last_update_result()

    @Slot()
    def install_and_restart(self) -> None:
        try:
            self.manager.install_and_restart()
        except UpdateError as exc:
            self.error.emit(exc)
            return
        self.manager.stop()
        self.quit_requested.emit()
