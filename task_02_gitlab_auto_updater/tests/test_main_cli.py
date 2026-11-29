import contextlib
import io
import json
import os
import unittest
from unittest import mock

from um_testkit import PACKAGE, PROJECT, TOKEN, GitLabCase, TempDirCase, manifest_for

import main


def run_cli(*argv):
    out = io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
        code = main.main(list(argv))
    return code, out.getvalue()


class CheckCommandTests(GitLabCase):
    def test_check_reports_latest_release(self):
        self.publish("1.3.0", min_version="1.1.0")
        with mock.patch.dict(os.environ, {"GITLAB_TOKEN": TOKEN}):
            code, out = run_cli("check", "--gitlab-url", self.gitlab.url, "--project", PROJECT,
                                "--package", PACKAGE, "--current", "1.0.0")
        self.assertEqual(code, 0)
        self.assertIn("latest version : 1.3.0", out)
        self.assertIn("mandatory      : True", out)

    def test_check_with_bad_token_fails(self):
        with mock.patch.dict(os.environ, {"GITLAB_TOKEN": "nope"}):
            code, _ = run_cli("check", "--gitlab-url", self.gitlab.url, "--project", PROJECT, "--package", PACKAGE)
        self.assertEqual(code, 1)


class VerifyManifestTests(TempDirCase):
    def test_verify_manifest_and_zips(self):
        data = b"zip bytes"
        (self.tmp / "MyApp-1.0.0-windows-x86_64.zip").write_bytes(data)
        m = self.tmp / "manifest.json"
        m.write_text(json.dumps(manifest_for("1.0.0", {"MyApp-1.0.0-windows-x86_64.zip": data})))
        self.assertEqual(run_cli("verify-manifest", str(m), "--zips", str(self.tmp))[0], 0)

        (self.tmp / "MyApp-1.0.0-windows-x86_64.zip").write_bytes(b"tampered")
        code, out = run_cli("verify-manifest", str(m), "--zips", str(self.tmp))
        self.assertEqual(code, 1)
        self.assertIn("MISMATCH", out)

    def test_platform_command(self):
        code, out = run_cli("platform")
        self.assertEqual(code, 0)
        self.assertIn("platform key", out)


if __name__ == "__main__":
    unittest.main()
