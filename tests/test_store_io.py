import errno
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from khazlai_ctl import store_io


class RenameNoReplaceTests(unittest.TestCase):
    def test_missing_symbol_blocked(self):
        with mock.patch("ctypes.CDLL") as cdll:
            cdll.return_value = mock.Mock(spec=[])
            with self.assertRaises(store_io.StoreError):
                store_io.load_rename_noreplace()

    def test_real_rename_noreplace(self):
        rename = store_io.load_rename_noreplace()
        with tempfile.TemporaryDirectory() as tmp:
            root = os.open(tmp, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.mkdir("src", 0o700, dir_fd=root)
                (Path(tmp) / "src" / "f").write_text("x")
                rename(root, "src", root, "dst")
                self.assertTrue((Path(tmp) / "dst").is_dir())
                self.assertFalse((Path(tmp) / "src").exists())
                self.assertEqual((Path(tmp) / "dst" / "f").read_text(), "x")
            finally:
                os.close(root)

    def test_existing_empty_dir_preserved(self):
        rename = store_io.load_rename_noreplace()
        with tempfile.TemporaryDirectory() as tmp:
            root = os.open(tmp, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.mkdir("src", 0o700, dir_fd=root)
                os.mkdir("dst", 0o700, dir_fd=root)
                before = os.lstat(Path(tmp) / "dst").st_ino
                with self.assertRaises(OSError) as ctx:
                    rename(root, "src", root, "dst")
                self.assertEqual(ctx.exception.errno, errno.EEXIST)
                self.assertEqual(os.lstat(Path(tmp) / "dst").st_ino, before)
                self.assertTrue((Path(tmp) / "src").is_dir())
            finally:
                os.close(root)

    def test_existing_file_and_symlink_blocked(self):
        rename = store_io.load_rename_noreplace()
        with tempfile.TemporaryDirectory() as tmp:
            root = os.open(tmp, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.mkdir("src", 0o700, dir_fd=root)
                (Path(tmp) / "afile").write_text("x")
                os.symlink("afile", Path(tmp) / "alink")
                for dest in ("afile", "alink"):
                    with (
                        self.subTest(dest=dest),
                        self.assertRaises(OSError),
                    ):
                        rename(root, "src", root, dest)
                self.assertTrue((Path(tmp) / "src").is_dir())
                self.assertEqual((Path(tmp) / "afile").read_text(), "x")
            finally:
                os.close(root)


if __name__ == "__main__":
    unittest.main()
