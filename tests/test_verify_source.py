import copy
import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from test_plan import fixture

from khazlai_ctl import verify

LIMITATIONS = [
    "local checkout inspection only; upstream provenance and signatures are not verified",
    "point-in-time observation; concurrent edits and future changes are not prevented",
    "toolchain, hardware, build outputs and loader dependencies are not verified",
]

UNSUPPORTED_CONFIG = (
    "filter.custom.clean",
    "extensions.partialclone",
    "remote.origin.promisor",
    "core.sparsecheckout",
)


def git(repo, *args):
    env = {
        key: value for key, value in os.environ.items() if not key.startswith("GIT_")
    }
    env.update(
        {
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_TERMINAL_PROMPT": "0",
        }
    )
    result = subprocess.run(
        [
            "git",
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.invalid",
            "-c",
            "commit.gpgsign=false",
            "-c",
            "tag.gpgsign=false",
            "-c",
            f"core.hooksPath={os.devnull}",
            "-C",
            str(repo),
            *args,
        ],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        check=True,
        shell=False,
        env=env,
    )
    return result.stdout


def make_repo(test, channel="release", tag="v0.5.0"):
    tmp = tempfile.TemporaryDirectory()
    test.addCleanup(tmp.cleanup)
    source = Path(tmp.name) / "source with spaces"
    source.mkdir()
    git(source, "init", "--template=")
    (source / "main.txt").write_text("alpha content\n")
    (source / ".gitignore").write_text("build/\n")
    git(source, "add", "main.txt", ".gitignore")
    git(source, "commit", "-m", "initial")
    commit = git(source, "rev-parse", "HEAD").strip()
    if tag is not None:
        git(source, "tag", tag)
    manifest = fixture(channel)
    manifest["source"]["commit"] = commit
    if tag is not None:
        manifest["source"]["tag"] = tag
    return source, manifest


def tree_snapshot(root):
    snapshot = {}
    for path in sorted(root.rglob("*")):
        if path.is_file() or path.is_symlink():
            rel = str(path.relative_to(root))
            snapshot[rel] = (
                path.read_bytes() if path.is_file() else b"",
                path.lstat().st_mtime_ns,
            )
    return snapshot


class VerifySourceTests(unittest.TestCase):
    def test_clean_release_checkout_reports_full_verified_shape(self):
        source, manifest = make_repo(self)
        before = copy.deepcopy(manifest)
        report = verify.verify_source(manifest, str(source))
        self.assertEqual(manifest, before)
        resolved = str(source.resolve())
        commit = manifest["source"]["commit"]
        self.assertEqual(
            sorted(report),
            [
                "channel",
                "checks",
                "limitations",
                "observed",
                "operation",
                "promotes",
                "schema_version",
                "source",
                "source_dir",
                "status",
            ],
        )
        self.assertEqual(report["schema_version"], 1)
        self.assertEqual(report["operation"], "verify_source")
        self.assertEqual(report["channel"], "release")
        self.assertEqual(report["source"], manifest["source"])
        self.assertEqual(report["source_dir"], resolved)
        self.assertEqual(
            report["observed"],
            {"root": resolved, "commit": commit, "tag_commit": commit},
        )
        self.assertEqual(
            [(check["name"], check["status"]) for check in report["checks"]],
            [
                ("worktree_root", "passed"),
                ("checkout_features", "passed"),
                ("head_commit", "passed"),
                ("release_tag", "passed"),
                ("clean_checkout", "passed"),
            ],
        )
        for check in report["checks"]:
            self.assertEqual(set(check), {"name", "status", "detail"})
        self.assertEqual(report["status"], "verified")
        self.assertFalse(report["promotes"])
        self.assertEqual(report["limitations"], LIMITATIONS)

    def test_clean_nightly_skips_release_tag(self):
        source, manifest = make_repo(self, channel="nightly", tag=None)
        report = verify.verify_source(manifest, str(source))
        self.assertEqual(report["status"], "verified")
        self.assertIsNone(report["observed"]["tag_commit"])
        self.assertEqual(
            (report["checks"][3]["name"], report["checks"][3]["status"]),
            ("release_tag", "skipped"),
        )

    def test_annotated_tag_peels_to_pinned_commit(self):
        source, manifest = make_repo(self)
        git(source, "tag", "-a", "v0.6.0", "-m", "annotated")
        manifest["source"]["tag"] = "v0.6.0"
        report = verify.verify_source(manifest, str(source))
        self.assertEqual(report["status"], "verified")
        self.assertEqual(report["observed"]["tag_commit"], manifest["source"]["commit"])

    def test_detached_linked_worktree_and_symlinked_root_pass(self):
        source, manifest = make_repo(self)
        commit = manifest["source"]["commit"]
        git(source, "checkout", "--detach", commit)
        detached = verify.verify_source(manifest, str(source))
        self.assertEqual(detached["status"], "verified")
        sibling = source.parent / "linked worktree"
        git(source, "worktree", "add", "--detach", str(sibling), commit)
        linked = verify.verify_source(manifest, str(sibling))
        self.assertEqual(linked["status"], "verified")
        self.assertEqual(linked["observed"]["root"], str(sibling.resolve()))
        alias = source.parent / "source link"
        alias.symlink_to(source)
        aliased = verify.verify_source(manifest, str(alias))
        self.assertEqual(aliased["status"], "verified")
        self.assertEqual(aliased["source_dir"], str(source.resolve()))

    def test_wrong_pinned_commit_fails_head_commit(self):
        source, manifest = make_repo(self)
        manifest["source"]["commit"] = "0" * 40
        report = verify.verify_source(manifest, str(source))
        self.assertEqual(report["status"], "failed")
        self.assertFalse(report["promotes"])
        self.assertEqual(
            [(check["name"], check["status"]) for check in report["checks"]],
            [
                ("worktree_root", "passed"),
                ("checkout_features", "passed"),
                ("head_commit", "failed"),
            ],
        )
        self.assertEqual(
            report["checks"][-1]["detail"],
            "HEAD does not match the pinned commit",
        )

    def test_missing_release_tag_fails(self):
        source, manifest = make_repo(self)
        manifest["source"]["tag"] = "v9.9.9"
        report = verify.verify_source(manifest, str(source))
        self.assertEqual(report["status"], "failed")
        self.assertEqual(
            [(check["name"], check["status"]) for check in report["checks"]],
            [
                ("worktree_root", "passed"),
                ("checkout_features", "passed"),
                ("head_commit", "passed"),
                ("release_tag", "failed"),
            ],
        )
        self.assertEqual(
            report["checks"][-1]["detail"], "git rev-parse failed (exit 128)"
        )

    def test_tag_pointing_elsewhere_fails_release_tag(self):
        source, manifest = make_repo(self)
        first = manifest["source"]["commit"]
        (source / "main.txt").write_text("second version\n")
        git(source, "commit", "-am", "second")
        git(source, "tag", "v0.6.0")
        git(source, "checkout", "--detach", first)
        manifest["source"]["tag"] = "v0.6.0"
        report = verify.verify_source(manifest, str(source))
        self.assertEqual(report["status"], "failed")
        self.assertEqual(report["checks"][-1]["name"], "release_tag")
        self.assertEqual(report["checks"][-1]["status"], "failed")
        self.assertEqual(
            report["checks"][-1]["detail"],
            "release tag does not resolve to the pinned commit",
        )
        self.assertNotEqual(report["observed"]["tag_commit"], first)

    def test_dirty_states_fail_clean_checkout(self):
        cases = {
            "modified": lambda s: (s / "main.txt").write_text("different\n"),
            "staged": lambda s: (
                (s / "main.txt").write_text("staged content\n"),
                git(s, "add", "main.txt"),
            ),
            "deleted": lambda s: (s / "main.txt").unlink(),
            "untracked": lambda s: (s / "odd name\nnewline.txt").write_text("x"),
            "ignored": lambda s: (
                (s / "build").mkdir(),
                (s / "build" / "artifact.o").write_text("x"),
            ),
        }
        for name, dirty in cases.items():
            with self.subTest(kind=name):
                source, manifest = make_repo(self)
                dirty(source)
                report = verify.verify_source(manifest, str(source))
                self.assertEqual(report["status"], "failed")
                self.assertEqual(report["checks"][-1]["name"], "clean_checkout")
                self.assertEqual(report["checks"][-1]["status"], "failed")

    def test_same_length_edit_with_restored_mtime_is_detected(self):
        source, manifest = make_repo(self)
        target = source / "main.txt"
        stat = target.stat()
        original = target.read_bytes()
        replacement = b"beta  content\n"
        self.assertEqual(len(replacement), len(original))
        target.write_bytes(replacement)
        os.utime(target, ns=(stat.st_atime_ns, stat.st_mtime_ns))
        report = verify.verify_source(manifest, str(source))
        self.assertEqual(report["status"], "failed")
        self.assertEqual(report["checks"][-1]["name"], "clean_checkout")
        self.assertEqual(report["checks"][-1]["status"], "failed")

    def test_relaxed_git_stat_settings_cannot_hide_same_size_edit(self):
        source, manifest = make_repo(self)
        target = source / "main.txt"
        before = target.stat()
        os.utime(target, ns=(before.st_atime_ns, before.st_mtime_ns - 2_000_000_000))
        git(source, "update-index", "--refresh")
        cached = target.stat()
        target.write_bytes(b"beta  content\n")
        os.utime(target, ns=(cached.st_atime_ns, cached.st_mtime_ns))
        run = subprocess.run

        def relaxed(argv, **kwargs):
            return run(
                [
                    argv[0],
                    "-c",
                    "core.trustctime=false",
                    "-c",
                    "core.checkStat=minimal",
                    *argv[1:],
                ],
                **kwargs,
            )

        with mock.patch("subprocess.run", side_effect=relaxed):
            report = verify.verify_source(manifest, str(source))
        self.assertEqual(report["status"], "failed")
        self.assertEqual(report["checks"][-1]["name"], "clean_checkout")

    def test_masked_index_entry_fails_checkout_features(self):
        for flag in ("--assume-unchanged", "--skip-worktree"):
            with self.subTest(flag=flag):
                source, manifest = make_repo(self)
                git(source, "update-index", flag, "main.txt")
                (source / "main.txt").write_text("masked change\n")
                report = verify.verify_source(manifest, str(source))
                self.assertEqual(report["status"], "failed")
                self.assertEqual(
                    [(check["name"], check["status"]) for check in report["checks"]],
                    [
                        ("worktree_root", "passed"),
                        ("checkout_features", "failed"),
                    ],
                )

    def test_gitlink_submodule_fails_checkout_features(self):
        source, manifest = make_repo(self)
        head = manifest["source"]["commit"]
        git(
            source,
            "update-index",
            "--add",
            "--cacheinfo",
            f"160000,{head},vendor",
        )
        report = verify.verify_source(manifest, str(source))
        self.assertEqual(report["status"], "failed")
        self.assertEqual(report["checks"][-1]["name"], "checkout_features")

    def test_nonrepo_bare_and_subdirectory_fail_worktree_root(self):
        source, manifest = make_repo(self)
        plain = source.parent / "plain dir"
        plain.mkdir()
        bare = source.parent / "bare.git"
        git(source.parent, "init", "--bare", "--template=", str(bare))
        subdir = source / "docs"
        subdir.mkdir()
        for name, path in (("nonrepo", plain), ("bare", bare), ("subdir", subdir)):
            with self.subTest(kind=name):
                report = verify.verify_source(manifest, str(path))
                self.assertEqual(report["status"], "failed")
                self.assertEqual(len(report["checks"]), 1)
                self.assertEqual(report["checks"][0]["name"], "worktree_root")
                self.assertEqual(report["checks"][0]["status"], "failed")

    def test_invalid_inputs_raise_before_spawning_git(self):
        source, manifest = make_repo(self)
        bad_dirs = (
            "relative/path",
            str(source.parent / "does not exist"),
            str(source / "main.txt"),
        )
        with mock.patch("subprocess.run") as spawn:
            for bad_dir in bad_dirs:
                with self.subTest(source_dir=bad_dir), self.assertRaises(ValueError):
                    verify.verify_source(manifest, bad_dir)
            with self.assertRaises((ValueError, TypeError)):
                verify.verify_source({"kind": "bad"}, str(source))
        spawn.assert_not_called()

    def test_git_runtime_failures_report_controlled_diagnostics(self):
        source, manifest = make_repo(self)
        cases = (
            (
                FileNotFoundError("git vanished"),
                "Git is unavailable or could not run",
            ),
            (PermissionError("denied"), "Git is unavailable or could not run"),
            (
                subprocess.TimeoutExpired("git", 10),
                "Git inspection timed out",
            ),
        )
        for exc, detail in cases:
            with self.subTest(detail=detail):
                with mock.patch("subprocess.run", side_effect=exc):
                    report = verify.verify_source(manifest, str(source))
                self.assertEqual(report["status"], "failed")
                self.assertEqual(len(report["checks"]), 1)
                self.assertEqual(report["checks"][0]["name"], "worktree_root")
                self.assertEqual(report["checks"][0]["status"], "failed")
                self.assertEqual(report["checks"][0]["detail"], detail)
                self.assertNotIn(str(exc), json.dumps(report))

    def test_git_nonzero_exit_reports_fixed_detail(self):
        source, manifest = make_repo(self)
        completed = subprocess.CompletedProcess(
            ["git"], 128, stdout="", stderr="raw leaked stderr"
        )
        with mock.patch("subprocess.run", return_value=completed):
            report = verify.verify_source(manifest, str(source))
        self.assertEqual(report["status"], "failed")
        self.assertEqual(
            report["checks"][0]["detail"], "git rev-parse failed (exit 128)"
        )
        self.assertNotIn("leaked stderr", json.dumps(report))

    def test_configured_features_fail_before_status_is_read(self):
        for key in UNSUPPORTED_CONFIG:
            with self.subTest(key=key):
                source, manifest = make_repo(self)
                calls = []

                def fake_git(src, *args, key=key, calls=calls, codes=(0,)):
                    calls.append(args)
                    if len(calls) == 1:
                        return f"{src}\n"
                    return f"{key}\0"

                with mock.patch.object(verify, "_git", side_effect=fake_git) as stub:
                    report = verify.verify_source(manifest, str(source))
                self.assertEqual(stub.call_count, 2)
                self.assertEqual(report["status"], "failed")
                self.assertEqual(report["checks"][-1]["name"], "checkout_features")
                self.assertEqual(report["checks"][-1]["status"], "failed")
                config_args = calls[1]
                self.assertEqual(config_args[0], "config")
                self.assertIn("--includes", config_args)
                self.assertIn("--name-only", config_args)
                self.assertIn("--null", config_args)
                self.assertIn("--get-regexp", config_args)
                self.assertNotIn("--get", config_args)
                self.assertNotIn("--get-all", config_args)
                self.assertIn("partialclone", config_args[-1])
                self.assertIn("sparsecheckout", config_args[-1])
                self.assertEqual(stub.call_args_list[1].kwargs["codes"], (0, 1))

    def test_git_invocation_is_isolated_argv_only_and_read_only(self):
        source, manifest = make_repo(self)
        poisoned = {
            "GIT_DIR": str(source.parent / "elsewhere.git"),
            "GIT_WORK_TREE": str(source.parent),
            "GIT_INDEX_FILE": str(source.parent / "fake-index"),
            "GIT_CONFIG_COUNT": "1",
            "GIT_CONFIG_KEY_0": "core.bare",
            "GIT_CONFIG_VALUE_0": "true",
        }
        with (
            mock.patch.dict(os.environ, poisoned),
            mock.patch("subprocess.run", wraps=subprocess.run) as spawn,
        ):
            report = verify.verify_source(manifest, str(source))
        self.assertEqual(report["status"], "verified")
        self.assertTrue(spawn.call_args_list)
        subcommands = {"rev-parse", "config", "ls-files", "ls-tree", "status"}
        allowed_env = {
            "GIT_CONFIG_NOSYSTEM",
            "GIT_CONFIG_GLOBAL",
            "GIT_ATTR_NOSYSTEM",
            "GIT_NO_LAZY_FETCH",
            "GIT_TERMINAL_PROMPT",
        }
        for call in spawn.call_args_list:
            argv = call.args[0]
            kwargs = call.kwargs
            self.assertEqual(argv[0], "git")
            self.assertIn("--no-optional-locks", argv)
            self.assertIn("--no-replace-objects", argv)
            self.assertIn("core.fsmonitor=false", argv)
            self.assertIn("core.untrackedCache=false", argv)
            self.assertIn("core.trustctime=true", argv)
            self.assertIn("core.checkStat=default", argv)
            self.assertIn("core.ignoreStat=false", argv)
            self.assertTrue(any(arg.startswith("core.hooksPath=") for arg in argv))
            self.assertTrue(any(arg.startswith("core.attributesFile=") for arg in argv))
            subcommand = argv[argv.index("-C") + 2]
            self.assertIn(subcommand, subcommands)
            self.assertNotIn("-w", argv)
            self.assertEqual(kwargs["stdin"], subprocess.DEVNULL)
            self.assertEqual(kwargs["stderr"], subprocess.DEVNULL)
            self.assertIs(kwargs["text"], False)
            self.assertFalse(kwargs.get("shell", False))
            self.assertEqual(kwargs["timeout"], 10)
            env = kwargs["env"]
            for key in poisoned:
                self.assertNotIn(key, env)
            for key in env:
                if key.startswith("GIT_"):
                    self.assertIn(key, allowed_env)
            self.assertEqual(env["GIT_CONFIG_NOSYSTEM"], "1")
            self.assertEqual(env["GIT_CONFIG_GLOBAL"], os.devnull)
            self.assertEqual(env["GIT_NO_LAZY_FETCH"], "1")
            self.assertEqual(env["GIT_TERMINAL_PROMPT"], "0")

    def test_clean_tracked_symlink_is_checked_without_following_target(self):
        source, manifest = make_repo(self, channel="nightly", tag=None)
        link = source / "linked-model"
        link.symlink_to("missing-target.gguf")
        git(source, "add", "linked-model")
        git(source, "commit", "-m", "add symlink")
        manifest["source"]["commit"] = git(source, "rev-parse", "HEAD").strip()
        report = verify.verify_source(manifest, str(source))
        self.assertEqual(report["status"], "verified")
        self.assertFalse((source / "missing-target.gguf").exists())
        link.unlink()
        link.symlink_to("other-target.gguf")
        report = verify.verify_source(manifest, str(source))
        self.assertEqual(report["status"], "failed")
        self.assertEqual(report["checks"][-1]["name"], "clean_checkout")
        self.assertFalse((source / "missing-target.gguf").exists())

    def test_executable_mode_checked_even_when_git_ignores_filemode(self):
        source, manifest = make_repo(self)
        target = source / "main.txt"
        target.chmod(target.stat().st_mode | stat.S_IXUSR)
        run = subprocess.run

        def filemode_off(argv, **kwargs):
            return run([argv[0], "-c", "core.filemode=false", *argv[1:]], **kwargs)

        with mock.patch("subprocess.run", side_effect=filemode_off):
            report = verify.verify_source(manifest, str(source))
        self.assertEqual(report["status"], "failed")
        self.assertEqual(report["checks"][-1]["name"], "clean_checkout")
        self.assertIn("executable mode", report["checks"][-1]["detail"])

    def test_non_utf8_tracked_filename_round_trips(self):
        source, manifest = make_repo(self, channel="nightly", tag=None)
        raw_name = os.fsdecode(b"raw-\xff.txt")
        (source / raw_name).write_bytes(b"ordinary bytes\n")
        git(source, "add", "-A")
        git(source, "commit", "-m", "add raw name")
        manifest["source"]["commit"] = git(source, "rev-parse", "HEAD").strip()
        report = verify.verify_source(manifest, str(source))
        self.assertEqual(report["status"], "verified")
        (source / raw_name).write_bytes(b"altered  bytes\n")
        report = verify.verify_source(manifest, str(source))
        self.assertEqual(report["status"], "failed")
        self.assertEqual(report["checks"][-1]["name"], "clean_checkout")

    def test_check_tree_rejects_special_files_before_reading(self):
        source, manifest = make_repo(self)
        tree = verify._git(
            source,
            "ls-tree",
            "-r",
            "-z",
            "--full-tree",
            manifest["source"]["commit"],
        )
        target = source / "main.txt"
        target.unlink()
        os.mkfifo(target)
        with self.assertRaises(verify.VerificationError) as ctx:
            verify._check_tree(source, tree)
        self.assertIn("type differs", str(ctx.exception))

    def test_check_tree_compares_raw_bytes_not_normalized_content(self):
        source, manifest = make_repo(self)
        tree = verify._git(
            source,
            "ls-tree",
            "-r",
            "-z",
            "--full-tree",
            manifest["source"]["commit"],
        )
        (source / "main.txt").write_bytes(b"alpha content\r\n")
        with self.assertRaises(verify.VerificationError) as ctx:
            verify._check_tree(source, tree)
        self.assertIn("content differs", str(ctx.exception))

    def test_verification_does_not_mutate_checkout(self):
        source, manifest = make_repo(self)
        clean = tree_snapshot(source)
        report = verify.verify_source(manifest, str(source))
        self.assertEqual(report["status"], "verified")
        self.assertEqual(tree_snapshot(source), clean)
        (source / "main.txt").write_text("dirtied content\n")
        dirty = tree_snapshot(source)
        report = verify.verify_source(manifest, str(source))
        self.assertEqual(report["status"], "failed")
        self.assertEqual(tree_snapshot(source), dirty)
        self.assertFalse((source / ".git" / "index.lock").exists())


if __name__ == "__main__":
    unittest.main()
