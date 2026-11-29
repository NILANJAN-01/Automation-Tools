"""Resumable, checksum-verified download of a release zip."""

from __future__ import annotations

import hashlib
import json
import logging
import shutil
import threading
from pathlib import Path
from typing import Callable

from .errors import ErrorKind, UpdateError
from .gitlab_client import GitLabClient
from .manifest import PlatformAsset

log = logging.getLogger(__name__)

ProgressFn = Callable[[int, int], None]  # (bytes_done, bytes_total)
_CHUNK = 256 * 1024


def sha256_of(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for block in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def download_asset(
    client: GitLabClient,
    url: str,
    asset: PlatformAsset,
    dest_dir: Path,
    *,
    progress: ProgressFn | None = None,
    cancel_event: threading.Event | None = None,
) -> Path:
    """Download ``url`` to ``dest_dir/asset.file`` and verify size + sha256.

    A partial ``.part`` file from an earlier attempt is resumed with an HTTP
    Range request if it belongs to the same file (same sha256). Returns the
    path of the verified file.
    """
    dest_dir.mkdir(parents=True, exist_ok=True)
    final = dest_dir / asset.file
    part = dest_dir / (asset.file + ".part")
    meta = dest_dir / (asset.file + ".part.json")

    if final.exists():
        if final.stat().st_size == asset.size and sha256_of(final) == asset.sha256:
            if progress:
                progress(asset.size, asset.size)
            return final
        final.unlink()

    # Throw away a partial download that belongs to a different build.
    if part.exists():
        try:
            same = json.loads(meta.read_text()).get("sha256") == asset.sha256
        except (OSError, ValueError):
            same = False
        if not same or part.stat().st_size > asset.size:
            part.unlink()

    free = shutil.disk_usage(dest_dir).free
    if free < asset.size * 1.1:
        raise UpdateError(ErrorKind.DISK, f"Not enough disk space to download the update ({asset.size // 2**20} MB)")

    meta.write_text(json.dumps({"sha256": asset.sha256, "url": url}))
    have = part.stat().st_size if part.exists() else 0
    headers = {"Range": f"bytes={have}-"} if have else {}

    resp = client.request("GET", url, headers=headers, stream=True)
    try:
        if have and resp.status_code == 206:
            mode = "ab"
            log.info("Resuming download at %d/%d bytes", have, asset.size)
        elif have and resp.status_code == 416:
            mode = None  # server says we already have everything
        else:
            mode, have = "wb", 0  # 200: server ignored Range -> start over

        if mode is not None:
            with open(part, mode) as fh:
                for chunk in resp.iter_content(_CHUNK):
                    if cancel_event is not None and cancel_event.is_set():
                        raise UpdateError(ErrorKind.CANCELLED, "Download cancelled (it will resume next time)")
                    if not chunk:
                        continue
                    fh.write(chunk)
                    have += len(chunk)
                    if have > asset.size:
                        break
                    if progress:
                        progress(have, asset.size)
    except OSError as exc:  # includes requests.RequestException: connection dropped mid-stream
        raise UpdateError(ErrorKind.OFFLINE, f"Download interrupted (will resume): {exc}") from None
    finally:
        resp.close()

    size = part.stat().st_size if part.exists() else 0
    if size < asset.size:
        raise UpdateError(ErrorKind.OFFLINE, f"Download incomplete ({size}/{asset.size} bytes); will resume")
    digest = sha256_of(part)
    if size != asset.size or digest != asset.sha256:
        part.unlink(missing_ok=True)
        meta.unlink(missing_ok=True)
        raise UpdateError(
            ErrorKind.CHECKSUM,
            f"Downloaded file does not match the release checksum (size {size}, sha256 {digest[:12]}...)",
        )
    part.replace(final)
    meta.unlink(missing_ok=True)
    return final
