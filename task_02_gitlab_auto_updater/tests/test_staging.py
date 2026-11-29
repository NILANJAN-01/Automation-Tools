import os
import stat
import unittest
import zipfile

from um_testkit import TempDirCase, make_app_zip

from update_manager.errors import ErrorKind, UpdateError
from update_manager.platform_utils import IS_WINDOWS, exe_filename
from update_manager.staging import extract_zip, read_staged, stage_update, staging_dir_for

EXE = exe_filename("MyApp")


class StagingTests(TempDirCase):
    def test_stage_update_handles_both_zip_layouts(self):
        for top_folder in (True, False):
            with self.subTest(top_folder=top_folder):
                base = self.tmp / f"case-{top_folder}"
                base.mkdir()
                z = base / "u.zip"
                make_app_zip(z, "1.4.0", top_folder=top_folder)
                install = base / "Programs" / "MyApp"
                install.mkdir(parents=True)
                staged = stage_update(z, install, EXE, "1.4.0", "abc")
                self.assertEqual(staged, staging_dir_for(install))
                self.assertEqual((staged / EXE).read_text(), "exe 1.4.0")
                self.assertTrue((staged / "_internal" / "lib.dat").exists())
                self.assertEqual(read_staged(install)["version"], "1.4.0")
                self.assertFalse((install.parent / "MyApp.new.tmp").exists())

    def test_zip_without_exe_is_rejected(self):
        z = self.tmp / "u.zip"
        with zipfile.ZipFile(z, "w") as zf:
            zf.writestr("readme.txt", "hi")
        install = self.tmp / "MyApp"
        install.mkdir()
        with self.assertRaises(UpdateError):
            stage_update(z, install, EXE, "1.4.0", "abc")
        self.assertIsNone(read_staged(install))
        self.assertFalse(staging_dir_for(install).exists())

    def test_zip_slip_rejected(self):
        for evil in ("../evil.txt", "a/../../evil.txt"):
            with self.subTest(evil):
                z = self.tmp / "evil.zip"
                with zipfile.ZipFile(z, "w") as zf:
                    zf.writestr(evil, "x")
                with self.assertRaises(UpdateError) as e:
                    extract_zip(z, self.tmp / "out")
                self.assertEqual(e.exception.kind, ErrorKind.INVALID_MANIFEST)
                self.assertFalse((self.tmp / "evil.txt").exists())

    @unittest.skipIf(IS_WINDOWS, "Unix permissions and symlinks")
    def test_exec_bit_and_symlinks_preserved(self):
        z = self.tmp / "u.zip"
        with zipfile.ZipFile(z, "w") as zf:
            i = zipfile.ZipInfo("MyApp/MyApp")
            i.external_attr = 0o100755 << 16
            zf.writestr(i, "bin")
            link = zipfile.ZipInfo("MyApp/libfoo.so")
            link.create_system = 3
            link.external_attr = (stat.S_IFLNK | 0o777) << 16
            zf.writestr(link, "libfoo.so.1")
            zf.writestr("MyApp/libfoo.so.1", "lib")
        extract_zip(z, self.tmp / "out")
        self.assertTrue(os.stat(self.tmp / "out" / "MyApp" / "MyApp").st_mode & 0o111)
        self.assertEqual(os.readlink(self.tmp / "out" / "MyApp" / "libfoo.so"), "libfoo.so.1")


if __name__ == "__main__":
    unittest.main()
