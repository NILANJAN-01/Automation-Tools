"""Shared test kit: a fake GitLab HTTP server, a base TestCase and builders for fake app zips.

Named ``um_testkit`` so it never collides with a host app's own test helpers
(``conftest.py``, ``helpers.py``...) when these tests are vendored into another repo.
"""

from __future__ import annotations

import hashlib
import http.server
import json
import re
import shutil
import sys
import tempfile
import threading
import unittest
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

# Repo root = nearest parent folder that contains the update_manager package,
# so the tests work from tests/ or from a nested tests/update_manager_tests/.
ROOT = next(p for p in Path(__file__).resolve().parents if (p / "update_manager" / "__init__.py").is_file())
for _p in (str(ROOT), str(Path(__file__).resolve().parent)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from update_manager.auth import AuthManager, Credential, TokenStore  # noqa: E402
from update_manager.config import UpdaterConfig  # noqa: E402
from update_manager.platform_utils import exe_filename  # noqa: E402

TOKEN = "good-token"
PROJECT = "group/myapp"
PACKAGE = "myapp"
PLATFORM = "windows-x86_64"


# --------------------------------------------------------------------------- token store
class MemoryStore(TokenStore):
    """Never touches the real OS keychain during tests."""

    def __init__(self, cred: Credential | None = None):
        self.cred = cred

    def load(self):
        return self.cred

    def save(self, cred):
        self.cred = cred

    def clear(self):
        self.cred = None


# --------------------------------------------------------------------------- fake GitLab
@dataclass
class FakeGitLab:
    url: str = ""
    releases: list[dict] = field(default_factory=list)
    files: dict[str, bytes] = field(default_factory=dict)  # "version/file" -> bytes
    requests: list[tuple[str, dict]] = field(default_factory=list)
    token_posts: list[dict] = field(default_factory=list)
    drop_after_bytes: int | None = None  # simulate a connection drop once
    ignore_range: bool = False

    def add_release(self, version: str, files: dict[str, bytes], manifest: dict | None = None) -> None:
        self.releases.insert(0, {"tag_name": f"v{version}", "upcoming_release": False})
        for name, data in files.items():
            self.files[f"{version}/{name}"] = data
        if manifest is not None:
            self.files[f"{version}/manifest.json"] = json.dumps(manifest).encode()


def _handler_for(state: FakeGitLab):
    pkg_re = re.compile(rf"^/api/v4/projects/{re.escape(PROJECT)}/packages/generic/{PACKAGE}/([^/]+)/([^/]+)$")

    class Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *a):
            pass

        def _send(self, code, body=b"", ctype="application/json", headers=None):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            for k, v in (headers or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self):  # noqa: N802 - fake /oauth/token
            length = int(self.headers.get("Content-Length") or 0)
            form = {k: v[0] for k, v in parse_qs(self.rfile.read(length).decode()).items()}
            state.token_posts.append(form)
            if urlparse(self.path).path != "/oauth/token":
                return self._send(404)
            ok = (form.get("grant_type") == "authorization_code" and form.get("code") == "the-code"
                  and form.get("code_verifier")) or (
                form.get("grant_type") == "refresh_token" and form.get("refresh_token") == "r1")
            if not ok:
                return self._send(400, b'{"error":"invalid_grant"}')
            body = {"access_token": TOKEN, "refresh_token": "r1", "expires_in": 7200, "token_type": "Bearer"}
            return self._send(200, json.dumps(body).encode())

        def do_GET(self):  # noqa: N802
            state.requests.append((self.path, dict(self.headers)))
            if self.headers.get("Authorization") != f"Bearer {TOKEN}":
                return self._send(401, b'{"message":"401 Unauthorized"}')
            path = unquote(urlparse(self.path).path)
            if path == f"/api/v4/projects/{PROJECT}":
                return self._send(200, b'{"id": 1}')
            if path == f"/api/v4/projects/{PROJECT}/releases":
                return self._send(200, json.dumps(state.releases).encode())
            m = pkg_re.match(path)
            if not m:
                return self._send(404, b'{"message":"404 Not found"}')
            key = f"{m.group(1)}/{m.group(2)}"
            if key not in state.files:
                return self._send(404, b'{"message":"404 Not found"}')
            data = state.files[key]
            rng = self.headers.get("Range")
            start = 0
            if rng and not state.ignore_range:
                start = int(rng.split("=")[1].split("-")[0])
                if start >= len(data):
                    return self._send(416, b"")
            body = data[start:]
            code = 206 if start else 200
            if state.drop_after_bytes is not None:
                cut = state.drop_after_bytes
                state.drop_after_bytes = None
                self.send_response(code)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body[:cut])
                self.wfile.flush()
                self.close_connection = True
                return
            hdrs = {"Content-Range": f"bytes {start}-{len(data) - 1}/{len(data)}"} if start else {}
            return self._send(code, body, "application/octet-stream", hdrs)

    return Handler


class _QuietServer(http.server.ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request, client_address):
        pass  # clients hanging up mid-response is what some tests do on purpose


def start_fake_gitlab() -> tuple[FakeGitLab, callable]:
    state = FakeGitLab()
    server = _QuietServer(("127.0.0.1", 0), _handler_for(state))
    state.url = f"http://127.0.0.1:{server.server_address[1]}"
    threading.Thread(target=server.serve_forever, daemon=True).start()

    def stop():
        server.shutdown()
        server.server_close()

    return state, stop


# --------------------------------------------------------------------------- app builders
def make_app_zip(path: Path, version: str, exe_name: str = "MyApp", top_folder: bool = True) -> bytes:
    exe = exe_filename(exe_name)
    prefix = f"{exe_name}/" if top_folder else ""
    with zipfile.ZipFile(path, "w") as zf:
        info = zipfile.ZipInfo(prefix + exe)
        info.external_attr = (0o100755) << 16
        zf.writestr(info, f"exe {version}")
        zf.writestr(prefix + "_internal/lib.dat", f"lib {version}")
        zf.writestr(prefix + "tools/adb.exe", "adb")
    return path.read_bytes()


def manifest_for(version: str, files: dict[str, bytes], min_version: str | None = None) -> dict:
    return {
        "schema": 1,
        "app": PACKAGE,
        "version": version,
        "released_at": "2026-11-29T00:00:00Z",
        "min_version": min_version,
        "notes": f"notes for {version}",
        "platforms": {
            PLATFORM: {"file": name, "size": len(data), "sha256": hashlib.sha256(data).hexdigest()}
            for name, data in files.items()
        },
        "signature": None,
    }


def make_install(dir_: Path, version: str, exe_name: str = "MyApp") -> Path:
    dir_.mkdir(parents=True, exist_ok=True)
    (dir_ / exe_filename(exe_name)).write_text(f"exe {version}")
    (dir_ / "_internal").mkdir(exist_ok=True)
    (dir_ / "_internal" / "lib.dat").write_text(f"lib {version}")
    return dir_


# --------------------------------------------------------------------------- base test case
class TempDirCase(unittest.TestCase):
    """Gives each test a fresh ``self.tmp`` folder."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="um-test-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)


class GitLabCase(TempDirCase):
    """``self.gitlab`` is a running fake GitLab; ``make_config`` / ``signed_in_auth`` build on it."""

    def setUp(self):
        super().setUp()
        self.gitlab, stop = start_fake_gitlab()
        self.addCleanup(stop)

    def make_config(self, current_version: str = "1.0.0", **kw) -> UpdaterConfig:
        defaults = dict(
            app_name="MyApp",
            exe_name="MyApp",
            current_version=current_version,
            gitlab_url=self.gitlab.url,
            project_id=PROJECT,
            package_name=PACKAGE,
            install_dir=self.tmp / "Programs" / "MyApp",
            data_dir=self.tmp / "data",
            request_timeout=5,
        )
        defaults.update(kw)
        return UpdaterConfig(**defaults)

    @staticmethod
    def signed_in_auth(config: UpdaterConfig, token: str = TOKEN) -> AuthManager:
        return AuthManager(config, store=MemoryStore(Credential(kind="pat", access_token=token)))

    def publish(self, version: str, min_version: str | None = None) -> None:
        name = f"MyApp-{version}-{PLATFORM}.zip"
        data = make_app_zip(self.tmp / name, version)
        self.gitlab.add_release(version, {name: data}, manifest_for(version, {name: data}, min_version))
