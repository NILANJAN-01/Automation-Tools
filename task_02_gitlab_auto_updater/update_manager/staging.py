"""Unpack a verified zip into ``<install_dir>.new`` next to the install folder.

Staging next to the install folder keeps it on the same drive, so the final
swap is a fast rename rather than a 300 MB copy.
"""

from __future__ import annotations

import json
import os
import shutil
import stat
import sys
import zipfile
from pathlib import Path

from .errors import ErrorKind, UpdateError
from .platform_utils import IS_WINDOWS, is_within

STAGED_MARKER = ".update_staged.json"


def staging_dir_for(install_dir: Path) -> Path:
    return install_dir.parent / f"{install_dir.name}.new"


def backup_dir_for(install_dir: Path) -> Path:
    return install_dir.parent / f"{install_dir.name}.old"


def rmtree_quiet(path: Path) -> None:
    """Delete a file/folder, clearing read-only flags; never raises."""

    def _retry(func, p, _exc):
        try:
            os.chmod(p, stat.S_IWRITE)
            func(p)
        except OSError:
            pass

    try:
        if path.is_symlink() or path.is_file():
            path.unlink(missing_ok=True)
        elif path.exists():
            if sys.version_info >= (3, 12):
                shutil.rmtree(path, onexc=_retry)
            else:  # pragma: no cover
                shutil.rmtree(path, onerror=_retry)
    except OSError:
        pass


def extract_zip(zip_path: Path, dest: Path) -> None:
    """Extract with zip-slip protection, Unix permissions and symlinks preserved.

    ``zipfile.extractall`` drops the executable bit on Linux, which would
    leave ``MyApp``, ``adb`` and ``scrcpy`` unrunnable.
    """
    dest.mkdir(parents=True, exist_ok=True)
    root = dest.resolve()
    with zipfile.ZipFile(zip_path) as zf:
        for info in zf.infolist():
            name = info.filename.replace("\\", "/")
            if not name or name.startswith("/") or ".." in Path(name).parts:
                raise UpdateError(ErrorKind.INVALID_MANIFEST, f"Unsafe path in update zip: {info.filename!r}")
            target = root / name
            if not is_within(target, root):
                raise UpdateError(ErrorKind.INVALID_MANIFEST, f"Unsafe path in update zip: {info.filename!r}")

            unix_mode = info.external_attr >> 16
            if info.is_dir():
                target.mkdir(parents=True, exist_ok=True)
                continue
            target.parent.mkdir(parents=True, exist_ok=True)

            if stat.S_ISLNK(unix_mode):
                link = zf.read(info).decode("utf-8")
                if not is_within((target.parent / link), root):
                    raise UpdateError(ErrorKind.INVALID_MANIFEST, f"Unsafe symlink in update zip: {name} -> {link}")
                if IS_WINDOWS:
                    continue  # Windows builds don't contain symlinks
                target.unlink(missing_ok=True)
                os.symlink(link, target)
                continue

            with zf.open(info) as src, open(target, "wb") as out:
                shutil.copyfileobj(src, out, 1024 * 1024)
            perms = unix_mode & 0o777
            if perms and not IS_WINDOWS:
                os.chmod(target, perms)


def find_app_root(extracted: Path, exe_file: str) -> Path:
    """The zip may contain ``MyApp/MyApp.exe`` or ``MyApp.exe`` at the top."""
    if (extracted / exe_file).is_file():
        return extracted
    children = [p for p in extracted.iterdir() if p.is_dir()]
    for child in children:
        if (child / exe_file).is_file():
            return child
    raise UpdateError(ErrorKind.INVALID_MANIFEST, f"Update zip does not contain {exe_file}")


def stage_update(zip_path: Path, install_dir: Path, exe_file: str, version: str, sha256: str) -> Path:
    staging = staging_dir_for(install_dir)
    tmp = install_dir.parent / f"{install_dir.name}.new.tmp"
    rmtree_quiet(tmp)
    rmtree_quiet(staging)
    try:
        extract_zip(zip_path, tmp)
        root = find_app_root(tmp, exe_file)
        if root == tmp:
            tmp.rename(staging)
        else:
            root.rename(staging)
            rmtree_quiet(tmp)
        if not IS_WINDOWS:
            exe = staging / exe_file
            exe.chmod(exe.stat().st_mode | 0o111)
        (staging / STAGED_MARKER).write_text(
            json.dumps({"version": version, "sha256": sha256, "exe_file": exe_file}), encoding="utf-8"
        )
    except zipfile.BadZipFile as exc:
        rmtree_quiet(tmp)
        rmtree_quiet(staging)
        raise UpdateError(ErrorKind.CHECKSUM, f"Update zip is corrupt: {exc}") from None
    except BaseException:
        rmtree_quiet(tmp)
        rmtree_quiet(staging)
        raise
    return staging


def read_staged(install_dir: Path) -> dict | None:
    """Info about an already unpacked update, or None."""
    staging = staging_dir_for(install_dir)
    marker = staging / STAGED_MARKER
    try:
        info = json.loads(marker.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not (staging / info.get("exe_file", "")).is_file():
        return None
    return info
