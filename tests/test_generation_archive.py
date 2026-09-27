import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))


from khazlai_ctl import generation_archive as archive
from khazlai_ctl import generation_stage


class DescriptorWalkTests(unittest.TestCase):
    def test_symlink_ancestors_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            real = Path(tmp) / "real"
            real.mkdir()
            link = Path(tmp) / "link"
            link.symlink_to(real)
            with self.assertRaises(OSError):
                archive.open_dir(str(link))
            fd = archive.open_dir(str(real))
            os.close(fd)

    def test_symlink_leaf_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            parent = Path(tmp) / "parent"
            parent.mkdir()
            child = parent / "child"
            child.mkdir()
            link = parent / "stage"
            link.symlink_to(child)
            fd = archive.open_dir(str(parent))
            try:
                self.assertFalse(generation_stage._leaf_available(fd, "stage"))
            finally:
                os.close(fd)

    def test_leaf_checks_detect_all_types(self):
        with tempfile.TemporaryDirectory() as tmp:
            parent_fd = archive.open_dir(tmp)
            try:
                (Path(tmp) / "afile").write_text("x")
                (Path(tmp) / "adir").mkdir()
                os.symlink("adir", Path(tmp) / "alink")
                os.symlink("gone", Path(tmp) / "dangling")
                for leaf in ("afile", "adir", "alink", "dangling"):
                    self.assertFalse(
                        generation_stage._leaf_available(parent_fd, leaf),
                        leaf,
                    )
                self.assertTrue(generation_stage._leaf_available(parent_fd, "fresh"))
            finally:
                os.close(parent_fd)

    def test_check_names_and_modes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "root"
            root.mkdir(mode=0o700)
            fd = archive.open_dir(str(root))
            try:
                archive.check_names(fd, set(), "root")
                archive.check_dir(fd, "root")
                (root / "unexpected").write_text("x")
                with self.assertRaises(archive.ArchiveError):
                    archive.check_names(fd, set(), "root")
            finally:
                os.close(fd)
            os.chmod(root, 0o755)
            fd = archive.open_dir(str(root))
            try:
                with self.assertRaises(archive.ArchiveError):
                    archive.check_dir(fd, "root")
            finally:
                os.close(fd)

    def test_read_blob_rejects_wrong_state(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "root"
            root.mkdir()
            victim = root / "blob"
            victim.write_bytes(b"abc")
            fd = archive.open_dir(str(root))
            try:
                with self.assertRaises(archive.ArchiveError):
                    archive.read_blob(fd, "blob", 4)
                with self.assertRaises(archive.ArchiveError):
                    archive.read_blob(fd, "blob", 3)
                victim.chmod(0o600)
                data, fp = archive.read_blob(fd, "blob", 3)
                self.assertEqual(data, b"abc")
                victim.write_bytes(b"abc!")
                with self.assertRaises(archive.ArchiveError):
                    archive.restat(fd, "blob", fp)
                os.mkfifo(root / "fifo")
                with self.assertRaises(archive.ArchiveError):
                    archive.read_blob(fd, "fifo", 0)
                os.link(victim, root / "hardlink")
                hard = os.stat("hardlink", dir_fd=fd, follow_symlinks=False)
                self.assertGreater(hard.st_nlink, 1)
            finally:
                os.close(fd)

    def test_write_blob_exclusive(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "root"
            root.mkdir()
            fd = archive.open_dir(str(root))
            try:
                archive.write_blob(fd, "one", b"first")
                with self.assertRaises(FileExistsError):
                    archive.write_blob(fd, "one", b"second")
                self.assertEqual((root / "one").read_bytes(), b"first")
                self.assertEqual(
                    oct((root / "one").stat().st_mode & 0o777),
                    "0o600",
                )
            finally:
                os.close(fd)


class ReadRegularTests(unittest.TestCase):
    def test_bounded_fds_during_walk(self):
        with tempfile.TemporaryDirectory() as tmp:
            deep = Path(tmp)
            for index in range(30):
                deep = deep / f"d{index}"
                deep.mkdir()
            peak = 0
            live = set()
            real_open = os.open
            real_close = os.close

            def counted(path, flags, mode=0o777, *, dir_fd=None):
                nonlocal peak
                fd = real_open(path, flags, mode, dir_fd=dir_fd)
                live.add(fd)
                peak = max(peak, len(live))
                return fd

            def closed(fd):
                real_close(fd)
                live.remove(fd)

            with mock.patch("os.open", counted), mock.patch("os.close", closed):
                fd = archive.open_dir(str(deep))
                os.close(fd)
                with self.assertRaises(FileNotFoundError):
                    archive.open_dir(str(deep / "missing"))
            self.assertLessEqual(peak, 2)
            self.assertFalse(live)

    def test_read_regular_guards(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "root"
            root.mkdir()
            victim = root / "victim"
            victim.write_bytes(b"abc")
            victim.chmod(0o600)
            fd = archive.open_dir(str(root))
            try:
                os.link(victim, root / "second")
                with self.assertRaises(archive.ArchiveError):
                    archive.read_regular(fd, "victim")
                (root / "second").unlink()
                victim.chmod(0o4600)
                with self.assertRaises(archive.ArchiveError):
                    archive.read_regular(fd, "victim")
                victim.chmod(0o600)
                data, _fp = archive.read_regular(fd, "victim", max_size=10)
                self.assertEqual(data, b"abc")
                with self.assertRaises(archive.ArchiveError):
                    archive.read_regular(fd, "victim", max_size=2)
                with self.assertRaises(archive.ArchiveError):
                    archive.read_regular(fd, "victim", expected_size=4)
                os.mkfifo(root / "fifo")
                with self.assertRaises(archive.ArchiveError):
                    archive.read_regular(fd, "fifo", max_size=10)
                os.symlink("victim", root / "link")
                with self.assertRaises(archive.ArchiveError):
                    archive.read_regular(fd, "link", max_size=10)
            finally:
                os.close(fd)

    def test_read_regular_detects_growth_and_shrink(self):
        for replacement in (b"ab", b"abcdef", b"wxyz"):
            with (
                self.subTest(replacement=replacement),
                tempfile.TemporaryDirectory() as tmp,
            ):
                victim = Path(tmp) / "victim"
                victim.write_bytes(b"abcd")
                real_read = os.read
                changed = False

                def mutate(
                    fd, size, _real=real_read, _victim=victim, _replacement=replacement
                ):
                    nonlocal changed
                    data = _real(fd, size)
                    if not changed:
                        changed = True
                        _victim.write_bytes(_replacement)
                    return data

                with (
                    archive.managed_dir(tmp) as directory,
                    mock.patch("os.read", mutate),
                    self.assertRaises(archive.ArchiveError),
                ):
                    archive.read_regular(directory, "victim", expected_size=4)


if __name__ == "__main__":
    unittest.main()
