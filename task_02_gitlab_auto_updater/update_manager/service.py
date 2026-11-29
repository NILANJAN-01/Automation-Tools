"""``UpdateManager``: the backend your UI talks to. No Qt in here.

All network/disk work runs on one background worker thread. Results are
reported through ``UpdateCallbacks``; **callbacks are invoked on the worker
thread**, so a Qt UI must marshal them to the GUI thread. ``QtUpdateBridge``
(``qt_bridge.py``) does that for you.

Typical lifecycle::

    mgr = UpdateManager(config, callbacks)
    mgr.report_healthy()                       # once the main window is up
    result = mgr.consume_last_update_result()  # "updated to X" / "rolled back"
    mgr.start()                                # periodic background checks
    ...
    mgr.download()                             # user clicked "Update"
    mgr.install_and_restart(); app.quit()      # user clicked "Restart now"
"""

from __future__ import annotations

import enum
import json
import logging
import os
import shutil
import sys
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from . import platform_utils
from .auth import AuthManager
from .config import UpdaterConfig
from .downloader import download_asset
from .errors import ErrorKind, UpdateError
from .gitlab_client import GitLabClient
from .manifest import Manifest, PlatformAsset
from .staging import read_staged, rmtree_quiet, stage_update, staging_dir_for
from .swap import SwapPlan
from .version import is_newer, normalize_version, parse_version

log = logging.getLogger(__name__)


class UpdateState(str, enum.Enum):
    IDLE = "idle"
    CHECKING = "checking"
    UP_TO_DATE = "up_to_date"
    UPDATE_AVAILABLE = "update_available"
    DOWNLOADING = "downloading"
    READY_TO_INSTALL = "ready_to_install"
    INSTALLING = "installing"          # helper started; the app must quit now
    OFFLINE = "offline"
    AUTH_REQUIRED = "auth_required"
    ERROR = "error"


@dataclass(frozen=True)
class UpdateInfo:
    version: str
    current_version: str
    notes: str
    released_at: str | None
    mandatory: bool
    size: int
    file: str
    sha256: str
    url: str


@dataclass
class UpdateCallbacks:
    on_state_changed: Callable[[UpdateState], None] | None = None
    on_update_available: Callable[[UpdateInfo], None] | None = None
    on_no_update: Callable[[], None] | None = None
    on_progress: Callable[[int, int], None] | None = None
    on_ready_to_install: Callable[[UpdateInfo], None] | None = None
    on_auth_required: Callable[[], None] | None = None
    on_signed_in: Callable[[], None] | None = None
    on_error: Callable[[UpdateError], None] | None = None


class UpdateManager:
    def __init__(
        self,
        config: UpdaterConfig,
        callbacks: UpdateCallbacks | None = None,
        *,
        auth: AuthManager | None = None,
        client: GitLabClient | None = None,
        platform_key: str | None = None,
    ):
        parse_version(config.current_version)  # fail fast on a bad version string
        self.config = config
        self.callbacks = callbacks or UpdateCallbacks()
        self.auth = auth or AuthManager(config)
        self.client = client or GitLabClient(config, self.auth)
        self.platform_key = platform_key or platform_utils.platform_key()

        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="updater")
        self._lock = threading.RLock()
        self._cancel = threading.Event()
        self._stop = threading.Event()
        self._scheduler: threading.Thread | None = None
        self._state = UpdateState.IDLE
        self._available: UpdateInfo | None = None

        for d in (config.downloads_dir, config.state_dir, config.logs_dir):
            d.mkdir(parents=True, exist_ok=True)
        self._state_file = config.state_dir / "updater_state.json"
        self._cleanup_leftovers()

    # ------------------------------------------------------------------ properties
    @property
    def state(self) -> UpdateState:
        return self._state

    @property
    def available_update(self) -> UpdateInfo | None:
        return self._available

    @property
    def install_dir(self) -> Path | None:
        return self.config.resolved_install_dir()

    # ------------------------------------------------------------------ lifecycle
    def start(self) -> None:
        """Start periodic background checks (first one after ``initial_check_delay_s``)."""
        if self._scheduler and self._scheduler.is_alive():
            return
        self._stop.clear()
        self._scheduler = threading.Thread(target=self._schedule_loop, name="updater-scheduler", daemon=True)
        self._scheduler.start()

    def stop(self) -> None:
        self._stop.set()
        self._cancel.set()
        self._executor.shutdown(wait=False, cancel_futures=True)

    def _schedule_loop(self) -> None:
        if self._stop.wait(self.config.initial_check_delay_s):
            return
        while not self._stop.is_set():
            if self._state not in (UpdateState.DOWNLOADING, UpdateState.INSTALLING, UpdateState.READY_TO_INSTALL):
                self.check_now(user_initiated=False)
            if self._stop.wait(max(60.0, self.config.check_interval_hours * 3600)):
                return

    # ------------------------------------------------------------------ public actions (async)
    def check_now(self, user_initiated: bool = True) -> Future:
        """``user_initiated=True`` for a "Check for updates" menu item: errors are
        not quiet and skipped versions are offered again."""
        return self._submit(self._do_check, user_initiated)

    def download(self) -> Future:
        """Download + verify + unpack the available update."""
        return self._submit(self._do_download)

    def set_personal_token(self, token: str) -> Future:
        return self._submit(self._do_set_token, token)

    def sign_in_with_browser(self, timeout_s: float = 300) -> Future:
        return self._submit(self._do_browser_sign_in, timeout_s)

    def cancel(self) -> None:
        """Cancel a running download or browser sign-in."""
        self._cancel.set()

    def sign_out(self) -> None:
        self.auth.sign_out()
        self._set_state(UpdateState.AUTH_REQUIRED)

    def skip_version(self, version: str) -> None:
        """User chose "Skip this version". Mandatory updates ignore this."""
        st = self._load_state()
        st["skipped_version"] = normalize_version(version)
        self._save_state(st)

    # ------------------------------------------------------------------ install (sync)
    def install_and_restart(self) -> None:
        """Start the helper that swaps the folders, then return.

        **The caller must quit the application right after this returns**
        (e.g. ``QApplication.quit()``); the helper waits for this process to
        exit before touching any file.
        """
        install_dir = self._require_install_dir()
        staged = read_staged(install_dir)
        if not staged:
            raise UpdateError(ErrorKind.NOT_FOUND, "No downloaded update is ready to install")

        plan_path = self.config.state_dir / "swap_plan.json"
        plan = SwapPlan(
            install_dir=str(install_dir),
            staged_dir=str(staging_dir_for(install_dir)),
            exe_file=self.config.exe_file,
            from_version=normalize_version(self.config.current_version),
            to_version=staged["version"],
            health_file=str(self.config.health_file),
            result_file=str(self.config.result_file),
            wait_pid=os.getpid(),
            health_timeout_s=self.config.health_timeout_s,
            stop_processes=self.config.stop_processes_in_install_dir,
            launch_args=list(self.config.extra_launch_args),
        )
        plan.save(plan_path)
        self.config.result_file.unlink(missing_ok=True)

        cmd = self._helper_command(install_dir) + [
            "--plan", str(plan_path),
            "--log", str(self.config.logs_dir / "updater_helper.log"),
        ]
        env = platform_utils.clean_child_env()
        if not platform_utils.is_frozen():
            pkg_parent = str(Path(__file__).resolve().parent.parent)
            env["PYTHONPATH"] = pkg_parent + os.pathsep + env.get("PYTHONPATH", "")
        log.info("Starting update helper: %s", cmd)
        platform_utils.spawn_detached(cmd, cwd=self.config.data_dir, env=env)
        self._set_state(UpdateState.INSTALLING)

    def _helper_command(self, install_dir: Path) -> list[str]:
        if not platform_utils.is_frozen():
            return [sys.executable, "-m", "update_manager.helper_main"]
        src = install_dir / self.config.helper_file
        if not src.is_file():
            raise UpdateError(ErrorKind.NOT_FOUND, f"{self.config.helper_file} is missing from {install_dir}")
        # Run a copy outside the install folder: the folder is about to be renamed.
        helper_dir = self.config.data_dir / "helper"
        helper_dir.mkdir(parents=True, exist_ok=True)
        dst = helper_dir / f"{Path(self.config.helper_file).stem}-{int(time.time())}{Path(src).suffix}"
        shutil.copy2(src, dst)
        if not platform_utils.IS_WINDOWS:
            dst.chmod(0o755)
        return [str(dst)]

    # ------------------------------------------------------------------ health & results
    def report_healthy(self) -> None:
        """Call once the main window is shown. Tells a waiting helper that this
        version starts fine, so it keeps it instead of rolling back."""
        data = {"version": normalize_version(self.config.current_version), "pid": os.getpid(), "time": time.time()}
        tmp = self.config.health_file.with_suffix(".tmp")
        tmp.write_text(json.dumps(data), encoding="utf-8")
        os.replace(tmp, self.config.health_file)

    def consume_last_update_result(self) -> dict | None:
        """``{"status": "success"|"rolled_back"|"failed", "message", "from_version",
        "to_version"}`` from the last helper run, once; then forgotten."""
        path = self.config.result_file
        try:
            result = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        path.unlink(missing_ok=True)
        return result

    # ------------------------------------------------------------------ workers
    def _do_check(self, user_initiated: bool) -> UpdateInfo | None:
        if not self.auth.has_credentials():
            self._set_state(UpdateState.AUTH_REQUIRED)
            self._emit("on_auth_required")
            return None
        self._set_state(UpdateState.CHECKING)
        manifest = self.client.latest_manifest(quiet=not user_initiated)
        st = self._load_state()
        st["last_check"] = time.time()
        self._save_state(st)

        if manifest is None or not is_newer(manifest.version, self.config.current_version):
            self._available = None
            self._set_state(UpdateState.UP_TO_DATE)
            self._emit("on_no_update")
            return None

        info = self._info_from_manifest(manifest)
        if not user_initiated and not info.mandatory and st.get("skipped_version") == info.version:
            log.info("Update %s available but skipped by the user", info.version)
            self._set_state(UpdateState.UP_TO_DATE)
            self._emit("on_no_update")
            return None

        self._available = info
        install_dir = self.install_dir
        staged = read_staged(install_dir) if install_dir else None
        if staged and staged.get("version") == info.version and staged.get("sha256") == info.sha256:
            self._set_state(UpdateState.READY_TO_INSTALL)
            self._emit("on_ready_to_install", info)
            return info

        self._set_state(UpdateState.UPDATE_AVAILABLE)
        self._emit("on_update_available", info)
        if self.config.auto_download and install_dir is not None:
            self._do_download()
        return info

    def _do_download(self) -> Path | None:
        info = self._available
        if info is None:
            raise UpdateError(ErrorKind.NOT_FOUND, "No update to download; check first")
        install_dir = self._require_install_dir()
        if not platform_utils.is_dir_writable(install_dir.parent):
            raise UpdateError(
                ErrorKind.PERMISSION,
                f"Cannot write to {install_dir.parent}. Move the app to a folder you own, e.g. "
                f"{platform_utils.standard_install_dir(self.config.app_name)}",
            )
        if shutil.disk_usage(install_dir.parent).free < info.size * 4:
            raise UpdateError(ErrorKind.DISK, "Not enough free disk space to unpack the update")

        self._set_state(UpdateState.DOWNLOADING)
        asset = PlatformAsset(file=info.file, size=info.size, sha256=info.sha256)
        try:
            zip_path = download_asset(
                self.client, info.url, asset, self.config.downloads_dir,
                progress=lambda done, total: self._emit("on_progress", done, total),
                cancel_event=self._cancel,
            )
        except UpdateError as exc:
            if exc.kind in (ErrorKind.CANCELLED, ErrorKind.OFFLINE):
                self._set_state(UpdateState.UPDATE_AVAILABLE)
            raise
        staged = stage_update(zip_path, install_dir, self.config.exe_file, info.version, info.sha256)
        self._prune_downloads()
        self._set_state(UpdateState.READY_TO_INSTALL)
        self._emit("on_ready_to_install", info)
        return staged

    def _do_set_token(self, token: str) -> bool:
        self.auth.set_personal_token(token)
        return self._after_sign_in()

    def _do_browser_sign_in(self, timeout_s: float) -> bool:
        self.auth.sign_in_with_browser(timeout_s=timeout_s, cancel_event=self._cancel)
        return self._after_sign_in()

    def _after_sign_in(self) -> bool:
        try:
            self.client.check_access()
        except UpdateError as exc:
            if exc.kind == ErrorKind.AUTH:
                self.auth.sign_out()
            raise
        self._emit("on_signed_in")
        self._do_check(True)
        return True

    # ------------------------------------------------------------------ internals
    def _info_from_manifest(self, manifest: Manifest) -> UpdateInfo:
        asset = manifest.asset_for(self.platform_key)
        return UpdateInfo(
            version=manifest.version,
            current_version=normalize_version(self.config.current_version),
            notes=manifest.notes,
            released_at=manifest.released_at,
            mandatory=manifest.is_mandatory_for(self.config.current_version),
            size=asset.size,
            file=asset.file,
            sha256=asset.sha256,
            url=self.client.package_file_url(manifest.version, asset.file),
        )

    def _require_install_dir(self) -> Path:
        d = self.install_dir
        if d is None:
            raise UpdateError(
                ErrorKind.NOT_PACKAGED,
                "Running from source: set UpdaterConfig.install_dir to test installing updates",
            )
        return d

    def _submit(self, fn: Callable[..., Any], *args: Any) -> Future:
        def run():
            self._cancel.clear()
            try:
                return fn(*args)
            except UpdateError as exc:
                self._handle_error(exc)
                return None
            except Exception as exc:  # never let the worker thread die silently
                log.exception("Updater failure")
                self._handle_error(UpdateError(ErrorKind.UNKNOWN, str(exc)))
                return None

        try:
            return self._executor.submit(run)
        except RuntimeError:  # executor shut down
            f: Future = Future()
            f.set_result(None)
            return f

    def _handle_error(self, exc: UpdateError) -> None:
        log.log(logging.INFO if exc.quiet else logging.WARNING, "Updater: %s", exc.message)
        if exc.kind == ErrorKind.AUTH:
            self._set_state(UpdateState.AUTH_REQUIRED)
            self._emit("on_auth_required")
        elif exc.kind == ErrorKind.OFFLINE and self._state == UpdateState.CHECKING:
            self._set_state(UpdateState.OFFLINE)
        elif exc.kind == ErrorKind.CANCELLED:
            pass
        elif self._state in (UpdateState.CHECKING, UpdateState.DOWNLOADING):
            self._set_state(UpdateState.ERROR)
        self._emit("on_error", exc)

    def _set_state(self, state: UpdateState) -> None:
        with self._lock:
            changed = state != self._state
            self._state = state
        if changed:
            self._emit("on_state_changed", state)

    def _emit(self, name: str, *args: Any) -> None:
        cb = getattr(self.callbacks, name, None)
        if cb is None:
            return
        try:
            cb(*args)
        except Exception:
            log.exception("Updater callback %s raised", name)

    def _load_state(self) -> dict:
        try:
            return json.loads(self._state_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}

    def _save_state(self, data: dict) -> None:
        tmp = self._state_file.with_suffix(".tmp")
        tmp.write_text(json.dumps(data), encoding="utf-8")
        os.replace(tmp, self._state_file)

    def _prune_downloads(self) -> None:
        for p in self.config.downloads_dir.iterdir():
            rmtree_quiet(p)

    def _cleanup_leftovers(self) -> None:
        """Remove helper copies from earlier updates and stale staged folders.
        A version that was rolled back is skipped by background checks, so users
        are not offered the same broken build again and again (a user-initiated
        check still offers it)."""
        try:
            last = json.loads(self.config.result_file.read_text(encoding="utf-8"))
            if last.get("status") == "rolled_back" and last.get("to_version"):
                self.skip_version(last["to_version"])
        except (OSError, ValueError):
            pass
        helper_dir = self.config.data_dir / "helper"
        if helper_dir.is_dir():
            for p in helper_dir.iterdir():
                try:
                    p.unlink()
                except OSError:
                    pass  # still running / locked: next time
        install_dir = self.install_dir
        if install_dir is not None:
            staged = read_staged(install_dir)
            if staged and not is_newer(staged["version"], self.config.current_version):
                rmtree_quiet(staging_dir_for(install_dir))
