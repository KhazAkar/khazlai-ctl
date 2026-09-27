import copy
import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from test_verify_source import make_repo

from khazlai_ctl import cli

SOURCE = "https://github.com/ggml-org/llama.cpp"

TOML_RELEASE = f'''
schema_version = 1
kind = "llama_cpp_hip_build"
channel = "release"
[source]
repository = "{SOURCE}"
tag = "v0.5.0"
commit = "{{commit}}"
[cmake]
GGML_HIP = "ON"
GGML_VULKAN = "OFF"
GGML_HIP_NO_VMM = "ON"
GPU_TARGETS = "gfx1102;gfx1103"
LLAMA_BUILD_SERVER = "ON"
'''

TOML_NIGHTLY = f'''
schema_version = 1
kind = "llama_cpp_hip_build"
channel = "nightly"
[source]
repository = "{SOURCE}"
commit = "{{commit}}"
[cmake]
GGML_HIP = "ON"
GGML_VULKAN = "OFF"
GGML_HIP_NO_VMM = "ON"
GPU_TARGETS = "gfx1102;gfx1103"
LLAMA_BUILD_SERVER = "ON"
'''


class VerifySourceCliTests(unittest.TestCase):
    def test_json_and_plain_verified_checkout(self):
        source, manifest = make_repo(self)
        with tempfile.TemporaryDirectory() as tmp:
            profile = Path(tmp) / "profile.json"
            profile.write_text(json.dumps(manifest))
            out = io.StringIO()
            with redirect_stdout(out):
                rc = cli.main(
                    [
                        "verify-source",
                        "--profile",
                        str(profile),
                        "--source-dir",
                        str(source),
                        "--json",
                    ]
                )
            self.assertEqual(rc, 0)
            report = json.loads(out.getvalue())
            self.assertEqual(report["status"], "verified")
            self.assertEqual(report["operation"], "verify_source")
            self.assertFalse(report["promotes"])
            out = io.StringIO()
            with redirect_stdout(out):
                rc = cli.main(
                    [
                        "verify-source",
                        "--profile",
                        str(profile),
                        "--source-dir",
                        str(source),
                    ]
                )
            self.assertEqual(rc, 0)
            text = out.getvalue()
            self.assertIn("Source checkout: verified", text)
            self.assertIn("worktree_root: passed", text)
            self.assertIn("clean_checkout: passed", text)
            self.assertIn("Not verified: local checkout inspection only", text)
            self.assertIn(
                "Support status: not evaluated; no build or promotion performed",
                text,
            )

    def test_failed_inspection_exits_one(self):
        source, manifest = make_repo(self)
        manifest["source"]["commit"] = "1" * 40
        with tempfile.TemporaryDirectory() as tmp:
            profile = Path(tmp) / "profile.json"
            profile.write_text(json.dumps(manifest))
            argv = [
                "verify-source",
                "--profile",
                str(profile),
                "--source-dir",
                str(source),
            ]
            out = io.StringIO()
            with redirect_stdout(out):
                rc = cli.main(argv)
            self.assertEqual(rc, 1)
            text = out.getvalue()
            self.assertIn("Source checkout: failed", text)
            self.assertIn("head_commit: failed", text)
            out = io.StringIO()
            with redirect_stdout(out):
                rc = cli.main([*argv, "--json"])
            self.assertEqual(rc, 1)
            report = json.loads(out.getvalue())
            self.assertEqual(report["status"], "failed")
            self.assertFalse(report["promotes"])
            self.assertEqual(report["checks"][-1]["name"], "head_commit")
            self.assertEqual(report["checks"][-1]["status"], "failed")
            self.assertEqual(
                report["checks"][-1]["detail"],
                "HEAD does not match the pinned commit",
            )

    def test_invalid_input_exits_two_to_stderr(self):
        source, manifest = make_repo(self)
        with tempfile.TemporaryDirectory() as tmp:
            good = Path(tmp) / "profile.json"
            good.write_text(json.dumps(manifest))
            malformed = Path(tmp) / "bad.json"
            malformed.write_text('{"kind": "wrong"}')
            weird = Path(tmp) / "profile.txt"
            weird.write_text(json.dumps(manifest))
            cases = (
                (str(good), "relative/path"),
                (str(good), str(source.parent / "missing")),
                (str(good), str(source / "main.txt")),
                (str(malformed), str(source)),
                (str(weird), str(source)),
            )
            for profile_path, source_dir in cases:
                with self.subTest(profile=profile_path, source_dir=source_dir):
                    err = io.StringIO()
                    with redirect_stderr(err):
                        rc = cli.main(
                            [
                                "verify-source",
                                "--profile",
                                profile_path,
                                "--source-dir",
                                source_dir,
                            ]
                        )
                    self.assertEqual(rc, 2)
                    self.assertIn("invalid verification input", err.getvalue())

    def test_toml_release_and_nightly_profiles_verify(self):
        source, manifest = make_repo(self)
        commit = manifest["source"]["commit"]
        with tempfile.TemporaryDirectory() as tmp:
            for name, text, channel in (
                ("release", TOML_RELEASE.format(commit=commit), "release"),
                ("nightly", TOML_NIGHTLY.format(commit=commit), "nightly"),
            ):
                with self.subTest(profile=name):
                    toml_profile = Path(tmp) / f"{name}.toml"
                    toml_profile.write_text(text)
                    json_manifest = copy.deepcopy(manifest)
                    json_manifest["channel"] = channel
                    json_manifest["source"]["tag"] = (
                        "v0.5.0" if channel == "release" else None
                    )
                    json_profile = Path(tmp) / f"{name}.json"
                    json_profile.write_text(json.dumps(json_manifest))
                    reports = []
                    for profile in (toml_profile, json_profile):
                        out = io.StringIO()
                        with redirect_stdout(out):
                            rc = cli.main(
                                [
                                    "verify-source",
                                    "--profile",
                                    str(profile),
                                    "--source-dir",
                                    str(source),
                                    "--json",
                                ]
                            )
                        self.assertEqual(rc, 0)
                        reports.append(json.loads(out.getvalue()))
                    self.assertEqual(reports[0], reports[1])
                    self.assertEqual(reports[0]["status"], "verified")
                    if channel == "nightly":
                        self.assertIsNone(reports[0]["observed"]["tag_commit"])
                        self.assertEqual(reports[0]["checks"][3]["status"], "skipped")

    def test_plain_output_formats_mixed_check_statuses(self):
        report = {
            "schema_version": 1,
            "operation": "verify_source",
            "channel": "release",
            "source": {"repository": "r", "tag": "v0.5.0", "commit": "c"},
            "source_dir": "/x",
            "observed": {"root": None, "commit": None, "tag_commit": None},
            "checks": [
                {
                    "name": "worktree_root",
                    "status": "passed",
                    "detail": "roots match",
                },
                {
                    "name": "checkout_features",
                    "status": "failed",
                    "detail": "bad feature",
                },
                {
                    "name": "release_tag",
                    "status": "skipped",
                    "detail": "no tag needed",
                },
            ],
            "status": "failed",
            "promotes": False,
            "limitations": ["local only"],
        }
        with tempfile.TemporaryDirectory() as tmp:
            profile = Path(tmp) / "profile.json"
            profile.write_text(json.dumps({"unused": True}))
            out = io.StringIO()
            with (
                mock.patch("khazlai_ctl.verify.verify_source", return_value=report),
                redirect_stdout(out),
            ):
                rc = cli.main(
                    [
                        "verify-source",
                        "--profile",
                        str(profile),
                        "--source-dir",
                        "/x",
                    ]
                )
            self.assertEqual(rc, 1)
            text = out.getvalue()
            self.assertIn("worktree_root: passed - roots match", text)
            self.assertIn("checkout_features: failed - bad feature", text)
            self.assertIn("release_tag: skipped - no tag needed", text)
            self.assertIn("Not verified: local only", text)


if __name__ == "__main__":
    unittest.main()
