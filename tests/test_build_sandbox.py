import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from khazlai_ctl import build_sandbox


class SandboxPrefixTests(unittest.TestCase):
    def test_prefix_core_flags_mounts_and_env(self):
        source = Path("/tmp/source dir")
        build = Path("/tmp/build dir")
        argv = build_sandbox.sandbox_prefix("/usr/bin/bwrap", source, build)
        self.assertEqual(argv[0], "/usr/bin/bwrap")
        for flag in (
            "--unshare-user",
            "--unshare-pid",
            "--unshare-net",
            "--unshare-ipc",
            "--unshare-uts",
            "--disable-userns",
            "--assert-userns-disabled",
            "--die-with-parent",
            "--new-session",
            "--clearenv",
        ):
            self.assertIn(flag, argv)
        self.assertIn("--cap-drop", argv)
        self.assertEqual(argv[argv.index("--cap-drop") + 1], "ALL")
        self.assertIn("--ro-bind", argv)
        self.assertIn("/usr", argv)
        self.assertNotIn("/home", argv)
        self.assertNotIn("/opt", argv)
        for forbidden in (
            "--dev-bind",
            "--share-net",
            "/dev/kfd",
            "/dev/dri",
            "try-unshare",
        ):
            self.assertNotIn(forbidden, argv)
        self.assertFalse(
            any(
                argv[index] == "--ro-bind" and argv[index + 1] == "/"
                for index in range(len(argv) - 2)
            )
        )
        self.assertEqual(argv[-1], "--")
        self.assertEqual(argv[argv.index("--chdir") + 1], "/source")
        source_bind = argv.index("/source")
        self.assertEqual(argv[source_bind - 2], "--ro-bind")
        self.assertEqual(argv[source_bind - 1], str(source))
        build_bind = argv.index("/build")
        self.assertEqual(argv[build_bind - 2], "--bind")
        self.assertEqual(argv[build_bind - 1], str(build))
        env = {}
        for index, value in enumerate(argv):
            if value == "--setenv":
                env[argv[index + 1]] = argv[index + 2]
        self.assertEqual(
            env,
            {
                "PATH": "/usr/bin:/bin",
                "HOME": "/tmp/home",
                "TMPDIR": "/tmp",
                "XDG_CACHE_HOME": "/tmp/cache",
                "LC_ALL": "C",
                "TZ": "UTC",
                "CCACHE_DISABLE": "1",
            },
        )
        for present in (
            "--proc",
            "--dev",
            "--tmpfs",
            "--dir",
            "/tmp",
            "/etc",
            "/tmp/home",
            "/tmp/cache",
        ):
            self.assertIn(present, argv)

    def test_usr_merge_symlink_and_directory_handling(self):
        def fake_readlink(path):
            return "usr/" + str(path).lstrip("/")

        with (
            mock.patch.object(
                Path,
                "is_symlink",
                lambda path: str(path) in {"/bin", "/lib"},
            ),
            mock.patch.object(
                Path,
                "is_dir",
                lambda path: str(path) in {"/usr", "/etc/alternatives"},
            ),
            mock.patch.object(build_sandbox.os, "readlink", fake_readlink),
        ):
            argv = build_sandbox.sandbox_prefix(
                "/usr/bin/bwrap", Path("/s"), Path("/b")
            )
        link_index = argv.index("/bin")
        self.assertEqual(argv[link_index - 2], "--symlink")
        self.assertEqual(argv[link_index - 1], "usr/bin")
        self.assertNotIn("/sbin", argv)
        with (
            mock.patch.object(Path, "is_symlink", lambda path: False),
            mock.patch.object(
                Path,
                "is_dir",
                lambda path: (
                    str(path) in {"/usr", "/bin", "/lib64", "/etc/alternatives"}
                ),
            ),
        ):
            argv = build_sandbox.sandbox_prefix(
                "/usr/bin/bwrap", Path("/s"), Path("/b")
            )
        self.assertNotIn("/sbin", argv)
        bind_index = max(index for index, value in enumerate(argv) if value == "/bin")
        self.assertEqual(argv[bind_index - 2], "--ro-bind")
        self.assertEqual(argv[bind_index - 1], "/bin")


def child_argv(code):
    return [sys.executable, "-I", "-c", code]


def tracked_popen(seen):
    real = subprocess.Popen

    def wrapper(argv, **kwargs):
        process = real(argv, **kwargs)
        seen.append((argv, kwargs, process))
        return process

    return wrapper


class RunCommandTests(unittest.TestCase):
    def test_success_and_interleaved_output(self):
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "x.log"
            rc = build_sandbox.run_command(
                child_argv(
                    "import sys;sys.stdout.write('OUT');sys.stderr.write('ERR')"
                ),
                log,
                10,
                4096,
            )
            self.assertEqual(rc, 0)
            self.assertEqual(sorted(log.read_bytes()), sorted(b"OUTERR"))

    def test_nonzero_returncode_returned(self):
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "x.log"
            rc = build_sandbox.run_command(
                child_argv("import sys;sys.exit(3)"), log, 10, 4096
            )
            self.assertEqual(rc, 3)

    def test_invocation_kwargs_and_env(self):
        seen = []
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "x.log"
            with mock.patch.object(
                build_sandbox.subprocess,
                "Popen",
                side_effect=tracked_popen(seen),
            ):
                rc = build_sandbox.run_command(child_argv("pass"), log, 10, 4096)
            self.assertEqual(rc, 0)
        _args, kwargs, _proc = seen[0]
        self.assertIs(kwargs["stdin"], subprocess.DEVNULL)
        self.assertIs(kwargs["stdout"], subprocess.PIPE)
        self.assertIs(kwargs["stderr"], subprocess.STDOUT)
        self.assertFalse(kwargs["shell"])
        self.assertTrue(kwargs["start_new_session"])
        self.assertTrue(kwargs["close_fds"])
        self.assertEqual(kwargs["cwd"], "/")
        self.assertEqual(kwargs["env"], {"PATH": "/usr/bin:/bin", "LC_ALL": "C"})

    def test_output_limit_exact_cap_accepted(self):
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "x.log"
            rc = build_sandbox.run_command(
                child_argv("import sys;sys.stdout.write('A' * 65536)"),
                log,
                10,
                65536,
            )
            self.assertEqual(rc, 0)
            self.assertEqual(log.stat().st_size, 65536)
            self.assertEqual(log.read_bytes(), b"A" * 65536)

    def test_output_limit_retains_prefix_and_kills_child(self):
        seen = []
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "x.log"
            with (
                mock.patch.object(
                    build_sandbox.subprocess,
                    "Popen",
                    side_effect=tracked_popen(seen),
                ),
                self.assertRaises(build_sandbox.OutputLimitError),
            ):
                build_sandbox.run_command(
                    child_argv("import sys;sys.stdout.write('A' * 8192)"),
                    log,
                    10,
                    1024,
                )
            self.assertLessEqual(log.stat().st_size, 1024)
            self.assertEqual(log.read_bytes(), b"A" * 1024)
        self.assertIsNotNone(seen[0][2].poll())

    def test_timeout_kills_only_own_child(self):
        seen = []
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "x.log"
            with (
                mock.patch.object(
                    build_sandbox.subprocess,
                    "Popen",
                    side_effect=tracked_popen(seen),
                ),
                self.assertRaises(subprocess.TimeoutExpired),
            ):
                build_sandbox.run_command(
                    child_argv("import time;time.sleep(60)"), log, 1, 4096
                )
        self.assertIsNotNone(seen[0][2].poll())

    def test_stdout_closed_early_still_times_out(self):
        seen = []
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "x.log"
            with (
                mock.patch.object(
                    build_sandbox.subprocess,
                    "Popen",
                    side_effect=tracked_popen(seen),
                ),
                self.assertRaises(subprocess.TimeoutExpired),
            ):
                build_sandbox.run_command(
                    child_argv("import os,time;os.close(1);os.close(2);time.sleep(60)"),
                    log,
                    1,
                    4096,
                )
        self.assertIsNotNone(seen[0][2].poll())

    def test_keyboardinterrupt_kills_and_reaps_child(self):
        class FakeSelector:
            def __init__(self, *args):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def register(self, *args):
                return None

            def select(self, timeout):
                raise KeyboardInterrupt

        seen = []
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "x.log"
            with (
                mock.patch.object(
                    build_sandbox.subprocess,
                    "Popen",
                    side_effect=tracked_popen(seen),
                ),
                mock.patch.object(
                    build_sandbox.selectors, "DefaultSelector", FakeSelector
                ),
                self.assertRaises(KeyboardInterrupt),
            ):
                build_sandbox.run_command(
                    child_argv("import time;time.sleep(60)"), log, 10, 4096
                )
        self.assertIsNotNone(seen[0][2].poll())

    def test_invalid_timeout_or_limit_rejected(self):
        log = Path("unopened.log")
        argv = child_argv("pass")
        for timeout, out_limit in ((0, 1024), (-1, 1024), (10, 0), (10, -1)):
            with (
                self.subTest(timeout=timeout, limit=out_limit),
                self.assertRaises(ValueError),
            ):
                build_sandbox.run_command(argv, log, timeout, out_limit)

    def test_build_wrapper_uses_fixed_sixteen_mib_limit(self):
        with mock.patch.object(build_sandbox, "run_command", return_value=0) as inner:
            rc = build_sandbox.run_build_command(child_argv("pass"), Path("x.log"), 10)
        self.assertEqual(rc, 0)
        self.assertEqual(inner.call_args[0][3], 16 * 1024 * 1024)
        self.assertEqual(inner.call_args[0][0][0], sys.executable)

    def test_kill_child_group_tolerates_gone_process(self):
        process = mock.Mock()
        process.pid = 4242
        with mock.patch.object(
            build_sandbox.os,
            "killpg",
            side_effect=ProcessLookupError,
        ):
            build_sandbox._kill_child_group(process)
        process.wait.assert_called_once_with()


if __name__ == "__main__":
    unittest.main()
