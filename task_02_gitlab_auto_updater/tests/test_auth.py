import base64
import hashlib
import socket
import threading
import time
import unittest
from unittest import mock
from urllib.parse import parse_qs, urlparse

import requests
from um_testkit import TOKEN, GitLabCase, MemoryStore, TempDirCase

from update_manager.auth import AuthManager, Credential, TokenStore
from update_manager.errors import ErrorKind, UpdateError


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def browser_redirecting(state_override=None):
    """Fake browser: the user "logs in" and GitLab redirects back to the loopback server."""
    seen = {}

    def open_browser(url):
        q = {k: v[0] for k, v in parse_qs(urlparse(url).query).items()}
        seen.update(q)
        state = state_override or q["state"]
        threading.Thread(
            target=lambda: requests.get(f"{q['redirect_uri']}?code=the-code&state={state}", timeout=5),
            daemon=True,
        ).start()

    return open_browser, seen


class OAuthTests(GitLabCase):
    def test_browser_sign_in_pkce_flow(self):
        auth = AuthManager(self.make_config(oauth_client_id="cid", oauth_redirect_port=free_port()),
                           store=MemoryStore())
        open_browser, seen = browser_redirecting()
        cred = auth.sign_in_with_browser(timeout_s=10, open_browser=open_browser)
        self.assertEqual((cred.kind, cred.access_token, cred.refresh_token), ("oauth", TOKEN, "r1"))
        self.assertEqual(seen["scope"], "read_api")
        self.assertEqual(seen["code_challenge_method"], "S256")

        sent = self.gitlab.token_posts[-1]
        digest = hashlib.sha256(sent["code_verifier"].encode()).digest()
        self.assertEqual(seen["code_challenge"], base64.urlsafe_b64encode(digest).rstrip(b"=").decode())
        self.assertEqual(sent["redirect_uri"], seen["redirect_uri"])
        self.assertEqual(auth.store.cred, cred)  # persisted

    def test_state_mismatch_rejected(self):
        auth = AuthManager(self.make_config(oauth_client_id="cid", oauth_redirect_port=free_port()),
                           store=MemoryStore())
        open_browser, _ = browser_redirecting(state_override="forged")
        with self.assertRaises(UpdateError) as e:
            auth.sign_in_with_browser(timeout_s=10, open_browser=open_browser)
        self.assertEqual(e.exception.kind, ErrorKind.AUTH)
        self.assertFalse(auth.has_credentials())

    def test_browser_sign_in_disabled_without_client_id(self):
        auth = AuthManager(self.make_config(), store=MemoryStore())
        self.assertFalse(auth.oauth_available)
        with self.assertRaises(UpdateError):
            auth.sign_in_with_browser(open_browser=lambda u: None)

    def test_expiring_oauth_token_is_refreshed(self):
        old = Credential(kind="oauth", access_token="old", refresh_token="r1", expires_at=time.time() + 5,
                         code_verifier="v")
        auth = AuthManager(self.make_config(oauth_client_id="cid"), store=MemoryStore(old))
        self.assertEqual(auth.access_token(), TOKEN)
        self.assertEqual(self.gitlab.token_posts[-1]["grant_type"], "refresh_token")
        self.assertEqual(self.gitlab.token_posts[-1]["code_verifier"], "v")

    def test_failed_refresh_signs_out(self):
        old = Credential(kind="oauth", access_token="old", refresh_token="bad", expires_at=time.time() - 1)
        auth = AuthManager(self.make_config(oauth_client_id="cid"), store=MemoryStore(old))
        with self.assertRaises(UpdateError) as e:
            auth.access_token()
        self.assertEqual(e.exception.kind, ErrorKind.AUTH)
        self.assertFalse(auth.has_credentials())


class TokenStoreTests(TempDirCase):
    def test_falls_back_to_file_without_keyring(self):
        import keyring

        broken = mock.Mock(side_effect=RuntimeError("no keyring backend"))
        with mock.patch.object(keyring, "get_password", broken), \
                mock.patch.object(keyring, "set_password", broken), \
                mock.patch.object(keyring, "delete_password", broken):
            store = TokenStore("svc", "acct", self.tmp / "credentials.json")
            store.save(Credential(kind="pat", access_token="glpat-x"))
            self.assertTrue((self.tmp / "credentials.json").exists())
            self.assertEqual(store.load().access_token, "glpat-x")
            store.clear()
            self.assertIsNone(store.load())


if __name__ == "__main__":
    unittest.main()
