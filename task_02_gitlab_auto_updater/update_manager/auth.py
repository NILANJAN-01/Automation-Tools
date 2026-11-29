"""GitLab credentials: personal access token paste, or browser sign-in (OAuth + PKCE).

Tokens live in the OS keychain (Windows Credential Manager / Linux Secret
Service via ``keyring``). If no keychain is available (headless or minimal
Linux), they fall back to an owner-only file in the updater data folder.
"""

from __future__ import annotations

import base64
import hashlib
import http.server
import json
import logging
import os
import secrets
import threading
import time
import webbrowser
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Callable
from urllib.parse import parse_qs, urlencode, urlparse

import requests

from .config import UpdaterConfig
from .errors import ErrorKind, UpdateError

log = logging.getLogger(__name__)

OAUTH_SCOPE = "read_api"
_REFRESH_MARGIN_S = 120


@dataclass
class Credential:
    kind: str  # "pat" | "oauth"
    access_token: str
    refresh_token: str | None = None
    expires_at: float | None = None
    code_verifier: str | None = None  # GitLab wants it again when refreshing PKCE tokens

    def expiring(self) -> bool:
        return self.expires_at is not None and time.time() > self.expires_at - _REFRESH_MARGIN_S


# --------------------------------------------------------------------------- store
class TokenStore:
    """Keychain first, owner-only JSON file second."""

    def __init__(self, service: str, account: str, fallback_file: Path):
        self.service = service
        self.account = account
        self.fallback_file = fallback_file

    def load(self) -> Credential | None:
        raw = None
        try:
            import keyring

            raw = keyring.get_password(self.service, self.account)
        except Exception as exc:  # no backend, locked keyring, dbus missing...
            log.debug("keyring unavailable for load: %s", exc)
        if raw is None and self.fallback_file.exists():
            try:
                raw = self.fallback_file.read_text(encoding="utf-8")
            except OSError:
                raw = None
        if not raw:
            return None
        try:
            return Credential(**json.loads(raw))
        except (TypeError, ValueError):
            log.warning("Stored credential is unreadable; ignoring it")
            return None

    def save(self, cred: Credential) -> None:
        raw = json.dumps(asdict(cred))
        try:
            import keyring

            keyring.set_password(self.service, self.account, raw)
            self._remove_file()
            return
        except Exception as exc:
            log.info("keyring unavailable (%s); storing token in %s", exc, self.fallback_file)
        self.fallback_file.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.fallback_file, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(raw)

    def clear(self) -> None:
        try:
            import keyring

            keyring.delete_password(self.service, self.account)
        except Exception:
            pass
        self._remove_file()

    def _remove_file(self) -> None:
        try:
            self.fallback_file.unlink()
        except FileNotFoundError:
            pass


# --------------------------------------------------------------------------- manager
class AuthManager:
    def __init__(
        self,
        config: UpdaterConfig,
        store: TokenStore | None = None,
        session: requests.Session | None = None,
    ):
        self.config = config
        self.store = store or TokenStore(
            config.keyring_service, config.gitlab_url, config.state_dir / "credentials.json"
        )
        self.session = session or requests.Session()
        self._lock = threading.RLock()
        self._cred: Credential | None = self.store.load()

    # -- queries ---------------------------------------------------------------
    @property
    def oauth_available(self) -> bool:
        return bool(self.config.oauth_client_id)

    def has_credentials(self) -> bool:
        return self._cred is not None

    @property
    def kind(self) -> str | None:
        return self._cred.kind if self._cred else None

    def access_token(self) -> str:
        """Valid token for an API call; refreshes OAuth tokens when needed."""
        with self._lock:
            if self._cred is None:
                raise UpdateError(ErrorKind.AUTH, "Not signed in to GitLab")
            if self._cred.kind == "oauth" and self._cred.expiring():
                self._refresh()
            return self._cred.access_token

    def handle_unauthorized(self) -> bool:
        """Called after a 401. Returns True if a retry with a new token makes sense."""
        with self._lock:
            if self._cred and self._cred.kind == "oauth" and self._cred.refresh_token:
                try:
                    self._refresh()
                    return True
                except UpdateError:
                    return False
            return False

    # -- personal access token ---------------------------------------------------
    def set_personal_token(self, token: str) -> Credential:
        """Store a pasted token. Validation against GitLab is done by the caller
        (``UpdateManager.set_personal_token``) so it can check project access."""
        token = token.strip()
        if not token:
            raise UpdateError(ErrorKind.AUTH, "Token is empty")
        cred = Credential(kind="pat", access_token=token)
        with self._lock:
            self._cred = cred
            self.store.save(cred)
        return cred

    def sign_out(self) -> None:
        with self._lock:
            self._cred = None
            self.store.clear()

    # -- OAuth (authorization code + PKCE, loopback redirect) --------------------
    @property
    def redirect_uri(self) -> str:
        return f"http://127.0.0.1:{self.config.oauth_redirect_port}/callback"

    def sign_in_with_browser(
        self,
        timeout_s: float = 300,
        cancel_event: threading.Event | None = None,
        open_browser: Callable[[str], object] = webbrowser.open,
    ) -> Credential:
        """Blocking: opens the browser and waits for GitLab to redirect back."""
        if not self.oauth_available:
            raise UpdateError(ErrorKind.AUTH, "Browser sign-in is not configured (oauth_client_id)")

        verifier = secrets.token_urlsafe(64)
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
        state = secrets.token_urlsafe(24)
        url = f"{self.config.gitlab_url}/oauth/authorize?" + urlencode(
            {
                "client_id": self.config.oauth_client_id,
                "redirect_uri": self.redirect_uri,
                "response_type": "code",
                "state": state,
                "scope": OAUTH_SCOPE,
                "code_challenge": challenge,
                "code_challenge_method": "S256",
            }
        )

        result: dict[str, str] = {}

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802 - stdlib naming
                parsed = urlparse(self.path)
                if parsed.path != "/callback":
                    self.send_response(404)
                    self.end_headers()
                    return
                params = {k: v[0] for k, v in parse_qs(parsed.query).items()}
                result.update(params)
                ok = "code" in params and params.get("state") == state
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.end_headers()
                msg = "Signed in. You can close this window." if ok else "Sign-in failed. You can close this window."
                self.wfile.write(f"<html><body><p>{msg}</p></body></html>".encode())

            def log_message(self, *args):  # keep stdout clean
                pass

        try:
            server = http.server.HTTPServer(("127.0.0.1", self.config.oauth_redirect_port), Handler)
        except OSError as exc:
            raise UpdateError(
                ErrorKind.AUTH, f"Cannot listen on port {self.config.oauth_redirect_port} for sign-in: {exc}"
            ) from None
        server.timeout = 0.5
        try:
            open_browser(url)
            deadline = time.monotonic() + timeout_s
            while not result:
                if cancel_event is not None and cancel_event.is_set():
                    raise UpdateError(ErrorKind.CANCELLED, "Sign-in cancelled")
                if time.monotonic() > deadline:
                    raise UpdateError(ErrorKind.AUTH, "Sign-in timed out")
                server.handle_request()
        finally:
            server.server_close()

        if result.get("state") != state:
            raise UpdateError(ErrorKind.AUTH, "Sign-in failed: state mismatch")
        if "code" not in result:
            raise UpdateError(ErrorKind.AUTH, f"Sign-in refused: {result.get('error_description') or result.get('error')}")

        data = self._token_request(
            {
                "client_id": self.config.oauth_client_id,
                "code": result["code"],
                "grant_type": "authorization_code",
                "redirect_uri": self.redirect_uri,
                "code_verifier": verifier,
            }
        )
        cred = self._cred_from_token_response(data, verifier)
        with self._lock:
            self._cred = cred
            self.store.save(cred)
        return cred

    def _refresh(self) -> None:
        cred = self._cred
        assert cred is not None
        if not cred.refresh_token:
            raise UpdateError(ErrorKind.AUTH, "GitLab session expired; sign in again")
        payload = {
            "client_id": self.config.oauth_client_id,
            "refresh_token": cred.refresh_token,
            "grant_type": "refresh_token",
            "redirect_uri": self.redirect_uri,
        }
        if cred.code_verifier:
            payload["code_verifier"] = cred.code_verifier
        try:
            data = self._token_request(payload)
        except UpdateError as exc:
            if exc.kind == ErrorKind.AUTH:
                self.sign_out()
            raise
        new = self._cred_from_token_response(data, cred.code_verifier)
        self._cred = new
        self.store.save(new)

    def _token_request(self, payload: dict) -> dict:
        try:
            resp = self.session.post(
                f"{self.config.gitlab_url}/oauth/token",
                data=payload,
                timeout=self.config.request_timeout,
                verify=self.config.verify_tls,
            )
        except (requests.ConnectionError, requests.Timeout) as exc:
            raise UpdateError(ErrorKind.OFFLINE, f"GitLab unreachable: {exc}", quiet=True) from None
        if resp.status_code in (400, 401):
            raise UpdateError(ErrorKind.AUTH, f"GitLab refused the token request: {resp.text[:200]}")
        if not resp.ok:
            raise UpdateError(ErrorKind.UNKNOWN, f"Token request failed: HTTP {resp.status_code}")
        return resp.json()

    @staticmethod
    def _cred_from_token_response(data: dict, verifier: str | None) -> Credential:
        expires_in = data.get("expires_in")
        return Credential(
            kind="oauth",
            access_token=data["access_token"],
            refresh_token=data.get("refresh_token"),
            expires_at=time.time() + float(expires_in) if expires_in else None,
            code_verifier=verifier,
        )
