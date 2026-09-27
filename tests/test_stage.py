import copy
import hashlib
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from test_elf_reader import build_elf
from test_verify_source import git, make_repo

from khazlai_ctl import build_sandbox, stage, stage_snapshot, verify


class _Repo:
    def __init__(self, source, manifest):
        self.source = source
        self.manifest = manifest
        self.head = manifest["source"]["commit"]


def mkrepo(test):
    source, manifest = make_repo(test, channel="nightly", tag=None)
    return _Repo(source, manifest)


def repin(repo):
    repo.head = git(repo.source, "rev-parse", "HEAD").strip()
    repo.manifest["source"]["commit"] = repo.head


def fresh_dir(test, name):
    tmp = tempfile.TemporaryDirectory()
    test.addCleanup(tmp.cleanup)
    return Path(tmp.name) / name


def stage_args(test):
    repo = mkrepo(test)
    stage_dir = str(fresh_dir(test, "new stage"))
    return repo.manifest, repo, stage_dir


def fake_runner(stage_path, result=0, write_outputs=True, calls=None):
    def run(argv, log_path, timeout):
        if calls is not None:
            calls.append((argv, Path(log_path), timeout))
        Path(log_path).write_text("builder output\n")
        if write_outputs and "--build" in argv:
            bin_dir = stage_path / "build" / "bin"
            bin_dir.mkdir(exist_ok=True)
            for name in ("llama-server", "llama-bench"):
                output = bin_dir / name
                output.write_bytes(build_elf())
                output.chmod(0o755)
        return result

    return run


def tracked_symlink(repo, name, target):
    os.symlink(target, repo.source / name)


def source_fingerprint(repo):
    files = {}
    for path in sorted(repo.source.rglob("*")):
        if ".git" in path.parts:
            continue
        if path.is_file() and not path.is_symlink():
            files[str(path.relative_to(repo.source))] = path.read_bytes()
    return files, (repo.source / ".git" / "index").stat().st_mtime_ns


class SnapshotTests(unittest.TestCase):
    def test_snapshot_copies_only_pinned_tracked_files(self):
        repo = mkrepo(self)
        manifest = repo.manifest
        (repo.source / "untracked.txt").write_text("junk")
        destination = fresh_dir(self, "snap")
        stage_snapshot.snapshot_source(manifest, repo.source, destination)
        self.assertEqual(
            (destination / "main.txt").read_bytes(),
            (repo.source / "main.txt").read_bytes(),
        )
        self.assertTrue((destination / ".gitignore").exists())
        self.assertFalse((destination / ".git").exists())
        self.assertFalse((destination / "untracked.txt").exists())
        self.assertEqual(stat.S_IMODE(destination.stat().st_mode), 0o700)

    def test_snapshot_preserves_modes_and_internal_links(self):
        repo = mkrepo(self)
        tool = repo.source / "tool.sh"
        tool.write_text("#!/bin/sh\n")
        tool.chmod(0o755)
        tracked_symlink(repo, "rel-link", "main.txt")
        tracked_symlink(repo, "dir-link", ".")
        git(repo.source, "add", "-A")
        git(repo.source, "commit", "-q", "-m", "links")
        repin(repo)
        destination = fresh_dir(self, "snap")
        stage_snapshot.snapshot_source(repo.manifest, repo.source, destination)
        self.assertEqual(stat.S_IMODE((destination / "tool.sh").stat().st_mode), 0o755)
        self.assertEqual(stat.S_IMODE((destination / "main.txt").stat().st_mode), 0o644)
        self.assertTrue((destination / "rel-link").is_symlink())
        self.assertEqual((destination / "rel-link").readlink(), Path("main.txt"))
        self.assertTrue((destination / "dir-link").is_symlink())

    def test_snapshot_rejects_bad_links(self):
        cases = (
            ("absolute", {"link": "/etc/passwd"}, stage_snapshot.SnapshotError),
            ("dangling", {"link": "nonexistent.txt"}, OSError),
            (
                "escaping",
                {"link": "../escape.txt"},
                stage_snapshot.SnapshotError,
            ),
        )
        for name, links, error in cases:
            with self.subTest(name=name):
                repo = mkrepo(self)
                for link, target in links.items():
                    tracked_symlink(repo, link, target)
                git(repo.source, "add", "-A")
                git(repo.source, "commit", "-q", "-m", name)
                repin(repo)
                destination = fresh_dir(self, f"{name}-snap")
                if name == "escaping":
                    (destination.parent / "escape.txt").write_text("x")
                with self.assertRaises(error):
                    stage_snapshot.snapshot_source(
                        repo.manifest, repo.source, destination
                    )
        repo = mkrepo(self)
        tracked_symlink(repo, "loop-a", "loop-b")
        tracked_symlink(repo, "loop-b", "loop-a")
        git(repo.source, "add", "-A")
        git(repo.source, "commit", "-q", "-m", "loop")
        repin(repo)
        with self.assertRaises((OSError, RuntimeError)):
            stage_snapshot.snapshot_source(
                repo.manifest, repo.source, fresh_dir(self, "loop-snap")
            )

    def test_snapshot_detects_worktree_edit_and_special_type(self):
        repo = mkrepo(self)
        manifest = repo.manifest
        (repo.source / "main.txt").write_text("edited after pin\n")
        with self.assertRaises(verify.VerificationError):
            stage_snapshot.snapshot_source(
                manifest, repo.source, fresh_dir(self, "edited-snap")
            )
        repo = mkrepo(self)
        tracked = repo.source / "main.txt"
        tracked.unlink()
        os.mkfifo(tracked)
        with self.assertRaises(stage_snapshot.SnapshotError):
            stage_snapshot.snapshot_source(
                repo.manifest, repo.source, fresh_dir(self, "fifo-snap")
            )

    def test_snapshot_nested_link_creates_private_parents(self):
        repo = mkrepo(self)
        (repo.source / "a" / "deep").mkdir(parents=True)
        tracked_symlink(repo, "a/deep/link", "../../main.txt")
        (repo.source / "b" / "c").mkdir(parents=True)
        (repo.source / "b" / "c" / "file.txt").write_text("nested\n")
        git(repo.source, "add", "-A")
        git(repo.source, "commit", "-q", "-m", "nested")
        repin(repo)
        destination = fresh_dir(self, "nested-snap")
        stage_snapshot.snapshot_source(repo.manifest, repo.source, destination)
        link = destination / "a" / "deep" / "link"
        self.assertTrue(link.is_symlink())
        self.assertEqual(link.readlink(), Path("../../main.txt"))
        self.assertEqual(
            link.resolve(strict=True),
            (destination / "main.txt").resolve(),
        )
        for directory in (
            destination / "a",
            destination / "a" / "deep",
            destination / "b",
            destination / "b" / "c",
        ):
            self.assertEqual(stat.S_IMODE(directory.stat().st_mode), 0o700, directory)

    def test_snapshot_requires_new_destination_and_keeps_source(self):
        repo = mkrepo(self)
        manifest = repo.manifest
        before = source_fingerprint(repo)
        destination = fresh_dir(self, "snap")
        stage_snapshot.snapshot_source(manifest, repo.source, destination)
        self.assertEqual(source_fingerprint(repo), before)
        with self.assertRaises(FileExistsError):
            stage_snapshot.snapshot_source(manifest, repo.source, destination)

    def test_observed_hash_detects_same_size_metadata_change(self):
        root = fresh_dir(self, "hash")
        root.mkdir()
        target = root / "out"
        data = b"payload-bytes"
        target.write_bytes(data)
        self.assertEqual(
            stage_snapshot.hash_regular_file(target),
            hashlib.sha256(data).hexdigest(),
        )
        real_fstat = os.fstat
        calls = []

        def shifted(fd, *args, **kwargs):
            calls.append(fd)
            result = real_fstat(fd, *args, **kwargs)
            if len(calls) == 1:
                return result
            return types.SimpleNamespace(
                st_dev=result.st_dev,
                st_ino=result.st_ino,
                st_size=result.st_size,
                st_mode=result.st_mode,
                st_mtime_ns=result.st_mtime_ns + 1,
                st_ctime_ns=result.st_ctime_ns + 1,
            )

        with (
            mock.patch.object(stage_snapshot.os, "fstat", side_effect=shifted),
            self.assertRaises(stage_snapshot.SnapshotError),
        ):
            stage_snapshot.hash_regular_file(target)


class StageBuildValidationTests(unittest.TestCase):
    def test_preview_plans_without_writes(self):
        manifest, repo, stage_dir = stage_args(self)
        with mock.patch.object(stage, "run_build_command") as run:
            report = stage.stage_build(manifest, str(repo.source), stage_dir)
        run.assert_not_called()
        self.assertEqual(report["status"], "planned")
        self.assertFalse(report["execute"])
        self.assertFalse(report["stage_created"])
        self.assertFalse(os.path.lexists(stage_dir))
        self.assertEqual(report["source_verification"]["status"], "verified")
        self.assertFalse(report["snapshot_verified"])
        self.assertIsNone(report["artifact_verification"])
        self.assertEqual(report["observed_outputs"], [])
        self.assertEqual(report["errors"], [])
        self.assertEqual(report["jobs"], 1)
        self.assertEqual(report["timeout_seconds"], 3600)
        self.assertFalse(report["runtime_verified"])
        self.assertFalse(report["promotes"])
        self.assertEqual(report["operation"], "stage_build")
        self.assertEqual(
            [command["name"] for command in report["commands"]],
            ["configure", "build"],
        )
        for command in report["commands"]:
            self.assertIsNone(command["returncode"])
            self.assertTrue(command["log_path"].endswith(".log"))
            self.assertIn("/usr/bin/cmake", command["argv"])
            self.assertNotIn("--dev-bind", command["argv"])
            self.assertNotIn("/home", command["argv"])
            self.assertNotIn("/opt", command["argv"])
        build_argv = report["commands"][1]["argv"]
        self.assertEqual(build_argv[build_argv.index("--parallel") + 1], "1")
        for command in report["commands"]:
            self.assertEqual(
                command["output_limit_bytes"],
                build_sandbox.BUILD_OUTPUT_LIMIT,
            )
        self.assertEqual(report["limitations"], stage.LIMITATIONS)

    def test_invalid_inputs_rejected_before_any_io(self):
        manifest, repo, stage_dir = stage_args(self)
        parent = str(Path(stage_dir).parent)
        missing_parent = str(Path(parent) / "absent" / "stage")
        existing_dir = fresh_dir(self, "taken")
        existing_dir.mkdir()
        existing_file = fresh_dir(self, "taken-file")
        existing_file.write_text("x")
        broken_link = fresh_dir(self, "taken-link")
        os.symlink("nonexistent-target", broken_link)
        inside_source = str(repo.source / "staged")
        nested_root = fresh_dir(self, "host")
        nested_root.mkdir()
        nested_source = nested_root / "repo"
        nested_source.mkdir()
        wrong_entry = {
            "schema_version": 1,
            "kind": "elf_artifact_set",
            "entrypoints": ["/other/build/bin/llama-server"],
            "library_path": [],
            "files": [{"path": "/other/build/bin/llama-server", "sha256": "a" * 64}],
        }
        cases: list = [
            ({"wrong": True}, str(repo.source), stage_dir, {}),
            (manifest, "relative", stage_dir, {}),
            (manifest, str(repo.source) + "\n", stage_dir, {}),
            (manifest, str(repo.source), "relative", {}),
            (manifest, str(repo.source), missing_parent, {}),
            (manifest, str(repo.source), str(existing_dir), {}),
            (manifest, str(repo.source), str(existing_file), {}),
            (manifest, str(repo.source), str(broken_link), {}),
            (manifest, str(repo.source), inside_source, {}),
            (manifest, str(nested_source), str(nested_root), {}),
            (manifest, str(repo.source), stage_dir, {"jobs": 0}),
            (manifest, str(repo.source), stage_dir, {"jobs": -1}),
            (manifest, str(repo.source), stage_dir, {"jobs": True}),
            (manifest, str(repo.source), stage_dir, {"jobs": "2"}),
            (manifest, str(repo.source), stage_dir, {"timeout": 0}),
            (manifest, str(repo.source), stage_dir, {"timeout": True}),
            (manifest, str(repo.source), stage_dir, {"execute": 1}),
            (manifest, str(repo.source), stage_dir, {"execute": "yes"}),
            (
                manifest,
                str(repo.source),
                stage_dir,
                {"artifact_manifest": wrong_entry},
            ),
            (
                manifest,
                str(repo.source),
                stage_dir,
                {"artifact_manifest": {"kind": "nope"}},
            ),
        ]
        linked_parent = fresh_dir(self, "linked-parent")
        os.symlink(repo.source, linked_parent)
        cases.append((manifest, str(repo.source), str(linked_parent / "staged"), {}))
        frozen = copy.deepcopy(manifest)
        frozen_entry = copy.deepcopy(wrong_entry)
        with mock.patch.object(stage, "run_build_command") as run:
            for args_manifest, source, target, kwargs in cases:
                with (
                    self.subTest(source=source, stage=target, kwargs=kwargs),
                    mock.patch("subprocess.run") as spawned,
                    self.assertRaises((ValueError, TypeError)),
                ):
                    stage.stage_build(args_manifest, source, target, **kwargs)
                spawned.assert_not_called()
            run.assert_not_called()
        self.assertEqual(manifest, frozen)
        self.assertEqual(wrong_entry, frozen_entry)

    def test_blocked_when_source_unverified_or_tools_missing(self):
        manifest, repo, stage_dir = stage_args(self)
        (repo.source / "main.txt").write_text("dirty\n")
        with mock.patch.object(stage, "run_build_command") as run:
            report = stage.stage_build(manifest, str(repo.source), stage_dir)
        run.assert_not_called()
        self.assertEqual(report["status"], "blocked")
        self.assertFalse(os.path.lexists(stage_dir))
        self.assertTrue(report["errors"])
        manifest["source"]["commit"] = "0" * 40
        report = stage.stage_build(manifest, str(repo.source), stage_dir)
        self.assertEqual(report["status"], "blocked")
        manifest, repo, stage_dir = stage_args(self)
        with mock.patch.object(stage.shutil, "which", return_value=None):
            report = stage.stage_build(manifest, str(repo.source), stage_dir)
        self.assertEqual(report["status"], "blocked")
        self.assertFalse(os.path.lexists(stage_dir))
        with mock.patch.object(stage.os, "access", return_value=False):
            report = stage.stage_build(manifest, str(repo.source), stage_dir)
        self.assertEqual(report["status"], "blocked")


class StageBuildExecuteTests(unittest.TestCase):
    def test_execute_without_manifest_builds_unverified(self):
        manifest, repo, stage_dir = stage_args(self)
        frozen = copy.deepcopy(manifest)
        before = source_fingerprint(repo)
        with mock.patch.object(
            stage,
            "run_build_command",
            side_effect=fake_runner(Path(stage_dir)),
        ) as run:
            report = stage.stage_build(
                manifest, str(repo.source), stage_dir, execute=True, jobs=4
            )
        self.assertEqual(manifest, frozen)
        self.assertEqual(report["status"], "built_unverified")
        self.assertTrue(report["stage_created"])
        self.assertTrue(report["snapshot_verified"])
        self.assertIsNone(report["artifact_verification"])
        self.assertEqual(run.call_count, 2)
        for command in report["commands"]:
            self.assertEqual(command["returncode"], 0)
        self.assertEqual(len(report["observed_outputs"]), 2)
        for observed in report["observed_outputs"]:
            self.assertFalse(observed["trusted"])
            self.assertEqual(len(observed["sha256"]), 64)
            self.assertIn("llama-", observed["path"])
        stage_dir_path = Path(stage_dir)
        self.assertEqual(
            json.loads((stage_dir_path / "report.json").read_text()), report
        )
        self.assertTrue((stage_dir_path / "profile.json").exists())
        self.assertFalse((stage_dir_path / "expected-artifacts.json").exists())
        self.assertTrue((stage_dir_path / "logs" / "configure.log").exists())
        self.assertTrue((stage_dir_path / "logs" / "build.log").exists())
        self.assertTrue((stage_dir_path / "source" / "main.txt").exists())
        self.assertFalse((stage_dir_path / "source" / ".git").exists())
        self.assertEqual(stat.S_IMODE(stage_dir_path.stat().st_mode), 0o700)
        self.assertEqual(source_fingerprint(repo), before)
        build_argv = report["commands"][1]["argv"]
        self.assertEqual(build_argv[build_argv.index("--parallel") + 1], "4")

    def test_execute_with_manifest_stages_verified(self):
        manifest, repo, stage_dir = stage_args(self)
        digest = hashlib.sha256(build_elf()).hexdigest()
        expected = {
            "schema_version": 1,
            "kind": "elf_artifact_set",
            "entrypoints": [
                f"{stage_dir}/build/bin/llama-server",
                f"{stage_dir}/build/bin/llama-bench",
            ],
            "library_path": [],
            "files": [
                {
                    "path": f"{stage_dir}/build/bin/{name}",
                    "sha256": digest,
                }
                for name in ("llama-server", "llama-bench")
            ],
        }
        frozen_expected = copy.deepcopy(expected)
        with mock.patch.object(
            stage,
            "run_build_command",
            side_effect=fake_runner(Path(stage_dir)),
        ):
            report = stage.stage_build(
                manifest,
                str(repo.source),
                stage_dir,
                artifact_manifest=expected,
                execute=True,
            )
        self.assertEqual(expected, frozen_expected)
        self.assertEqual(report["status"], "staged_verified")
        self.assertEqual(report["artifact_verification"]["status"], "verified")
        self.assertEqual(report["observed_outputs"], [])
        self.assertTrue((Path(stage_dir) / "expected-artifacts.json").exists())
        expected["files"][0]["sha256"] = "0" * 64
        manifest2, repo2, stage_dir2 = stage_args(self)
        expected["entrypoints"] = [
            f"{stage_dir2}/build/bin/llama-server",
            f"{stage_dir2}/build/bin/llama-bench",
        ]
        expected["files"] = [
            {
                "path": f"{stage_dir2}/build/bin/{name}",
                "sha256": "0" * 64,
            }
            for name in ("llama-server", "llama-bench")
        ]
        with mock.patch.object(
            stage,
            "run_build_command",
            side_effect=fake_runner(Path(stage_dir2)),
        ):
            report = stage.stage_build(
                manifest2,
                str(repo2.source),
                stage_dir2,
                artifact_manifest=expected,
                execute=True,
            )
        self.assertEqual(report["status"], "failed")
        self.assertEqual(report["errors"][0]["message"], "artifact verification failed")

    def test_execute_command_failure_timeout_and_interrupt(self):
        manifest, repo, stage_dir = stage_args(self)
        with mock.patch.object(
            stage,
            "run_build_command",
            side_effect=fake_runner(Path(stage_dir), result=3),
        ) as run:
            report = stage.stage_build(
                manifest, str(repo.source), stage_dir, execute=True
            )
        self.assertEqual(report["status"], "failed")
        self.assertEqual(report["errors"][0]["message"], "configure failed")
        self.assertEqual(run.call_count, 1)
        self.assertTrue((Path(stage_dir) / "logs" / "configure.log").exists())
        manifest, repo, stage_dir = stage_args(self)
        results = iter((0, 7))
        runner = fake_runner(Path(stage_dir))

        def second_fails(argv, log_path, timeout):
            runner(argv, log_path, timeout)
            return next(results)

        with mock.patch.object(stage, "run_build_command", side_effect=second_fails):
            report = stage.stage_build(
                manifest, str(repo.source), stage_dir, execute=True
            )
        self.assertEqual(report["status"], "failed")
        self.assertEqual(report["errors"][0]["message"], "build failed")
        self.assertIsNone(report["artifact_verification"])
        manifest, repo, stage_dir = stage_args(self)
        with mock.patch.object(
            stage,
            "run_build_command",
            side_effect=subprocess.TimeoutExpired("bwrap", 1),
        ):
            report = stage.stage_build(
                manifest, str(repo.source), stage_dir, execute=True
            )
        self.assertEqual(report["status"], "timed_out")
        self.assertTrue((Path(stage_dir) / "report.json").exists())
        manifest, repo, stage_dir = stage_args(self)
        with mock.patch.object(
            stage,
            "run_build_command",
            side_effect=build_sandbox.OutputLimitError(
                "subprocess output exceeded 16777216-byte limit"
            ),
        ) as run:
            report = stage.stage_build(
                manifest, str(repo.source), stage_dir, execute=True
            )
        self.assertEqual(report["status"], "failed")
        self.assertIn("exceeded 16777216-byte limit", str(report["errors"]))
        self.assertEqual(run.call_count, 1)
        self.assertIsNone(report["artifact_verification"])
        manifest, repo, stage_dir = stage_args(self)
        with mock.patch.object(
            stage,
            "run_build_command",
            side_effect=KeyboardInterrupt,
        ):
            report = stage.stage_build(
                manifest, str(repo.source), stage_dir, execute=True
            )
        self.assertEqual(report["status"], "interrupted")
        persisted = json.loads((Path(stage_dir) / "report.json").read_text())
        self.assertEqual(persisted, report)

    def test_report_tmp_is_never_deleted(self):
        stage_path = fresh_dir(self, "stage")
        stage_path.mkdir()
        stage._save_report({"status": "building"}, stage_path)
        sentinel = stage_path / ".report.json.tmp"
        sentinel.write_text("sentinel")
        prior = (stage_path / "report.json").read_bytes()
        with self.assertRaises(FileExistsError):
            stage._save_report({"status": "verified"}, stage_path)
        self.assertEqual(sentinel.read_text(), "sentinel")
        self.assertEqual((stage_path / "report.json").read_bytes(), prior)

    def test_final_persist_failure_marks_failed_not_success(self):
        manifest, repo, stage_dir = stage_args(self)
        real_save = stage._save_report
        calls = []

        def flaky(report_arg, path):
            calls.append(report_arg["status"])
            if len(calls) == 3:
                raise OSError("disk full")
            return real_save(report_arg, path)

        with (
            mock.patch.object(
                stage,
                "run_build_command",
                side_effect=fake_runner(Path(stage_dir)),
            ),
            mock.patch.object(stage, "_save_report", side_effect=flaky),
        ):
            report = stage.stage_build(
                manifest, str(repo.source), stage_dir, execute=True
            )
        self.assertEqual(calls, ["staging", "building", "built_unverified"])
        self.assertEqual(report["status"], "failed")
        self.assertIn("could not persist stage report", str(report["errors"]))
        persisted = json.loads((Path(stage_dir) / "report.json").read_text())
        self.assertEqual(persisted["status"], "building")

    def test_external_stage_creation_race_fails_closed(self):
        manifest, repo, stage_dir = stage_args(self)
        real_prefix = stage.sandbox_prefix

        created = False

        def racing(*args, **kwargs):
            nonlocal created
            if not created:
                created = True
                target = Path(stage_dir)
                target.mkdir()
                (target / "sentinel").write_text("foreign")
            return real_prefix(*args, **kwargs)

        with (
            mock.patch.object(stage, "sandbox_prefix", side_effect=racing),
            mock.patch.object(stage, "run_build_command") as run,
        ):
            report = stage.stage_build(
                manifest, str(repo.source), stage_dir, execute=True
            )
        self.assertEqual(report["status"], "failed")
        self.assertFalse(report["stage_created"])
        self.assertEqual((Path(stage_dir) / "sentinel").read_text(), "foreign")
        self.assertFalse((Path(stage_dir) / "report.json").exists())
        run.assert_not_called()

    def test_sandbox_planning_failure_reports_blocked(self):
        manifest, repo, stage_dir = stage_args(self)
        for error in (RuntimeError("boom"), OSError("io")):
            with (
                self.subTest(error=type(error).__name__),
                mock.patch.object(stage, "sandbox_prefix", side_effect=error),
                mock.patch.object(stage, "run_build_command") as run,
            ):
                report = stage.stage_build(manifest, str(repo.source), stage_dir)
            self.assertEqual(report["status"], "blocked")
            self.assertIn("sandbox planning failed", str(report["errors"]))
            self.assertFalse(os.path.lexists(stage_dir))
            run.assert_not_called()

    def test_source_edit_after_gate_fails_before_build(self):
        manifest, repo, stage_dir = stage_args(self)
        real_verify = stage.verify_source

        def mutating(manifest_arg, source_arg):
            result = real_verify(manifest_arg, source_arg)
            (Path(source_arg) / "main.txt").write_text("edited mid-flight\n")
            return result

        with (
            mock.patch.object(stage, "verify_source", side_effect=mutating),
            mock.patch.object(stage, "run_build_command") as run,
        ):
            report = stage.stage_build(
                manifest, str(repo.source), stage_dir, execute=True
            )
        self.assertEqual(report["status"], "failed")
        self.assertFalse(report["snapshot_verified"])
        self.assertTrue((Path(stage_dir) / "report.json").exists())
        run.assert_not_called()

    def test_total_budget_exhausted_before_next_command(self):
        manifest, repo, stage_dir = stage_args(self)
        calls = []

        def run(argv, log_path, timeout):
            calls.append(timeout)
            Path(log_path).write_text("log\n")
            return 0

        with (
            mock.patch.object(stage, "run_build_command", side_effect=run),
            mock.patch.object(stage.time, "monotonic", side_effect=(0.0, 0.0, 2.0)),
        ):
            report = stage.stage_build(
                manifest, str(repo.source), stage_dir, execute=True, timeout=1
            )
        self.assertEqual(report["status"], "timed_out")
        self.assertEqual(len(calls), 1)
        self.assertIsNone(report["artifact_verification"])

    def test_reference_build_pins_are_never_reused(self):
        manifest, repo, stage_dir = stage_args(self)
        manifest["reference_build"] = {
            "system": "fixture host",
            "llama_server_sha256": "0" * 64,
            "llama_bench_sha256": "0" * 64,
        }
        with (
            mock.patch.object(
                stage,
                "run_build_command",
                side_effect=fake_runner(Path(stage_dir)),
            ),
            mock.patch("khazlai_ctl.artifacts.verify_artifacts") as gate,
        ):
            report = stage.stage_build(
                manifest, str(repo.source), stage_dir, execute=True
            )
        gate.assert_not_called()
        self.assertEqual(report["status"], "built_unverified")
        self.assertEqual(len(report["observed_outputs"]), 2)
        for observed in report["observed_outputs"]:
            self.assertFalse(observed["trusted"])
            self.assertNotEqual(observed["sha256"], "0" * 64)

    def test_execute_deadline_is_shared_across_commands(self):
        manifest, repo, stage_dir = stage_args(self)
        calls = []
        with (
            mock.patch.object(
                stage,
                "run_build_command",
                side_effect=fake_runner(Path(stage_dir), calls=calls),
            ),
            mock.patch.object(stage.time, "monotonic", side_effect=(0.0, 0.0, 50.0)),
        ):
            report = stage.stage_build(
                manifest,
                str(repo.source),
                stage_dir,
                execute=True,
                timeout=3600,
            )
        self.assertEqual(report["status"], "built_unverified")
        self.assertEqual([call[2] for call in calls], [3600, 3550])

    def test_execute_rejects_missing_and_bad_outputs(self):
        manifest, repo, stage_dir = stage_args(self)
        with mock.patch.object(
            stage,
            "run_build_command",
            side_effect=fake_runner(Path(stage_dir), write_outputs=False),
        ):
            report = stage.stage_build(
                manifest, str(repo.source), stage_dir, execute=True
            )
        self.assertEqual(report["status"], "failed")
        manifest, repo, stage_dir = stage_args(self)

        def nonexec(argv, log_path, timeout):
            Path(log_path).write_text("log\n")
            if "--build" in argv:
                bin_dir = Path(stage_dir) / "build" / "bin"
                bin_dir.mkdir(exist_ok=True)
                for name in ("llama-server", "llama-bench"):
                    output = bin_dir / name
                    output.write_bytes(build_elf())
                    output.chmod(0o644)
            return 0

        with mock.patch.object(stage, "run_build_command", side_effect=nonexec):
            report = stage.stage_build(
                manifest, str(repo.source), stage_dir, execute=True
            )
        self.assertEqual(report["status"], "failed")
        manifest, repo, stage_dir = stage_args(self)

        def symlinked(argv, log_path, timeout):
            Path(log_path).write_text("log\n")
            if "--build" in argv:
                bin_dir = Path(stage_dir) / "build" / "bin"
                bin_dir.mkdir(exist_ok=True)
                target = bin_dir / "real.so"
                target.write_bytes(build_elf())
                target.chmod(0o755)
                for name in ("llama-server", "llama-bench"):
                    (bin_dir / name).symlink_to("real.so")
            return 0

        with mock.patch.object(stage, "run_build_command", side_effect=symlinked):
            report = stage.stage_build(
                manifest, str(repo.source), stage_dir, execute=True
            )
        self.assertEqual(report["status"], "failed")

    def test_stage_reuse_is_rejected(self):
        manifest, repo, stage_dir = stage_args(self)
        with mock.patch.object(
            stage,
            "run_build_command",
            side_effect=fake_runner(Path(stage_dir)),
        ):
            stage.stage_build(manifest, str(repo.source), stage_dir, execute=True)
            with self.assertRaises(ValueError):
                stage.stage_build(manifest, str(repo.source), stage_dir, execute=True)


CMAKELISTS = """cmake_minimum_required(VERSION 3.20)
project(stage_fixture NONE)
file(MAKE_DIRECTORY "${CMAKE_BINARY_DIR}/bin")
add_custom_target(llama-server ALL
    COMMAND /bin/sh "${CMAKE_SOURCE_DIR}/copy.sh"
        "${CMAKE_SOURCE_DIR}/payload-server"
        "${CMAKE_BINARY_DIR}/bin/llama-server")
add_custom_target(llama-bench ALL
    COMMAND /bin/sh "${CMAKE_SOURCE_DIR}/copy.sh"
        "${CMAKE_SOURCE_DIR}/payload-bench"
        "${CMAKE_BINARY_DIR}/bin/llama-bench"
    COMMAND /bin/sh "${CMAKE_SOURCE_DIR}/probe.sh" "${CMAKE_SOURCE_DIR}")
"""

COPY_SH = """#!/bin/sh
cp "$1" "$2" && chmod 755 "$2"
"""

PROBE_SH = """#!/bin/sh
if touch "$1/RO-probe" 2>/dev/null; then
    echo "probe: writeable"
else
    echo "probe: readonly"
fi
echo "probe-env: ${SENTINEL_VALUE:-unset}"
"""


NAMESPACE_POLICY = (
    "bwrap: Creating new namespace failed: Operation not permitted",
    "bwrap: No permissions to create new namespace",
)


def _require_sandbox(test):
    bwrap = shutil.which("bwrap")
    if not bwrap or not os.access("/usr/bin/cmake", os.X_OK):
        test.skipTest("bwrap or /usr/bin/cmake unavailable")
    assert bwrap is not None
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        (root / "s").mkdir()
        (root / "b").mkdir()
        argv = build_sandbox.sandbox_prefix(
            str(Path(bwrap).resolve()), root / "s", root / "b"
        )
        result = subprocess.run(
            [*argv, "/usr/bin/true"],
            capture_output=True,
            timeout=30,
            check=False,
        )
    if result.returncode != 0:
        stderr = result.stderr.decode(errors="replace")
        if any(marker in stderr for marker in NAMESPACE_POLICY):
            test.skipTest(f"bwrap namespaces unavailable: {stderr[:200]}")
        test.fail(f"sandbox probe failed: {stderr[:200]}")


class RealSandboxIntegrationTests(unittest.TestCase):
    def test_sandbox_gate_skips_only_known_namespace_policy(self):
        policy = subprocess.CompletedProcess(
            [], 1, b"", b"bwrap: No permissions to create new namespace"
        )
        with (
            mock.patch("subprocess.run", return_value=policy),
            self.assertRaises(unittest.SkipTest),
        ):
            _require_sandbox(self)
        broken = subprocess.CompletedProcess(
            [],
            1,
            b"",
            b"bwrap: execvp /usr/bin/true: No such file or directory",
        )
        with (
            mock.patch("subprocess.run", return_value=broken),
            self.assertRaises(AssertionError),
        ):
            _require_sandbox(self)

    def test_stage_build_executes_in_real_sandbox(self):
        _require_sandbox(self)
        repo = mkrepo(self)
        for name, content in {
            "CMakeLists.txt": CMAKELISTS,
            "copy.sh": COPY_SH,
            "probe.sh": PROBE_SH,
            "payload-server": build_elf(),
            "payload-bench": build_elf(),
        }.items():
            target = repo.source / name
            if isinstance(content, bytes):
                target.write_bytes(content)
            else:
                target.write_text(content)
        for name in (
            "copy.sh",
            "probe.sh",
            "payload-server",
            "payload-bench",
        ):
            (repo.source / name).chmod(0o755)
        git(repo.source, "add", "-A")
        git(repo.source, "commit", "-q", "-m", "fixture")
        repin(repo)
        manifest = repo.manifest
        stage_dir = str(fresh_dir(self, "staged build"))
        digest = hashlib.sha256(build_elf()).hexdigest()
        expected = {
            "schema_version": 1,
            "kind": "elf_artifact_set",
            "entrypoints": [
                f"{stage_dir}/build/bin/llama-server",
                f"{stage_dir}/build/bin/llama-bench",
            ],
            "library_path": [],
            "files": [
                {"path": f"{stage_dir}/build/bin/{name}", "sha256": digest}
                for name in ("llama-server", "llama-bench")
            ],
        }
        before = source_fingerprint(repo)
        with mock.patch.dict(os.environ, {"SENTINEL_VALUE": "visible-on-host"}):
            report = stage.stage_build(
                manifest,
                str(repo.source),
                stage_dir,
                artifact_manifest=expected,
                execute=True,
                timeout=120,
            )
        if report["status"] != "staged_verified":
            build_log = Path(stage_dir) / "logs" / "build.log"
            detail = (
                build_log.read_text()[-2000:]
                if build_log.exists()
                else "<no build log>"
            )
            self.fail(f"status {report['status']} errors {report['errors']}\n{detail}")
        self.assertEqual(report["status"], "staged_verified")
        staged = Path(stage_dir)
        self.assertTrue((staged / "report.json").exists())
        self.assertTrue((staged / "logs" / "configure.log").exists())
        build_log = (staged / "logs" / "build.log").read_text()
        self.assertIn("probe: readonly", build_log)
        self.assertIn("probe-env: unset", build_log)
        self.assertFalse((staged / "source" / ".git").exists())
        self.assertFalse((staged / "source" / "RO-probe").exists())
        self.assertFalse((repo.source / "RO-probe").exists())
        self.assertEqual(source_fingerprint(repo), before)


if __name__ == "__main__":
    unittest.main()
