import copy
import hashlib
import json
import os
import platform
import struct
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from test_elf_reader import build_elf
from test_stage import _require_sandbox

from khazlai_ctl import build_sandbox, startup

STARTUP_LIMIT = 64 * 1024


def stage_fixture(tmp, data=None, name="stage slot"):
    stage_dir = Path(tmp) / name
    build = stage_dir / "build"
    (build / "bin").mkdir(parents=True)
    records = []
    for entry in ("llama-server", "llama-bench"):
        blob = data if data is not None else build_elf()
        target = build / "bin" / entry
        target.write_bytes(blob)
        target.chmod(0o755)
        records.append(
            {"path": str(target), "sha256": hashlib.sha256(blob).hexdigest()}
        )
    manifest = {
        "schema_version": 1,
        "kind": "elf_artifact_set",
        "entrypoints": [record["path"] for record in records],
        "library_path": [],
        "files": records,
    }
    return manifest, stage_dir


def fingerprint(root):
    result = []
    for path in sorted(Path(root).rglob("*")):
        mode = path.lstat().st_mode
        content = path.read_bytes() if path.is_file() and not path.is_symlink() else b""
        result.append((str(path.relative_to(root)), mode, content))
    return result


def fake_run(log_text="fixture version 1.0\n", rc=0):
    def run(argv, log_path, timeout, limit):
        Path(log_path).write_text(log_text)
        return rc

    return run


def startup_elf(message=b"fixture startup\n", exit_code=0):
    base = 0x400000
    code = (
        b"\xb8\x01\x00\x00\x00"
        b"\xbf\x01\x00\x00\x00"
        b"\x48\x8d\x35"
        + struct.pack("<i", 19)
        + b"\xba"
        + struct.pack("<I", len(message))
        + b"\x0f\x05\xb8\x3c\x00\x00\x00\xbf"
        + struct.pack("<I", exit_code)
        + b"\x0f\x05"
    )
    ident = b"\x7fELF" + bytes([2, 1, 1, 0, 0]) + b"\0" * 7
    total = 64 + 56 + len(code) + len(message)
    header = struct.pack(
        "<16sHHIQQQIHHHHHH",
        ident,
        2,
        62,
        1,
        base + 120,
        64,
        0,
        0,
        64,
        56,
        1,
        0,
        0,
        0,
    )
    program = struct.pack("<IIQQQQQQ", 1, 5, 0, base, base, total, total, 0x1000)
    return header + program + code + message


class StartupValidationTests(unittest.TestCase):
    def test_preview_plans_without_execution(self):
        with tempfile.TemporaryDirectory() as tmp:
            manifest, stage_dir = stage_fixture(tmp)
            (stage_dir / "report.json").write_text('{"sentinel": true}')
            manifest_copy = copy.deepcopy(manifest)
            before = fingerprint(stage_dir)
            with (
                mock.patch.object(startup, "run_command") as run,
                mock.patch.object(startup.tempfile, "TemporaryDirectory") as tempdir,
            ):
                report = startup.check_startup(manifest, str(stage_dir))
            self.assertEqual(report["status"], "planned")
            self.assertFalse(report["startup_verified"])
            self.assertFalse(report["runtime_verified"])
            self.assertFalse(report["promotes"])
            self.assertEqual(report["artifact_verification"]["status"], "verified")
            self.assertEqual(report["errors"], [])
            self.assertEqual(
                [c["name"] for c in report["commands"]],
                ["llama-server", "llama-bench"],
            )
            build = str(stage_dir / "build")
            for index, command in enumerate(report["commands"]):
                argv = command["argv"]
                self.assertIsNone(command["returncode"])
                self.assertEqual(command["output"], "")
                self.assertEqual(command["output_limit_bytes"], STARTUP_LIMIT)
                self.assertEqual(argv[-1], "--version")
                self.assertEqual(
                    argv[-2],
                    str(stage_dir / "build" / "bin" / command["name"]),
                )
                self.assertEqual(argv[argv.index("--") + 1], argv[-2])
                self.assertNotIn("--bind", argv)
                self.assertNotIn("/source", argv)
                bind_at = [
                    i
                    for i in range(len(argv) - 2)
                    if argv[i] == "--ro-bind"
                    and argv[i + 1] == build
                    and argv[i + 2] == build
                ]
                self.assertTrue(bind_at)
                self.assertNotIn("LD_LIBRARY_PATH", argv)
                self.assertNotIn("LD_PRELOAD", argv)
            run.assert_not_called()
            tempdir.assert_not_called()
            self.assertEqual(manifest, manifest_copy)
            self.assertEqual(fingerprint(stage_dir), before)

    def test_invalid_inputs_rejected_before_io(self):
        with tempfile.TemporaryDirectory() as tmp:
            manifest, stage_dir = stage_fixture(tmp)
            missing = Path(tmp) / "absent"
            not_dir = Path(tmp) / "file"
            not_dir.write_text("x")
            no_build = Path(tmp) / "nobuild"
            no_build.mkdir()
            link_build = Path(tmp) / "linkstage"
            link_build.mkdir()
            real_build = Path(tmp) / "realbuild"
            real_build.mkdir()
            os.symlink(real_build, link_build / "build")
            cases: list = [
                ({"kind": "nope"}, str(stage_dir), {}),
                (manifest, str(missing), {}),
                (manifest, str(not_dir), {}),
                (manifest, str(no_build), {}),
                (manifest, str(link_build), {}),
                (manifest, "relative", {}),
                (manifest, str(stage_dir), {"execute": 1}),
                (manifest, str(stage_dir), {"execute": "yes"}),
                (manifest, str(stage_dir), {"timeout": 0}),
                (manifest, str(stage_dir), {"timeout": -2}),
                (manifest, str(stage_dir), {"timeout": True}),
                (manifest, str(stage_dir), {"timeout": "30"}),
            ]
            wrong_entry = copy.deepcopy(manifest)
            wrong_entry["entrypoints"] = ["/other/llama-server"]
            cases.append((wrong_entry, str(stage_dir), {}))
            with mock.patch.object(startup, "run_command") as run:
                for doc, directory, kwargs in cases:
                    with (
                        self.subTest(directory=directory, kwargs=kwargs),
                        mock.patch.object(
                            startup.tempfile, "TemporaryDirectory"
                        ) as tempdir,
                        self.assertRaises((ValueError, TypeError)),
                    ):
                        startup.check_startup(doc, directory, **kwargs)
                    tempdir.assert_not_called()
                run.assert_not_called()
            self.assertFalse((no_build / "report.json").exists())

    def test_blocked_when_static_gate_or_outputs_fail(self):
        with tempfile.TemporaryDirectory() as tmp:
            manifest, stage_dir = stage_fixture(tmp)
            bad_pin = copy.deepcopy(manifest)
            bad_pin["files"][0]["sha256"] = "0" * 64
            for case, label in ((bad_pin, "pin"),):
                with (
                    self.subTest(case=label),
                    mock.patch.object(startup, "run_command") as run,
                ):
                    report = startup.check_startup(case, str(stage_dir))
                self.assertEqual(report["status"], "blocked")
                self.assertEqual(report["artifact_verification"]["status"], "failed")
                self.assertIn("artifact verification failed", str(report["errors"]))
                self.assertEqual(report["commands"], [])
                run.assert_not_called()
            for label in ("missing", "nonexec", "symlink"):
                target = stage_dir / "build" / "bin" / "llama-bench"
                original = target.read_bytes()
                with (
                    self.subTest(case=label),
                    mock.patch.object(startup, "run_command") as run,
                ):
                    if label == "missing":
                        target.unlink()
                    elif label == "nonexec":
                        target.chmod(0o644)
                    else:
                        target.unlink()
                        os.symlink(stage_dir / "elsewhere", target)
                    report = startup.check_startup(manifest, str(stage_dir))
                    self.assertEqual(report["status"], "blocked")
                    self.assertEqual(report["commands"], [])
                    run.assert_not_called()
                target.unlink(missing_ok=True)
                target.write_bytes(original)
                target.chmod(0o755)

    def test_output_inspection_os_errors_blocked(self):
        with tempfile.TemporaryDirectory() as tmp:
            manifest, stage_dir = stage_fixture(tmp)
            for raised in (FileNotFoundError("gone"), RuntimeError("loop")):
                with (
                    self.subTest(error=type(raised).__name__),
                    mock.patch.object(startup, "_check_outputs", side_effect=raised),
                    mock.patch.object(startup, "run_command") as run,
                    mock.patch.object(
                        startup.tempfile, "TemporaryDirectory"
                    ) as tempdir,
                ):
                    report = startup.check_startup(manifest, str(stage_dir))
                self.assertEqual(report["status"], "blocked")
                self.assertIn(
                    "startup output inspection failed",
                    str(report["errors"]),
                )
                run.assert_not_called()
                tempdir.assert_not_called()

    def test_visibility_rules_fail_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            manifest, stage_dir = stage_fixture(tmp)
            outside = stage_dir / "other"
            outside.mkdir()
            (outside / "libx.so").write_bytes(build_elf())
            stray = copy.deepcopy(manifest)
            stray["files"].append(
                {
                    "path": str(outside / "libx.so"),
                    "sha256": hashlib.sha256(build_elf()).hexdigest(),
                }
            )
            libdir = stage_dir / "build" / "libdir"
            libdir.mkdir()
            missing_dir = stage_dir / "build" / "absent"
            semicolon = copy.deepcopy(manifest)
            semicolon["library_path"] = [f"{libdir};{libdir}"]
            gone = copy.deepcopy(manifest)
            gone["library_path"] = [str(missing_dir)]
            inside = copy.deepcopy(manifest)
            inside["library_path"] = [str(libdir)]
            file_dir = copy.deepcopy(manifest)
            file_dir["library_path"] = [
                str(stage_dir / "build" / "bin" / "llama-server")
            ]
            for doc, expect in (
                (stray, "blocked"),
                (semicolon, "blocked"),
                (gone, "blocked"),
                (file_dir, "blocked"),
                (inside, "planned"),
            ):
                with (
                    self.subTest(library=doc["library_path"]),
                    mock.patch.object(startup, "run_command") as run,
                ):
                    report = startup.check_startup(doc, str(stage_dir))
                self.assertEqual(report["status"], expect)
                run.assert_not_called()
            argv = startup.check_startup(inside, str(stage_dir))["commands"][0]["argv"]
            env_at = argv.index("LD_LIBRARY_PATH")
            self.assertEqual(argv[env_at - 1], "--setenv")
            self.assertEqual(argv[env_at + 1], str(libdir))

    def test_argv_namespace_and_env_contract(self):
        with tempfile.TemporaryDirectory() as tmp:
            manifest, stage_dir = stage_fixture(tmp)
            report = startup.check_startup(manifest, str(stage_dir))
            argv = report["commands"][0]["argv"]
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
            self.assertEqual(argv[argv.index("--cap-drop") + 1], "ALL")
            self.assertEqual(argv[argv.index("--chdir") + 1], "/tmp")
            self.assertNotIn("--dev-bind", argv)
            self.assertNotIn("/home", argv)
            self.assertNotIn("/opt", argv)
            self.assertNotIn("/dev/dri", argv)
            self.assertNotIn("/dev/kfd", argv)

    def test_missing_tool_or_planning_failure_blocked(self):
        with tempfile.TemporaryDirectory() as tmp:
            manifest, stage_dir = stage_fixture(tmp)
            with (
                mock.patch.object(startup.shutil, "which", return_value=None),
                mock.patch.object(startup, "run_command") as run,
            ):
                report = startup.check_startup(manifest, str(stage_dir))
            self.assertEqual(report["status"], "blocked")
            run.assert_not_called()
            with (
                mock.patch.object(startup, "sandbox_base", side_effect=OSError("io")),
                mock.patch.object(startup.tempfile, "TemporaryDirectory") as tempdir,
            ):
                report = startup.check_startup(manifest, str(stage_dir))
            self.assertEqual(report["status"], "blocked")
            self.assertIn("sandbox planning failed", str(report["errors"]))
            tempdir.assert_not_called()


class StartupExecuteTests(unittest.TestCase):
    def test_execute_success_and_failure_contract(self):
        with tempfile.TemporaryDirectory() as tmp:
            manifest, stage_dir = stage_fixture(tmp)
            (stage_dir / "report.json").write_text('{"sentinel": true}')
            manifest_copy = copy.deepcopy(manifest)
            before = fingerprint(stage_dir)
            with mock.patch.object(
                startup, "run_command", side_effect=fake_run()
            ) as run:
                report = startup.check_startup(manifest, str(stage_dir), execute=True)
            self.assertEqual(report["status"], "startup_passed")
            self.assertTrue(report["startup_verified"])
            self.assertFalse(report["runtime_verified"])
            self.assertFalse(report["promotes"])
            self.assertEqual(run.call_count, 2)
            for command in report["commands"]:
                self.assertEqual(command["returncode"], 0)
                self.assertEqual(command["output"], "fixture version 1.0\n")
            self.assertEqual(manifest, manifest_copy)
            self.assertEqual(fingerprint(stage_dir), before)
            self.assertEqual(
                json.loads((stage_dir / "report.json").read_text()),
                {"sentinel": True},
            )
            manifest2, stage2 = stage_fixture(tmp, name="stage2")
            first_fail = iter([1, 0])

            def failing(argv, log_path, timeout, limit):
                Path(log_path).write_text("partial\n")
                return next(first_fail)

            with mock.patch.object(startup, "run_command", side_effect=failing) as run:
                report = startup.check_startup(manifest2, str(stage2), execute=True)
            self.assertEqual(report["status"], "failed")
            self.assertFalse(report["startup_verified"])
            self.assertIn("llama-server --version failed", str(report["errors"]))
            self.assertEqual(run.call_count, 1)
            self.assertEqual(report["commands"][0]["output"], "partial\n")
            self.assertIsNone(report["commands"][1]["returncode"])

    def test_execute_timeout_limit_and_interrupt_statuses(self):
        cases = (
            (
                subprocess.TimeoutExpired("cmd", 5),
                "timed_out",
            ),
            (build_sandbox.OutputLimitError("over"), "output_limited"),
            (KeyboardInterrupt(), "interrupted"),
            (OSError("io"), "failed"),
        )
        for raised, status in cases:
            with self.subTest(status=status), tempfile.TemporaryDirectory() as tmp:
                manifest, stage_dir = stage_fixture(tmp)

                def run(argv, log_path, timeout, limit, _r=raised):
                    Path(log_path).write_text("before\n")
                    raise _r

                with mock.patch.object(startup, "run_command", side_effect=run):
                    report = startup.check_startup(
                        manifest, str(stage_dir), execute=True
                    )
                self.assertEqual(report["status"], status)
                self.assertFalse(report["startup_verified"])
                self.assertEqual(report["commands"][0]["output"], "before\n")

    def test_shared_deadline_limits_second_command(self):
        with tempfile.TemporaryDirectory() as tmp:
            manifest, stage_dir = stage_fixture(tmp)
            calls = []

            def run(argv, log_path, timeout, limit):
                calls.append(timeout)
                Path(log_path).write_text("v\n")
                return 0

            with (
                mock.patch.object(startup, "run_command", side_effect=run),
                mock.patch.object(
                    startup.time, "monotonic", side_effect=(0.0, 0.0, 3.0)
                ),
            ):
                report = startup.check_startup(
                    manifest, str(stage_dir), execute=True, timeout=10
                )
            self.assertEqual(report["status"], "startup_passed")
            self.assertEqual(calls, [10, 7])
            calls.clear()
            manifest2, stage2 = stage_fixture(tmp, name="stage2")
            with (
                mock.patch.object(startup, "run_command", side_effect=run),
                mock.patch.object(
                    startup.time, "monotonic", side_effect=(0.0, 0.0, 20.0)
                ),
            ):
                report = startup.check_startup(
                    manifest2, str(stage2), execute=True, timeout=10
                )
            self.assertEqual(report["status"], "timed_out")
            self.assertEqual(len(calls), 1)


@unittest.skipUnless(platform.machine() == "x86_64", "fixture is x86-64 Linux only")
class RealStartupIntegrationTests(unittest.TestCase):
    def test_startup_executes_pinned_fixture_in_real_sandbox(self):
        _require_sandbox(self)
        with tempfile.TemporaryDirectory() as tmp:
            manifest, stage_dir = stage_fixture(
                tmp, data=startup_elf(b"fixture startup\n", 0)
            )
            (stage_dir / "report.json").write_text('{"sentinel": true}')
            before = fingerprint(stage_dir)
            report = startup.check_startup(manifest, str(stage_dir), execute=True)
            self.assertEqual(report["status"], "startup_passed")
            self.assertTrue(report["startup_verified"])
            self.assertFalse(report["runtime_verified"])
            self.assertFalse(report["promotes"])
            for command in report["commands"]:
                self.assertEqual(command["returncode"], 0)
                self.assertEqual(command["output"], "fixture startup\n")
            self.assertEqual(fingerprint(stage_dir), before)
            self.assertEqual(
                json.loads((stage_dir / "report.json").read_text()),
                {"sentinel": True},
            )

    def test_startup_output_cap_enforced_in_real_sandbox(self):
        _require_sandbox(self)
        with tempfile.TemporaryDirectory() as tmp:
            manifest, stage_dir = stage_fixture(
                tmp, data=startup_elf(b"A" * (STARTUP_LIMIT + 1), 0)
            )
            before = fingerprint(stage_dir)
            report = startup.check_startup(manifest, str(stage_dir), execute=True)
            self.assertEqual(report["status"], "output_limited")
            self.assertFalse(report["startup_verified"])
            self.assertEqual(report["commands"][0]["output"], "A" * STARTUP_LIMIT)
            self.assertIsNone(report["commands"][1]["returncode"])
            self.assertEqual(report["commands"][1]["output"], "")
            self.assertEqual(fingerprint(stage_dir), before)

    def test_startup_nonzero_exit_fails_second_never_runs(self):
        _require_sandbox(self)
        with tempfile.TemporaryDirectory() as tmp:
            manifest, stage_dir = stage_fixture(
                tmp, data=startup_elf(b"fixture startup\n", 7)
            )
            report = startup.check_startup(manifest, str(stage_dir), execute=True)
            self.assertEqual(report["status"], "failed")
            self.assertIn("llama-server --version failed", str(report["errors"]))
            self.assertEqual(report["commands"][0]["returncode"], 7)
            self.assertIsNone(report["commands"][1]["returncode"])
            self.assertEqual(report["commands"][0]["output"], "fixture startup\n")


if __name__ == "__main__":
    unittest.main()
