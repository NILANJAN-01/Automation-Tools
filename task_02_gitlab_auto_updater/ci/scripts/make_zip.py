#!/usr/bin/env python3
"""Zip the PyInstaller onedir folder, keeping Unix permissions and symlinks.

    python ci/scripts/make_zip.py dist/MyApp dist/release/MyApp-1.4.0-linux-x86_64.zip

Same command on Windows and Linux runners, with no dependency on ``zip`` or
``Compress-Archive`` (which is slow and has a 2 GB limit).
The folder itself becomes the top-level entry in the zip (``MyApp/...``).
"""

import os
import stat
import sys
import zipfile
from pathlib import Path


def make_zip(src: Path, out: Path) -> None:
    out.parent.mkdir(parents=True, exist_ok=True)
    base = src.parent
    with zipfile.ZipFile(out, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        for root, dirs, files in os.walk(src, followlinks=False):
            root_p = Path(root)
            for name in sorted(dirs):
                d = root_p / name
                if d.is_symlink():
                    files.append(name)  # store link, don't descend
            dirs[:] = sorted(n for n in dirs if not (root_p / n).is_symlink())
            for name in sorted(files):
                path = root_p / name
                arc = path.relative_to(base).as_posix()
                if path.is_symlink():
                    info = zipfile.ZipInfo(arc)
                    info.create_system = 3
                    info.external_attr = (stat.S_IFLNK | 0o777) << 16
                    zf.writestr(info, os.readlink(path))
                else:
                    zf.write(path, arc)  # stores st_mode -> exec bits survive


if __name__ == "__main__":
    if len(sys.argv) != 3:
        sys.exit("usage: make_zip.py <folder> <out.zip>")
    make_zip(Path(sys.argv[1]), Path(sys.argv[2]))
    print(sys.argv[2])
