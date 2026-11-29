#!/usr/bin/env python3
"""Build ``manifest.json`` for the release zips and upload everything to the
GitLab Generic Package Registry. Stdlib only, so it runs on a bare python image.

Zip names must follow ``<APP>-<version>-<platform>.zip`` where platform is a key
the client knows: ``windows-x86_64``, ``linux-x86_64``, ``linux-aarch64``.

    python ci/scripts/publish_release.py \
        --dist dist/release --version 1.4.0 --package myapp \
        [--notes-file notes.md] [--min-version 1.2.0] [--dry-run]

Environment (provided by GitLab CI): CI_API_V4_URL, CI_PROJECT_ID, CI_JOB_TOKEN.
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import os
import re
import sys
import urllib.error
import urllib.request
from pathlib import Path

PLATFORM_RE = re.compile(r"-(windows-x86_64|linux-x86_64|linux-aarch64)\.zip$")


def sha256_of(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for block in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def build_manifest(dist: Path, version: str, package: str, notes: str, min_version: str | None) -> dict:
    platforms = {}
    for zip_path in sorted(dist.glob("*.zip")):
        m = PLATFORM_RE.search(zip_path.name)
        if not m:
            print(f"skip {zip_path.name}: no platform suffix", file=sys.stderr)
            continue
        if f"-{version}-" not in zip_path.name:
            raise SystemExit(f"{zip_path.name} does not contain version {version}")
        platforms[m.group(1)] = {
            "file": zip_path.name,
            "size": zip_path.stat().st_size,
            "sha256": sha256_of(zip_path),
        }
    if not platforms:
        raise SystemExit(f"No release zips found in {dist}")
    return {
        "schema": 1,
        "app": package,
        "version": version,
        "released_at": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "min_version": min_version or None,
        "notes": notes,
        "platforms": platforms,
        "signature": None,
    }


def upload(path: Path, url: str, token: str) -> None:
    size = path.stat().st_size
    with open(path, "rb") as fh:
        req = urllib.request.Request(
            url, data=fh, method="PUT",
            headers={"JOB-TOKEN": token, "Content-Length": str(size), "Content-Type": "application/octet-stream"},
        )
        try:
            with urllib.request.urlopen(req, timeout=600) as resp:
                print(f"uploaded {path.name} ({size} bytes): HTTP {resp.status}")
        except urllib.error.HTTPError as exc:
            raise SystemExit(f"upload of {path.name} failed: HTTP {exc.code} {exc.read()[:300]!r}")


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--dist", type=Path, required=True)
    p.add_argument("--version", required=True)
    p.add_argument("--package", required=True)
    p.add_argument("--notes-file", type=Path)
    p.add_argument("--notes", default="")
    p.add_argument("--min-version", default="")
    p.add_argument("--dry-run", action="store_true")
    args = p.parse_args()

    version = args.version.lstrip("vV")
    notes = args.notes_file.read_text(encoding="utf-8") if args.notes_file and args.notes_file.exists() else args.notes
    manifest = build_manifest(args.dist, version, args.package, notes.strip(), args.min_version.lstrip("vV") or None)
    manifest_path = args.dist / "manifest.json"
    manifest_path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    print(json.dumps(manifest, indent=2))

    if args.dry_run:
        return 0
    base = f"{os.environ['CI_API_V4_URL']}/projects/{os.environ['CI_PROJECT_ID']}/packages/generic/{args.package}/{version}"
    token = os.environ["CI_JOB_TOKEN"]
    # zips first, manifest last: a client never sees a manifest whose files are missing
    for entry in manifest["platforms"].values():
        upload(args.dist / entry["file"], f"{base}/{entry['file']}", token)
    upload(manifest_path, f"{base}/manifest.json", token)

    # dotenv for the release job (links to the uploaded files)
    with open("release.env", "w", encoding="utf-8") as fh:
        fh.write(f"PACKAGE_BASE_URL={base}\n")
        for key, entry in manifest["platforms"].items():
            fh.write(f"ASSET_{key.upper().replace('-', '_')}={entry['file']}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
