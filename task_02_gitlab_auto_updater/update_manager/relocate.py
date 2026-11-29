"""First run of the first updater-enabled version: move into the standard
per-user install folder and create a shortcut.

Users who extracted the zip to Downloads/Desktop/OneDrive run
``ensure_standard_location()`` once at startup; if it returns
``needs_restart=True`` the app was copied and relaunched from the new place
and the current process should quit.
"""

from __future__ import annotations

import logging
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

from .config import UpdaterConfig
from .platform_utils import IS_WINDOWS, is_frozen, same_path, spawn_detached, standard_install_dir
from .staging import backup_dir_for, rmtree_quiet

log = logging.getLogger(__name__)


@dataclass
class RelocationResult:
    needs_restart: bool
    install_dir: Path | None
    old_dir: Path | None = None
    message: str = ""


def ensure_standard_location(
    config: UpdaterConfig,
    *,
    create_shortcut: bool = True,
    desktop_shortcut: bool = False,
    icon_relpath: str | None = None,
) -> RelocationResult:
    current = config.resolved_install_dir()
    if not is_frozen() or current is None:
        return RelocationResult(False, current, message="Running from source; not relocating")

    target = standard_install_dir(config.app_name)
    if same_path(current, target):
        if create_shortcut:
            _safe_shortcuts(config, target, desktop_shortcut, icon_relpath)
        return RelocationResult(False, target, message="Already in the standard location")

    log.info("Relocating %s -> %s", current, target)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.parent / f"{target.name}.relocating"
    rmtree_quiet(tmp)
    try:
        shutil.copytree(current, tmp, symlinks=True)
        if target.exists():
            backup = backup_dir_for(target)
            rmtree_quiet(backup)
            target.rename(backup)
            tmp.rename(target)
            rmtree_quiet(backup)
        else:
            tmp.rename(target)
    except OSError as exc:
        rmtree_quiet(tmp)
        log.error("Relocation failed, keep running from %s: %s", current, exc)
        return RelocationResult(False, current, message=f"Relocation failed: {exc}")

    if create_shortcut:
        _safe_shortcuts(config, target, desktop_shortcut, icon_relpath)

    spawn_detached([str(target / config.exe_file), *config.extra_launch_args], cwd=target.parent)
    return RelocationResult(
        True,
        target,
        old_dir=current,
        message=f"Installed to {target}. The copy in {current} can be deleted.",
    )


def remove_old_copy(old_dir: Path, exe_file: str) -> bool:
    """Delete the original extracted copy. Only call after asking the user, and
    only on a folder that really is an old copy of this app."""
    if not (old_dir / exe_file).is_file():
        return False
    rmtree_quiet(old_dir)
    return not old_dir.exists()


# --------------------------------------------------------------------------- shortcuts
def _safe_shortcuts(config: UpdaterConfig, install_dir: Path, desktop: bool, icon_relpath: str | None) -> None:
    try:
        create_shortcuts(config, install_dir, desktop=desktop, icon_relpath=icon_relpath)
    except Exception as exc:  # a missing shortcut must never block the app
        log.warning("Could not create shortcut: %s", exc)


def create_shortcuts(config: UpdaterConfig, install_dir: Path, *, desktop: bool = False,
                     icon_relpath: str | None = None) -> list[Path]:
    exe = install_dir / config.exe_file
    icon = install_dir / icon_relpath if icon_relpath else exe
    made: list[Path] = []
    if IS_WINDOWS:
        import os

        appdata = Path(os.environ["APPDATA"])
        targets = [appdata / "Microsoft" / "Windows" / "Start Menu" / "Programs" / f"{config.app_name}.lnk"]
        if desktop:
            targets.append(Path.home() / "Desktop" / f"{config.app_name}.lnk")
        for lnk in targets:
            lnk.parent.mkdir(parents=True, exist_ok=True)
            ps = (
                "$s=(New-Object -ComObject WScript.Shell).CreateShortcut($env:LNK);"
                "$s.TargetPath=$env:TARGET;$s.WorkingDirectory=$env:WORKDIR;"
                "$s.IconLocation=$env:ICON;$s.Save()"
            )
            env = {**os.environ, "LNK": str(lnk), "TARGET": str(exe), "WORKDIR": str(install_dir), "ICON": str(icon)}
            subprocess.run(
                ["powershell", "-NoProfile", "-NonInteractive", "-Command", ps],
                env=env, check=True, capture_output=True, timeout=30,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            made.append(lnk)
    else:
        apps = Path.home() / ".local" / "share" / "applications"
        apps.mkdir(parents=True, exist_ok=True)
        desktop_file = apps / f"{config.app_name.lower()}.desktop"
        desktop_file.write_text(
            "[Desktop Entry]\n"
            "Type=Application\n"
            f"Name={config.app_name}\n"
            f'Exec="{exe}" %U\n'
            f"Path={install_dir}\n"
            f"Icon={icon}\n"
            "Terminal=false\n"
            "Categories=Development;Utility;\n",
            encoding="utf-8",
        )
        desktop_file.chmod(0o755)
        made.append(desktop_file)
        if desktop:
            d = Path.home() / "Desktop"
            if d.is_dir():
                link = d / desktop_file.name
                shutil.copy2(desktop_file, link)
                made.append(link)
    return made
