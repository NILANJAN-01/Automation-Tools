"""Diagnostics CLI for the update manager. The library itself lives in ``update_manager/``.

    python main.py platform
        Show this machine's platform key and the paths the updater would use.

    python main.py check --gitlab-url https://gitlab.example.com --project group/app --package myapp [--current 1.0.0]
        Ask GitLab what the latest release is, the same way the app does.
        The token comes from the GITLAB_TOKEN environment variable, otherwise
        it is prompted for (read_api scope). It is not stored.

    python main.py verify-manifest dist/release/manifest.json [--zips dist/release]
        Validate a manifest, and with --zips also check every zip's size and SHA-256.
"""

from __future__ import annotations

import argparse
import getpass
import json
import os
import sys
from pathlib import Path

from update_manager import platform_utils
from update_manager.auth import AuthManager, Credential, TokenStore
from update_manager.config import UpdaterConfig
from update_manager.downloader import sha256_of
from update_manager.errors import UpdateError
from update_manager.gitlab_client import GitLabClient
from update_manager.manifest import parse_manifest
from update_manager.version import is_newer


class _NoStore(TokenStore):
    """Keeps the token in memory only, for this one run."""

    def __init__(self, token: str):
        self.cred = Credential(kind="pat", access_token=token)

    def load(self):
        return self.cred

    def save(self, cred):
        self.cred = cred

    def clear(self):
        self.cred = None


def cmd_platform(_args) -> int:
    app = "MyApp"
    print(f"platform key      : {platform_utils.platform_key()}")
    print(f"install dir (std) : {platform_utils.standard_install_dir(app)}")
    print(f"data dir          : {platform_utils.default_data_dir(app)}")
    print("(paths shown for app_name='MyApp')")
    return 0


def cmd_check(args) -> int:
    token = os.environ.get("GITLAB_TOKEN") or getpass.getpass("GitLab token (read_api): ")
    config = UpdaterConfig(
        app_name="update-check", exe_name="none", current_version=args.current,
        gitlab_url=args.gitlab_url, project_id=args.project, package_name=args.package,
        verify_tls=args.ca_bundle or True,
    )
    client = GitLabClient(config, AuthManager(config, store=_NoStore(token)))
    try:
        client.check_access()
        manifest = client.latest_manifest()
    except UpdateError as exc:
        print(f"error ({exc.kind.value}): {exc.message}", file=sys.stderr)
        return 1
    if manifest is None:
        print("No release with a vX.Y.Z tag found.")
        return 1
    print(f"latest version : {manifest.version}  (released {manifest.released_at})")
    print(f"newer than {args.current}: {is_newer(manifest.version, args.current)}")
    print(f"mandatory      : {manifest.is_mandatory_for(args.current)}  (min_version={manifest.min_version})")
    for key, asset in sorted(manifest.platforms.items()):
        mark = "  <- this machine" if key == platform_utils.platform_key() else ""
        print(f"  {key:16} {asset.file}  {asset.size / 2**20:.1f} MB{mark}")
    if manifest.notes:
        print("notes:\n  " + manifest.notes.replace("\n", "\n  "))
    return 0


def cmd_verify_manifest(args) -> int:
    try:
        manifest = parse_manifest(json.loads(Path(args.manifest).read_text(encoding="utf-8")))
    except (OSError, ValueError, UpdateError) as exc:
        print(f"invalid: {exc}", file=sys.stderr)
        return 1
    print(f"manifest ok: version {manifest.version}, platforms {', '.join(sorted(manifest.platforms))}")
    if not args.zips:
        return 0
    bad = 0
    for key, asset in sorted(manifest.platforms.items()):
        path = Path(args.zips) / asset.file
        if not path.is_file():
            print(f"  {key}: MISSING {path}")
            bad += 1
        elif path.stat().st_size != asset.size or sha256_of(path) != asset.sha256:
            print(f"  {key}: MISMATCH {path}")
            bad += 1
        else:
            print(f"  {key}: ok")
    return 1 if bad else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("platform", help="show platform key and default paths").set_defaults(func=cmd_platform)

    p = sub.add_parser("check", help="ask GitLab for the latest release")
    p.add_argument("--gitlab-url", required=True)
    p.add_argument("--project", required=True, help="group/project or numeric ID")
    p.add_argument("--package", required=True, help="generic package name used by CI")
    p.add_argument("--current", default="0.0.0", help="version to compare against")
    p.add_argument("--ca-bundle", help="path to a corporate CA bundle (.pem)")
    p.set_defaults(func=cmd_check)

    p = sub.add_parser("verify-manifest", help="validate a manifest.json (and its zips)")
    p.add_argument("manifest")
    p.add_argument("--zips", help="folder with the release zips")
    p.set_defaults(func=cmd_verify_manifest)

    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
