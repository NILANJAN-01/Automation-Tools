"""The folder swap with rollback. This runs inside the *helper* process, after
the app has exited, so no file in the install folder is locked by the app.

Sequence::

    wait for app to exit
    stop processes still running from the install folder (adb server, scrcpy)
    MyApp      -> MyApp.old        (backup)
    MyApp.new  -> MyApp            (staged update)
    launch MyApp, wait until it calls report_healthy()
        ok      -> delete MyApp.old                       status "success"
        not ok  -> MyApp -> MyApp.failed, MyApp.old -> MyApp,
                   launch old version                     status "rolled_back"

Any failure before the new version is in place restores the backup and
relaunches the old version (status "failed"). The outcome is written to
``result_file`` so the app can tell the user on its next start.
"""

from __future__ import annotations

import json
import logging
import os
import subprocess
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Callable, Protocol

from .platform_utils import is_within, spawn_detached
from .staging import STAGED_MARKER, backup_dir_for, rmtree_quiet

log = logging.getLogger(__name__)


@dataclass
class SwapPlan:
    install_dir: str
    staged_dir: str
    exe_file: str
    from_version: str
    to_version: str
    health_file: str
    result_file: str
    wait_pid: int | None = None
    wait_exit_timeout_s: float = 60.0
    health_timeout_s: float = 90.0
    stop_processes: bool = True
    relaunch: bool = True
    launch_args: list[str] = field(default_factory=list)

    def save(self, path: Path) -> None:
        _atomic_write_json(path, asdict(self))

    @classmethod
    def load(cls, path: Path) -> "SwapPlan":
        return cls(**json.loads(Path(path).read_text(encoding="utf-8")))


class _Proc(Protocol):
    def poll(self) -> int | None: ...
    def terminate(self) -> None: ...


Launcher = Callable[[Path, list[str], Path], _Proc]


# --------------------------------------------------------------------------- default OS ops
def default_launch(exe: Path, args: list[str], cwd: Path) -> subprocess.Popen:
    return spawn_detached([str(exe), *args], cwd=cwd)


def wait_for_pid_exit(pid: int | None, timeout_s: float) -> bool:
    if not pid:
        return True
    import psutil

    try:
        psutil.Process(pid).wait(timeout=timeout_s)
    except psutil.NoSuchProcess:
        pass
    except psutil.TimeoutExpired:
        return False
    return True


def stop_processes_in(folder: Path, timeout_s: float = 5.0) -> list[str]:
    """Terminate every process whose executable lives inside ``folder``.

    This catches the bundled adb server and scrcpy, but never touches another
    adb (e.g. Android Studio's) because its executable is elsewhere.
    """
    import psutil

    me = os.getpid()
    victims = []
    for proc in psutil.process_iter(["pid", "exe", "name"]):
        exe = proc.info.get("exe")
        if exe and proc.pid != me and is_within(exe, folder):
            victims.append(proc)
    for proc in victims:
        try:
            proc.terminate()
        except psutil.Error:
            pass
    _gone, alive = psutil.wait_procs(victims, timeout=timeout_s)
    for proc in alive:
        try:
            proc.kill()
        except psutil.Error:
            pass
    psutil.wait_procs(alive, timeout=3)
    names = [p.info.get("name") or str(p.pid) for p in victims]
    if names:
        log.info("Stopped processes running from %s: %s", folder, ", ".join(names))
    return names


# --------------------------------------------------------------------------- helpers
def _atomic_write_json(path: Path, data: dict) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def _rename_with_retry(src: Path, dst: Path, attempts: int, delay_s: float, sleep: Callable[[float], None]) -> None:
    """Antivirus scanners and the Windows indexer briefly lock fresh files."""
    if dst.exists():
        raise FileExistsError(f"{dst} already exists")
    for i in range(attempts):
        try:
            os.rename(src, dst)
            return
        except OSError as exc:
            if i == attempts - 1:
                raise
            log.debug("rename %s -> %s failed (%s), retrying", src, dst, exc)
            sleep(delay_s)


def recover_interrupted(install_dir: Path) -> bool:
    """If a previous helper died between the two renames, put the backup back."""
    backup = backup_dir_for(install_dir)
    if not install_dir.exists() and backup.exists():
        log.warning("Found %s without %s; restoring backup", backup, install_dir)
        os.replace(backup, install_dir)
        return True
    return False


def _read_health(path: Path) -> dict | None:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


# --------------------------------------------------------------------------- main routine
def run_swap(
    plan: SwapPlan,
    *,
    launch: Launcher = default_launch,
    wait_exit: Callable[[int | None, float], bool] = wait_for_pid_exit,
    stop_procs: Callable[[Path], object] = stop_processes_in,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
    poll_interval_s: float = 0.5,
    rename_attempts: int = 20,
) -> dict:
    install = Path(plan.install_dir)
    staged = Path(plan.staged_dir)
    backup = backup_dir_for(install)
    failed_dir = install.parent / f"{install.name}.failed"
    exe = install / plan.exe_file
    cwd = install.parent  # never run with cwd inside the folder we rename

    def finish(status: str, message: str, write: bool = True) -> dict:
        result = {
            "status": status,
            "message": message,
            "from_version": plan.from_version,
            "to_version": plan.to_version,
            "finished_at": time.time(),
        }
        if write:
            _atomic_write_json(Path(plan.result_file), result)
        (log.info if status == "success" else log.error)("Update %s: %s", status, message)
        return result

    def relaunch_old() -> None:
        if plan.relaunch and exe.is_file():
            try:
                launch(exe, plan.launch_args, cwd)
            except OSError as exc:
                log.error("Could not relaunch %s: %s", exe, exc)

    recover_interrupted(install)

    if not staged.is_dir() or not (staged / plan.exe_file).is_file():
        return finish("failed", f"Staged update missing or incomplete: {staged}")

    if not wait_exit(plan.wait_pid, plan.wait_exit_timeout_s):
        return finish("failed", "The app did not exit; update postponed")

    if plan.stop_processes:
        stop_procs(install)

    if backup.exists():
        rmtree_quiet(backup)
    rmtree_quiet(failed_dir)

    # 1) current -> backup
    try:
        _rename_with_retry(install, backup, rename_attempts, poll_interval_s, sleep)
    except OSError as exc:
        relaunch_old()
        return finish("failed", f"Could not move the current version aside (file in use?): {exc}")

    # 2) staged -> current
    try:
        _rename_with_retry(staged, install, rename_attempts, poll_interval_s, sleep)
    except OSError as exc:
        try:
            _rename_with_retry(backup, install, rename_attempts, poll_interval_s, sleep)
        except OSError as exc2:
            return finish("failed", f"Swap failed ({exc}) and restoring the backup also failed ({exc2}); "
                                    f"the previous version is in {backup}")
        relaunch_old()
        return finish("failed", f"Could not move the new version into place: {exc}")

    (install / STAGED_MARKER).unlink(missing_ok=True)

    if not plan.relaunch:
        rmtree_quiet(backup)
        return finish("success", f"Updated to {plan.to_version} (not relaunched)")

    # 3) launch new version and wait for it to report healthy.
    # The success result is written *before* launching, because the new version
    # reads it on startup (consume_last_update_result) to show "Updated to X".
    # A rollback below overwrites it, and the old version then reads that instead.
    success_msg = f"Updated {plan.from_version} -> {plan.to_version}"
    _atomic_write_json(Path(plan.result_file), {
        "status": "success", "message": success_msg, "from_version": plan.from_version,
        "to_version": plan.to_version, "finished_at": time.time(),
    })
    health_path = Path(plan.health_file)
    health_path.unlink(missing_ok=True)
    started_wall = time.time()
    problem = None
    proc = None
    try:
        proc = launch(exe, plan.launch_args, cwd)
    except OSError as exc:
        problem = f"new version failed to start: {exc}"

    deadline = clock() + plan.health_timeout_s
    while problem is None:
        health = _read_health(health_path)
        if health and health.get("version") == plan.to_version and health.get("time", 0) >= started_wall - 1:
            break
        if proc is not None and proc.poll() is not None:
            problem = f"new version exited with code {proc.poll()} before reporting healthy"
            break
        if clock() > deadline:
            problem = f"new version did not report healthy within {plan.health_timeout_s:.0f}s"
            break
        sleep(poll_interval_s)

    if problem is None:
        rmtree_quiet(backup)
        # result file already written before launch (and maybe consumed by now): don't rewrite
        return finish("success", success_msg, write=False)

    # 4) rollback
    log.error("Rolling back: %s", problem)
    if proc is not None and proc.poll() is None:
        try:
            proc.terminate()
        except OSError:
            pass
    if plan.stop_processes:
        stop_procs(install)
    try:
        _rename_with_retry(install, failed_dir, rename_attempts, poll_interval_s, sleep)
        _rename_with_retry(backup, install, rename_attempts, poll_interval_s, sleep)
    except OSError as exc:
        return finish("failed", f"{problem}; rollback also failed ({exc}). Previous version is in {backup}")
    rmtree_quiet(failed_dir)
    relaunch_old()
    return finish("rolled_back", f"{problem}; restored {plan.from_version}")
