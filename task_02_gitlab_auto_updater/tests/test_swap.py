"""The folder swap is the part that can brick an install, so test every branch."""

import json
import shutil
import time
import unittest
from unittest import mock

from um_testkit import TempDirCase, make_install

import update_manager.swap as swap_mod
from update_manager.platform_utils import exe_filename
from update_manager.staging import backup_dir_for, staging_dir_for
from update_manager.swap import SwapPlan, recover_interrupted, run_swap

EXE = exe_filename("MyApp")


class FakeProc:
    def __init__(self, code=None):
        self.code = code

    def poll(self):
        return self.code

    def terminate(self):
        self.code = -15


class FakeLauncher:
    """Pretends to start the exe. ``behaviour`` decides what the new version does:
    "healthy" reports healthy, "crash" exits 1, "hang" runs but never reports.
    Any relaunch after the first (the old version after a rollback) is healthy."""

    def __init__(self, health_file, behaviour="healthy"):
        self.health_file = health_file
        self.behaviour = behaviour
        self.launched = []  # version of each exe launched

    def __call__(self, exe, args, cwd):
        version = exe.read_text().split()[-1]
        self.launched.append(version)
        if self.behaviour == "healthy" or len(self.launched) > 1:
            self.health_file.write_text(json.dumps({"version": version, "time": time.time()}))
            return FakeProc()
        if self.behaviour == "crash":
            return FakeProc(code=1)
        return FakeProc()


class SwapTests(TempDirCase):
    def setUp(self):
        super().setUp()
        self.install = make_install(self.tmp / "Programs" / "MyApp", "1.0.0")
        self.staged = make_install(staging_dir_for(self.install), "2.0.0")
        self.state = self.tmp / "state"
        self.state.mkdir()
        self.health = self.state / "health.json"
        self.result_file = self.state / "last_update.json"
        self.plan = SwapPlan(
            install_dir=str(self.install),
            staged_dir=str(self.staged),
            exe_file=EXE,
            from_version="1.0.0",
            to_version="2.0.0",
            health_file=str(self.health),
            result_file=str(self.result_file),
            wait_pid=None,
            health_timeout_s=0.5,
        )
        self.stopped = []

    def run_swap(self, launcher, wait_exit=lambda pid, t: True):
        return run_swap(
            self.plan,
            launch=launcher,
            wait_exit=wait_exit,
            stop_procs=lambda folder: self.stopped.append(str(folder)),
            poll_interval_s=0.01,
            rename_attempts=2,
        )

    def installed_version(self):
        return (self.install / EXE).read_text()

    def test_success_replaces_folder_and_removes_backup(self):
        launcher = FakeLauncher(self.health, "healthy")
        self.assertEqual(self.run_swap(launcher)["status"], "success")
        self.assertEqual(self.installed_version(), "exe 2.0.0")
        self.assertFalse(self.staged.exists())
        self.assertFalse(backup_dir_for(self.install).exists())
        self.assertEqual(launcher.launched, ["2.0.0"])
        self.assertEqual(self.stopped, [str(self.install)])  # adb/scrcpy stopped before the swap
        self.assertEqual(json.loads(self.result_file.read_text())["status"], "success")

    def test_new_version_sees_success_result_at_startup(self):
        """The new version reads last_update.json while the helper is still waiting
        for its health report, so the result must already be there at launch."""
        seen = []
        inner = FakeLauncher(self.health, "healthy")

        def launcher(exe, args, cwd):
            seen.append(json.loads(self.result_file.read_text()) if self.result_file.exists() else None)
            self.result_file.unlink(missing_ok=True)  # the app consumes it
            return inner(exe, args, cwd)

        self.assertEqual(self.run_swap(launcher)["status"], "success")
        self.assertEqual(seen[0]["status"], "success")
        self.assertEqual(seen[0]["to_version"], "2.0.0")
        self.assertFalse(self.result_file.exists())  # not re-written after consumption

    def test_unhealthy_new_version_is_rolled_back(self):
        for behaviour in ("crash", "hang"):
            with self.subTest(behaviour):
                self.setUp()
                launcher = FakeLauncher(self.health, behaviour)
                self.assertEqual(self.run_swap(launcher)["status"], "rolled_back")
                self.assertEqual(self.installed_version(), "exe 1.0.0")
                self.assertFalse(backup_dir_for(self.install).exists())
                self.assertFalse((self.install.parent / "MyApp.failed").exists())
                self.assertEqual(launcher.launched, ["2.0.0", "1.0.0"])  # old version relaunched
                self.assertEqual(json.loads(self.result_file.read_text())["status"], "rolled_back")

    def test_stale_health_file_from_old_version_does_not_count(self):
        self.health.write_text(json.dumps({"version": "2.0.0", "time": time.time() - 3600}))
        self.assertEqual(self.run_swap(FakeLauncher(self.health, "hang"))["status"], "rolled_back")

    def test_app_not_exiting_postpones_without_touching_files(self):
        launcher = FakeLauncher(self.health)
        result = self.run_swap(launcher, wait_exit=lambda pid, t: False)
        self.assertEqual(result["status"], "failed")
        self.assertEqual(self.installed_version(), "exe 1.0.0")
        self.assertTrue(self.staged.exists())
        self.assertEqual(launcher.launched, [])

    def test_missing_staged_update_fails_safely(self):
        shutil.rmtree(self.staged)
        self.assertEqual(self.run_swap(FakeLauncher(self.health))["status"], "failed")
        self.assertEqual(self.installed_version(), "exe 1.0.0")

    def test_locked_install_folder_keeps_old_version(self):
        real_rename = swap_mod.os.rename
        install = str(self.install)

        def rename(src, dst):
            if str(src) == install:
                raise PermissionError("in use")
            return real_rename(src, dst)

        launcher = FakeLauncher(self.health)
        with mock.patch.object(swap_mod.os, "rename", rename):
            result = self.run_swap(launcher)
        self.assertEqual(result["status"], "failed")
        self.assertEqual(self.installed_version(), "exe 1.0.0")
        self.assertEqual(launcher.launched, ["1.0.0"])

    def test_recover_interrupted_swap(self):
        install = self.tmp / "Other" / "MyApp"
        make_install(backup_dir_for(install), "1.0.0")
        self.assertTrue(recover_interrupted(install))
        self.assertEqual((install / EXE).read_text(), "exe 1.0.0")

    def test_plan_roundtrip(self):
        self.plan.save(self.tmp / "p.json")
        self.assertEqual(SwapPlan.load(self.tmp / "p.json"), self.plan)


if __name__ == "__main__":
    unittest.main()
