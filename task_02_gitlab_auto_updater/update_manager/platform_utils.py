"""OS-specific paths and process helpers. Nothing here talks to the network."""

from __future__ import annotations

import os
import platform
import subprocess
import sys
from pathlib import Path

IS_WINDOWS = sys.platform == "win32"
IS_LINUX = sys.platform.startswith("linux")

_ARCH_ALIASES = {
    "amd64": "x86_64",
    "x86_64": "x86_64",
    "x64": "x86_64",
    "arm64": "aarch64",
    "aarch64": "aarch64",
}


def platform_key() -> str:
    """Key used in ``manifest.json`` to pick the right zip, e.g. ``windows-x86_64``."""
    if IS_WINDOWS:
        os_name = "windows"
    elif IS_LINUX:
        os_name = "linux"
    else:
        os_name = sys.platform
    machine = platform.machine().lower()
    return f"{os_name}-{_ARCH_ALIASES.get(machine, machine)}"


def exe_filename(name: str) -> str:
    """``"MyApp"`` -> ``"MyApp.exe"`` on Windows, ``"MyApp"`` elsewhere."""
    if IS_WINDOWS and not name.lower().endswith(".exe"):
        return name + ".exe"
    return name


def is_frozen() -> bool:
    """True when running from a PyInstaller build."""
    return bool(getattr(sys, "frozen", False))


def running_install_dir() -> Path | None:
    """Folder that contains the running app's executable (PyInstaller onedir)."""
    if not is_frozen():
        return None
    return Path(sys.executable).resolve().parent


def standard_install_dir(app_name: str) -> Path:
    """Per-user install location that never needs admin rights."""
    if IS_WINDOWS:
        base = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local")
        return base / "Programs" / app_name
    base = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share")
    return base / app_name


def default_data_dir(app_name: str) -> Path:
    """Per-user folder for the updater's downloads, state and logs.

    Deliberately outside the install folder so an update never touches it.
    """
    if IS_WINDOWS:
        base = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local")
        return base / app_name / "updater"
    base = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state")
    return base / app_name / "updater"


def clean_child_env() -> dict[str, str]:
    """Environment for launching another PyInstaller program from a PyInstaller program.

    A PyInstaller bootloader leaves variables behind (``_PYI_*``, ``_MEIPASS2``,
    a modified ``LD_LIBRARY_PATH`` on Linux) that confuse a *different*
    PyInstaller program started as a child. Strip them.
    """
    env = dict(os.environ)
    for key in list(env):
        if key.startswith("_PYI_") or key == "_MEIPASS2":
            env.pop(key, None)
    env["PYINSTALLER_RESET_ENVIRONMENT"] = "1"
    for var in ("LD_LIBRARY_PATH",):
        orig = env.pop(var + "_ORIG", None)
        if orig is not None:
            env[var] = orig
        elif is_frozen():
            env.pop(var, None)
    return env


def spawn_detached(args: list[str], cwd: Path | str, env: dict[str, str] | None = None) -> subprocess.Popen:
    """Start a process that survives the parent exiting."""
    kwargs: dict = {
        "cwd": str(cwd),
        "env": env if env is not None else clean_child_env(),
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "close_fds": True,
    }
    if IS_WINDOWS:
        kwargs["creationflags"] = (
            subprocess.DETACHED_PROCESS
            | subprocess.CREATE_NEW_PROCESS_GROUP
            | getattr(subprocess, "CREATE_NO_WINDOW", 0)
        )
    else:
        kwargs["start_new_session"] = True
    return subprocess.Popen(args, **kwargs)


def is_dir_writable(path: Path) -> bool:
    """Really try to create a file; ``os.access`` lies on Windows ACLs."""
    try:
        path.mkdir(parents=True, exist_ok=True)
        probe = path / f".write-test-{os.getpid()}"
        probe.write_bytes(b"")
        probe.unlink()
        return True
    except OSError:
        return False


def same_path(a: Path | str, b: Path | str) -> bool:
    return os.path.normcase(os.path.abspath(a)) == os.path.normcase(os.path.abspath(b))


def is_within(child: Path | str, parent: Path | str) -> bool:
    c = os.path.normcase(os.path.abspath(child))
    p = os.path.normcase(os.path.abspath(parent))
    return c == p or c.startswith(p.rstrip("\\/") + os.sep)
