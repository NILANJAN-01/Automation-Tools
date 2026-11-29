"""CI scripts produce what the client accepts, and the helper CLI really swaps."""

import json
import subprocess
import sys
import unittest

from um_testkit import ROOT, TempDirCase, make_install

from update_manager.manifest import parse_manifest
from update_manager.platform_utils import exe_filename
from update_manager.staging import read_staged, stage_update, staging_dir_for
from update_manager.swap import SwapPlan

EXE = exe_filename("MyApp")


def run(*args):
    return subprocess.run([sys.executable, *args], capture_output=True, text=True, cwd=ROOT)


class CiScriptTests(TempDirCase):
    def test_version_stamp(self):
        out = self.tmp / "_version.py"
        r = run("ci/scripts/version_stamp.py", "--tag", "v1.4.0", "--out", str(out))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn('__version__ = "1.4.0"', out.read_text())
        self.assertEqual(run("ci/scripts/version_stamp.py", "--tag", "release-7", "--out", str(out)).returncode, 1)
        run("ci/scripts/version_stamp.py", "--out", str(out))
        self.assertIn('"0.0.0.dev0"', out.read_text())

    def test_make_zip_publish_dry_run_and_stage_roundtrip(self):
        app = make_install(self.tmp / "dist" / "MyApp", "1.4.0")
        (app / "updater_helper").write_text("helper")
        dist = self.tmp / "release"
        z = dist / "MyApp-1.4.0-windows-x86_64.zip"
        self.assertEqual(run("ci/scripts/make_zip.py", str(app), str(z)).returncode, 0)

        r = run("ci/scripts/publish_release.py", "--dist", str(dist), "--version", "v1.4.0",
                "--package", "myapp", "--notes", "hello", "--min-version", "1.0.0", "--dry-run")
        self.assertEqual(r.returncode, 0, r.stderr)
        manifest = parse_manifest(json.loads((dist / "manifest.json").read_text()))
        self.assertEqual(manifest.version, "1.4.0")
        self.assertEqual(manifest.min_version, "1.0.0")
        asset = manifest.asset_for("windows-x86_64")
        self.assertEqual((asset.file, asset.size), (z.name, z.stat().st_size))

        install = make_install(self.tmp / "Programs" / "MyApp", "1.0.0")
        staged = stage_update(z, install, EXE, "1.4.0", asset.sha256)
        self.assertEqual((staged / EXE).read_text(), "exe 1.4.0")
        self.assertTrue((staged / "updater_helper").exists())


class HelperCliTests(TempDirCase):
    def test_helper_cli_swaps_folder(self):
        install = make_install(self.tmp / "Programs" / "MyApp", "1.0.0")
        make_install(staging_dir_for(install), "2.0.0")
        (staging_dir_for(install) / ".update_staged.json").write_text('{"version": "2.0.0"}')
        state = self.tmp / "state"
        plan = SwapPlan(
            install_dir=str(install), staged_dir=str(staging_dir_for(install)), exe_file=EXE,
            from_version="1.0.0", to_version="2.0.0",
            health_file=str(state / "health.json"), result_file=str(state / "last_update.json"),
            relaunch=False, stop_processes=True,
        )
        plan_path = state / "swap_plan.json"
        plan.save(plan_path)
        log = self.tmp / "h.log"
        r = run("-m", "update_manager.helper_main", "--plan", str(plan_path), "--log", str(log))
        self.assertEqual(r.returncode, 0, (r.stderr, log.read_text() if log.exists() else ""))
        self.assertEqual((install / EXE).read_text(), "exe 2.0.0")
        self.assertIsNone(read_staged(install))
        self.assertEqual(json.loads((state / "last_update.json").read_text())["status"], "success")
        self.assertFalse(plan_path.exists())


if __name__ == "__main__":
    unittest.main()
