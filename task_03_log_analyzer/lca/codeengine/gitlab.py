"""Read-only GitLab REST v4 client (standard library only).

Uses only GET requests. The token goes in the PRIVATE-TOKEN header and is never logged or put
in error messages. Plain http is refused except for localhost, so a token is never sent in clear.
"""
from __future__ import annotations

import json
import os
import shutil
import ssl
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Dict, List, Optional


class GitLabError(Exception):
    def __init__(self, message: str, status: Optional[int] = None):
        super().__init__(message)
        self.status = status


class GitLabClient:
    def __init__(self, base_url: str, token: str, ca_bundle: Optional[str] = None, timeout: float = 60):
        u = urllib.parse.urlparse(base_url.strip().rstrip("/"))
        if u.scheme not in ("http", "https") or not u.netloc:
            raise GitLabError("GitLab URL must look like https://gitlab.example.com")
        if u.scheme == "http" and u.hostname not in ("localhost", "127.0.0.1", "::1"):
            raise GitLabError("refusing plain http: the token would be sent unencrypted; use https")
        if not token:
            raise GitLabError("no GitLab token set")
        self.base = "%s://%s%s" % (u.scheme, u.netloc, u.path)
        self.host = u.hostname or ""
        self._token = token
        self.timeout = timeout
        self.ctx = ssl.create_default_context(cafile=ca_bundle) if ca_bundle else ssl.create_default_context()

    def __repr__(self) -> str:  # never show the token
        return "GitLabClient(%r)" % self.base

    def _open(self, path: str, params: Optional[Dict[str, Any]] = None):
        url = "%s/api/v4%s" % (self.base, path)
        if params:
            url += "?" + urllib.parse.urlencode({k: v for k, v in params.items() if v is not None})
        req = urllib.request.Request(url, headers={"PRIVATE-TOKEN": self._token, "User-Agent": "LogAnalyzer"})
        try:
            return urllib.request.urlopen(req, timeout=self.timeout, context=self.ctx if url.startswith("https") else None)
        except urllib.error.HTTPError as e:
            msg = {401: "token rejected (401): check it is valid and has read_api and read_repository",
                   403: "access denied (403): the token cannot read this project",
                   404: "not found (404): check the project path and ref, and that the token can see it"}.get(e.code)
            raise GitLabError(msg or "GitLab returned HTTP %d for %s" % (e.code, path), e.code) from None
        except urllib.error.URLError as e:
            raise GitLabError("cannot reach %s: %s" % (self.base, e.reason)) from None

    def _json(self, path: str, params=None) -> Any:
        with self._open(path, params) as r:
            return json.loads(r.read().decode("utf-8"))

    @staticmethod
    def _q(s: str) -> str:
        return urllib.parse.quote(str(s), safe="")

    def current_user(self) -> Dict[str, Any]:
        u = self._json("/user")
        return {"username": u.get("username"), "name": u.get("name")}

    def project(self, path_or_id: str) -> Dict[str, Any]:
        return self._json("/projects/%s" % self._q(path_or_id))

    def resolve_commit(self, project_id: Any, ref: str) -> str:
        return self._json("/projects/%s/repository/commits/%s" % (self._q(project_id), self._q(ref)))["id"]

    def download_archive(self, project_id: Any, sha: str, dest: str) -> int:
        """Stream the repository zip at `sha` to `dest`. Returns bytes written."""
        with self._open("/projects/%s/repository/archive.zip" % self._q(project_id), {"sha": sha}) as r, \
                open(dest, "wb") as f:
            shutil.copyfileobj(r, f, 1 << 20)
        return os.path.getsize(dest)

    def file_commits(self, project_id: Any, path: str, ref: str, n: int = 5) -> List[Dict[str, Any]]:
        rows = self._json("/projects/%s/repository/commits" % self._q(project_id),
                          {"path": path, "ref_name": ref, "per_page": n})
        return [{"id": c.get("short_id") or c.get("id", "")[:8], "title": c.get("title", ""),
                 "author": c.get("author_name", ""), "date": (c.get("created_at") or "")[:10],
                 "url": c.get("web_url")} for c in rows]

    def search_projects(self, text: str, n: int = 20) -> List[Dict[str, Any]]:
        rows = self._json("/projects", {"search": text, "simple": "true", "per_page": n, "membership": None})
        return [{"id": p["id"], "path": p["path_with_namespace"], "default_branch": p.get("default_branch")}
                for p in rows]
