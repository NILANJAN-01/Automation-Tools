"""UpdateManager end to end against the fake GitLab server."""

import json
import unittest

from um_testkit import PLATFORM, TOKEN, GitLabCase, MemoryStore, make_install

from update_manager.auth import AuthManager
from update_manager.errors import ErrorKind
from update_manager.service import UpdateCallbacks, UpdateManager, UpdateState
from update_manager.staging import read_staged

WAIT = 15  # seconds; futures normally finish in milliseconds


class Recorder:
    def __init__(self):
        self.events = []

    def callbacks(self):
        def rec(name):
            return lambda *a: self.events.append((name, *a))

        return UpdateCallbacks(**{n: rec(n) for n in UpdateCallbacks.__dataclass_fields__})

    def names(self):
        return [e[0] for e in self.events]

    def last(self, name):
        return [e for e in self.events if e[0] == name][-1]


class ServiceTests(GitLabCase):
    def manager(self, current="1.0.0", auth=None, install=True, **cfg_kw):
        cfg = self.make_config(current, **cfg_kw)
        if install and cfg.install_dir is not None:
            make_install(cfg.install_dir, current)
        rec = Recorder()
        mgr = UpdateManager(cfg, rec.callbacks(), auth=auth or self.signed_in_auth(cfg), platform_key=PLATFORM)
        self.addCleanup(mgr.stop)
        return mgr, rec

    def test_update_available_then_download_and_stage(self):
        self.publish("1.1.0")
        self.publish("1.2.0")
        mgr, rec = self.manager("1.0.0")
        info = mgr.check_now().result(WAIT)
        self.assertEqual(info.version, "1.2.0")
        self.assertFalse(info.mandatory)
        self.assertEqual(info.notes, "notes for 1.2.0")
        self.assertEqual(mgr.state, UpdateState.UPDATE_AVAILABLE)
        self.assertIn("on_update_available", rec.names())

        mgr.download().result(WAIT)
        self.assertEqual(mgr.state, UpdateState.READY_TO_INSTALL)
        done, total = rec.last("on_progress")[1:]
        self.assertEqual(done, total)
        self.assertEqual(read_staged(mgr.install_dir)["version"], "1.2.0")
        self.assertEqual(list(mgr.config.downloads_dir.iterdir()), [])  # zip removed after unpack

        # a later check sees the staged update and skips the download
        rec.events.clear()
        mgr.check_now().result(WAIT)
        self.assertIn("on_ready_to_install", rec.names())
        self.assertNotIn("on_update_available", rec.names())

    def test_up_to_date(self):
        self.publish("1.0.0")
        mgr, rec = self.manager("1.0.0")
        self.assertIsNone(mgr.check_now().result(WAIT))
        self.assertEqual(mgr.state, UpdateState.UP_TO_DATE)
        self.assertIn("on_no_update", rec.names())

    def test_mandatory_update(self):
        self.publish("2.0.0", min_version="1.5.0")
        mgr, _ = self.manager("1.0.0")
        self.assertTrue(mgr.check_now().result(WAIT).mandatory)

    def test_skipped_version_hidden_from_background_checks_only(self):
        self.publish("1.3.0")
        mgr, _ = self.manager("1.0.0")
        mgr.skip_version("v1.3.0")
        self.assertIsNone(mgr.check_now(user_initiated=False).result(WAIT))
        self.assertEqual(mgr.check_now(user_initiated=True).result(WAIT).version, "1.3.0")

    def test_rolled_back_version_not_offered_again_in_background(self):
        self.publish("2.0.0")
        cfg = self.make_config("1.0.0")
        cfg.state_dir.mkdir(parents=True, exist_ok=True)
        cfg.result_file.write_text('{"status": "rolled_back", "from_version": "1.0.0", "to_version": "2.0.0"}')
        mgr, _ = self.manager("1.0.0")
        self.assertIsNone(mgr.check_now(user_initiated=False).result(WAIT))
        self.assertEqual(mgr.check_now(user_initiated=True).result(WAIT).version, "2.0.0")

    def test_no_credentials_asks_for_sign_in(self):
        cfg = self.make_config()
        mgr, rec = self.manager(auth=AuthManager(cfg, store=MemoryStore()))
        self.assertIsNone(mgr.check_now().result(WAIT))
        self.assertEqual(mgr.state, UpdateState.AUTH_REQUIRED)
        self.assertIn("on_auth_required", rec.names())

    def test_revoked_token_asks_for_sign_in(self):
        self.publish("1.1.0")
        cfg = self.make_config()
        mgr, rec = self.manager(auth=self.signed_in_auth(cfg, token="revoked"))
        mgr.check_now().result(WAIT)
        self.assertEqual(mgr.state, UpdateState.AUTH_REQUIRED)
        self.assertEqual(rec.last("on_error")[1].kind, ErrorKind.AUTH)

    def test_set_personal_token_validates_against_gitlab(self):
        self.publish("1.1.0")
        auth = AuthManager(self.make_config(), store=MemoryStore())
        mgr, rec = self.manager(auth=auth)

        mgr.set_personal_token("wrong").result(WAIT)
        self.assertFalse(auth.has_credentials())  # bad token not kept
        self.assertEqual(rec.last("on_error")[1].kind, ErrorKind.AUTH)

        mgr.set_personal_token(TOKEN).result(WAIT)
        self.assertTrue(auth.has_credentials())
        self.assertIn("on_signed_in", rec.names())
        self.assertEqual(mgr.state, UpdateState.UPDATE_AVAILABLE)  # checked right after sign-in

    def test_offline_background_check_is_quiet(self):
        # nothing listens on port 9 (discard)
        mgr, rec = self.manager(gitlab_url="http://127.0.0.1:9", request_timeout=2)
        mgr.check_now(user_initiated=False).result(WAIT)
        self.assertEqual(mgr.state, UpdateState.OFFLINE)
        err = rec.last("on_error")[1]
        self.assertEqual(err.kind, ErrorKind.OFFLINE)
        self.assertTrue(err.quiet)

    def test_running_from_source_refuses_to_install(self):
        self.publish("1.1.0")
        mgr, rec = self.manager(install_dir=None, install=False)
        mgr.check_now().result(WAIT)
        mgr.download().result(WAIT)
        self.assertEqual(rec.last("on_error")[1].kind, ErrorKind.NOT_PACKAGED)

    def test_health_and_result_files(self):
        mgr, _ = self.manager("1.4.0")
        mgr.report_healthy()
        self.assertEqual(json.loads(mgr.config.health_file.read_text())["version"], "1.4.0")
        mgr.config.result_file.write_text('{"status": "success", "to_version": "1.4.0"}')
        self.assertEqual(mgr.consume_last_update_result()["status"], "success")
        self.assertIsNone(mgr.consume_last_update_result())


if __name__ == "__main__":
    unittest.main()
