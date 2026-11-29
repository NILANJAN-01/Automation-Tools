"""Talks to the GitLab REST API: latest release, manifest, package file URLs.

Discovery: ``GET /projects/:id/releases`` (newest first) gives the latest tag;
the manifest and zips are read from the Generic Package Registry at
``/projects/:id/packages/generic/<package>/<version>/<file>``.
"""

from __future__ import annotations

import logging
from typing import Any

import requests

from .auth import AuthManager
from .config import UpdaterConfig
from .errors import ErrorKind, UpdateError
from .manifest import Manifest, parse_manifest
from .version import normalize_version

log = logging.getLogger(__name__)


class GitLabClient:
    def __init__(self, config: UpdaterConfig, auth: AuthManager, session: requests.Session | None = None):
        self.config = config
        self.auth = auth
        self.session = session or requests.Session()
        self.session.headers.setdefault("User-Agent", f"{config.app_name}-updater/{config.current_version}")

    # -- low level -------------------------------------------------------------
    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.auth.access_token()}"}

    def request(self, method: str, url: str, *, quiet: bool = False, **kwargs: Any) -> requests.Response:
        """Authenticated request with error classification and one retry after a
        token refresh."""
        kwargs.setdefault("timeout", self.config.request_timeout)
        kwargs.setdefault("verify", self.config.verify_tls)
        extra_headers = kwargs.pop("headers", {}) or {}
        for attempt in (1, 2):
            headers = {**extra_headers, **self._headers()}
            try:
                resp = self.session.request(method, url, headers=headers, **kwargs)
            except requests.exceptions.SSLError as exc:
                raise UpdateError(ErrorKind.UNKNOWN, f"TLS error talking to GitLab (corporate CA?): {exc}") from None
            except (requests.ConnectionError, requests.Timeout) as exc:
                raise UpdateError(ErrorKind.OFFLINE, f"GitLab unreachable: {exc}", quiet=quiet) from None

            if resp.status_code == 401 and attempt == 1 and self.auth.handle_unauthorized():
                resp.close()
                continue
            if resp.status_code == 401:
                raise UpdateError(ErrorKind.AUTH, "GitLab rejected the token (expired or revoked); sign in again")
            if resp.status_code == 403:
                raise UpdateError(ErrorKind.AUTH, "Your GitLab account has no access to the app's project")
            if resp.status_code == 404:
                raise UpdateError(ErrorKind.NOT_FOUND, f"Not found on GitLab: {url}", quiet=quiet)
            if resp.status_code >= 500:
                raise UpdateError(ErrorKind.OFFLINE, f"GitLab error HTTP {resp.status_code}", quiet=quiet)
            if resp.status_code >= 400 and resp.status_code != 416:
                raise UpdateError(ErrorKind.UNKNOWN, f"GitLab HTTP {resp.status_code}: {resp.text[:200]}")
            return resp
        raise AssertionError("unreachable")

    # -- API -------------------------------------------------------------------
    @property
    def project_api(self) -> str:
        return f"{self.config.api_url}/projects/{self.config.project_ref}"

    def check_access(self) -> dict:
        """Cheap call that proves the token works *and* can see the project."""
        return self.request("GET", self.project_api).json()

    def latest_release_tag(self, *, quiet: bool = False) -> str | None:
        resp = self.request(
            "GET",
            f"{self.project_api}/releases",
            params={"order_by": "released_at", "sort": "desc", "per_page": 20},
            quiet=quiet,
        )
        for release in resp.json():
            if release.get("upcoming_release"):
                continue
            tag = release.get("tag_name")
            try:
                normalize_version(tag)
            except (TypeError, ValueError):
                log.debug("Skipping release with non-version tag %r", tag)
                continue
            return tag
        return None

    def package_file_url(self, version: str, filename: str) -> str:
        return (
            f"{self.project_api}/packages/generic/{self.config.package_name}/"
            f"{normalize_version(version)}/{filename}"
        )

    def fetch_manifest(self, version: str, *, quiet: bool = False) -> Manifest:
        resp = self.request("GET", self.package_file_url(version, self.config.manifest_filename), quiet=quiet)
        try:
            data = resp.json()
        except ValueError:
            raise UpdateError(ErrorKind.INVALID_MANIFEST, "manifest.json is not valid JSON") from None
        manifest = parse_manifest(data)
        if manifest.version != normalize_version(version):
            raise UpdateError(
                ErrorKind.INVALID_MANIFEST,
                f"manifest says {manifest.version} but release tag is {version}",
            )
        return manifest

    def latest_manifest(self, *, quiet: bool = False) -> Manifest | None:
        tag = self.latest_release_tag(quiet=quiet)
        if tag is None:
            return None
        return self.fetch_manifest(tag, quiet=quiet)
