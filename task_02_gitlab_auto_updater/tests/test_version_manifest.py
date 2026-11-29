import copy
import unittest

from um_testkit import PLATFORM, manifest_for

from update_manager.errors import ErrorKind, UpdateError
from update_manager.manifest import parse_manifest
from update_manager.version import is_newer, normalize_version, parse_version


class VersionTests(unittest.TestCase):
    def test_is_newer(self):
        cases = [("v1.2.4", "1.2.3", True), ("1.10.0", "1.9.9", True), ("v1.2.3", "v1.2.3", False),
                 ("1.2.3", "0.0.0.dev0", True), ("1.0.0", "1.0.0rc1", True), ("1.2.0", "1.10.0", False)]
        for a, b, newer in cases:
            with self.subTest(a=a, b=b):
                self.assertIs(is_newer(a, b), newer)

    def test_normalize_and_invalid(self):
        self.assertEqual(normalize_version("v2.0.1"), "2.0.1")
        with self.assertRaises(ValueError):
            parse_version("latest")


GOOD = manifest_for("1.4.0", {"MyApp-1.4.0-windows-x86_64.zip": b"zipdata"}, min_version="1.2.0")


class ManifestTests(unittest.TestCase):
    def test_parse_good_manifest(self):
        m = parse_manifest(GOOD)
        self.assertEqual(m.version, "1.4.0")
        self.assertEqual(m.asset_for(PLATFORM).size, len(b"zipdata"))
        self.assertTrue(m.is_mandatory_for("1.1.9"))
        self.assertFalse(m.is_mandatory_for("1.2.0"))

    def test_unsupported_platform(self):
        with self.assertRaises(UpdateError) as e:
            parse_manifest(GOOD).asset_for("linux-riscv64")
        self.assertEqual(e.exception.kind, ErrorKind.UNSUPPORTED_PLATFORM)

    def test_bad_manifests_rejected(self):
        mutations = {
            "schema": lambda d: d.update(schema=2),
            "version": lambda d: d.update(version="banana"),
            "no platforms": lambda d: d.update(platforms={}),
            "sha256": lambda d: d["platforms"][PLATFORM].update(sha256="xyz"),
            "path in file": lambda d: d["platforms"][PLATFORM].update(file="../../evil.zip"),
            "size": lambda d: d["platforms"][PLATFORM].update(size=0),
        }
        for name, mutate in mutations.items():
            with self.subTest(name):
                data = copy.deepcopy(GOOD)
                mutate(data)
                with self.assertRaises(UpdateError) as e:
                    parse_manifest(data)
                self.assertEqual(e.exception.kind, ErrorKind.INVALID_MANIFEST)


if __name__ == "__main__":
    unittest.main()
