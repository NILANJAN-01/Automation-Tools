import hashlib
import json
import threading
import unittest

from um_testkit import GitLabCase

from update_manager.downloader import download_asset
from update_manager.errors import ErrorKind, UpdateError
from update_manager.gitlab_client import GitLabClient
from update_manager.manifest import PlatformAsset

FILE = "MyApp-1.4.0-windows-x86_64.zip"
DATA = bytes(range(256)) * 4096  # 1 MiB


class DownloadTests(GitLabCase):
    def setUp(self):
        super().setUp()
        self.gitlab.add_release("1.4.0", {FILE: DATA})
        cfg = self.make_config()
        self.client = GitLabClient(cfg, self.signed_in_auth(cfg))
        self.asset = PlatformAsset(FILE, len(DATA), hashlib.sha256(DATA).hexdigest())
        self.url = self.client.package_file_url("1.4.0", FILE)
        self.dest = self.tmp / "dl"

    def download(self, asset=None, **kw):
        return download_asset(self.client, self.url, asset or self.asset, self.dest, **kw)

    def test_full_download(self):
        seen = []
        path = self.download(progress=lambda d, t: seen.append(d))
        self.assertEqual(path.read_bytes(), DATA)
        self.assertEqual(seen[-1], len(DATA))
        self.assertFalse((self.dest / (FILE + ".part")).exists())

    def test_resume_after_connection_drop(self):
        self.gitlab.drop_after_bytes = 300_000
        with self.assertRaises(UpdateError) as e:
            self.download()
        self.assertEqual(e.exception.kind, ErrorKind.OFFLINE)
        partial = (self.dest / (FILE + ".part")).stat().st_size
        self.assertTrue(0 < partial < len(DATA))

        self.assertEqual(self.download().read_bytes(), DATA)
        self.assertEqual(self.gitlab.requests[-1][1].get("Range"), f"bytes={partial}-")

    def test_server_ignoring_range_restarts_cleanly(self):
        self.dest.mkdir(parents=True)
        (self.dest / (FILE + ".part")).write_bytes(DATA[:1000])
        (self.dest / (FILE + ".part.json")).write_text(json.dumps({"sha256": self.asset.sha256}))
        self.gitlab.ignore_range = True
        self.assertEqual(self.download().read_bytes(), DATA)

    def test_checksum_mismatch_deletes_file(self):
        with self.assertRaises(UpdateError) as e:
            self.download(PlatformAsset(FILE, len(DATA), "0" * 64))
        self.assertEqual(e.exception.kind, ErrorKind.CHECKSUM)
        self.assertFalse((self.dest / FILE).exists())
        self.assertFalse((self.dest / (FILE + ".part")).exists())

    def test_cancel_keeps_partial_for_resume(self):
        cancel = threading.Event()

        def progress(done, total):
            if done > 100_000:
                cancel.set()

        with self.assertRaises(UpdateError) as e:
            self.download(progress=progress, cancel_event=cancel)
        self.assertEqual(e.exception.kind, ErrorKind.CANCELLED)
        self.assertTrue((self.dest / (FILE + ".part")).exists())

    def test_already_downloaded_is_not_fetched_again(self):
        self.download()
        n = len(self.gitlab.requests)
        self.download()
        self.assertEqual(len(self.gitlab.requests), n)


if __name__ == "__main__":
    unittest.main()
