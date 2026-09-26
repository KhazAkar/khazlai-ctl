import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from khazlai_ctl import cli, plan

COMMIT = "7fe450e19305b828c199d602c23a8337aaa1f03b"
SOURCE = "https://github.com/ggml-org/llama.cpp"


def fixture(channel="release"):
    return {
        "schema_version": 1,
        "kind": "llama_cpp_hip_build",
        "channel": channel,
        "source": {
            "repository": SOURCE,
            "tag": "v0.5.0" if channel == "release" else None,
            "commit": COMMIT,
        },
        "cmake": {
            "GGML_HIP": "ON",
            "GGML_VULKAN": "OFF",
            "GGML_HIP_NO_VMM": "ON",
            "GPU_TARGETS": "gfx1102;gfx1103",
            "LLAMA_BUILD_SERVER": "ON",
        },
        "reference_build": None,
    }


class PlanTests(unittest.TestCase):
    def test_release_plan_is_argv_not_a_shell_command(self):
        result = plan.build_plan(fixture(), "/scratch/src", "/scratch/build")
        self.assertEqual(
            result,
            {
                "schema_version": 1,
                "operation": "configure_and_build",
                "channel": "release",
                "source": fixture()["source"],
                "preconditions": [
                    "source checkout must be clean and at the pinned commit",
                    "toolchain, GPU compatibility, and output hashes are not verified",
                ],
                "commands": [
                    {
                        "cwd": "/scratch/src",
                        "argv": [
                            "cmake",
                            "-S",
                            "/scratch/src",
                            "-B",
                            "/scratch/build",
                            "-DGGML_HIP=ON",
                            "-DGGML_HIP_NO_VMM=ON",
                            "-DGGML_VULKAN=OFF",
                            "-DGPU_TARGETS=gfx1102;gfx1103",
                            "-DLLAMA_BUILD_SERVER=ON",
                        ],
                    },
                    {
                        "cwd": "/scratch/src",
                        "argv": [
                            "cmake",
                            "--build",
                            "/scratch/build",
                            "--target",
                            "llama-server",
                            "llama-bench",
                        ],
                    },
                ],
                "reference_build": None,
                "status": "unverified",
                "promotes": False,
            },
        )

    def test_nightly_requires_pinned_commit_and_no_tag(self):
        result = plan.build_plan(fixture("nightly"), "/a", "/b")
        self.assertEqual(result["channel"], "nightly")
        nightly = fixture("nightly")
        nightly["source"]["tag"] = "latest"
        with self.assertRaises(ValueError):
            plan.build_plan(nightly, "/a", "/b")
        nightly = fixture("nightly")
        nightly["source"]["commit"] = "nightly"
        with self.assertRaises(ValueError):
            plan.build_plan(nightly, "/a", "/b")

    def test_rejects_unsupported_or_unsafe_manifest(self):
        for change in (
            ("schema_version", True),
            ("schema_version", 2),
            ("kind", "unknown"),
            ("channel", "latest"),
        ):
            with self.subTest(change=change):
                payload = fixture()
                payload[change[0]] = change[1]
                with self.assertRaises(ValueError):
                    plan.build_plan(payload, "/a", "/b")
        for key, value in (
            ("GGML_HIP", "OFF"),
            ("GGML_VULKAN", "ON"),
            ("GGML_HIP_NO_VMM", "OFF"),
            ("LLAMA_BUILD_SERVER", "OFF"),
            ("GPU_TARGETS", "gfx1102;--help"),
            ("INJECT;touch /tmp/file", "ON"),
        ):
            with self.subTest(flag=key):
                payload = fixture()
                payload["cmake"][key] = value
                with self.assertRaises(ValueError):
                    plan.build_plan(payload, "/a", "/b")
        payload = fixture()
        payload["source"]["repository"] = "https://example.com/fork"
        with self.assertRaises(ValueError):
            plan.build_plan(payload, "/a", "/b")

    def test_rejects_relative_or_same_paths_and_unknown_keys(self):
        with self.assertRaises(ValueError):
            plan.build_plan(fixture(), "relative", "/build")
        with self.assertRaises(ValueError):
            plan.build_plan(fixture(), "/a", "/a")
        payload = fixture()
        payload["source"]["surprise"] = "ignored-by-bad-validator"
        with self.assertRaises(ValueError):
            plan.build_plan(payload, "/a", "/b")

    def test_reference_hash_is_reported_not_used_as_build_verdict(self):
        payload = fixture()
        payload["reference_build"] = {
            "system": "Fedora 44, ROCm 7.1.1",
            "llama_server_sha256": "a" * 64,
            "llama_bench_sha256": "b" * 64,
        }
        result = plan.build_plan(payload, "/a", "/b")
        self.assertEqual(result["reference_build"], payload["reference_build"])
        self.assertEqual(result["status"], "unverified")

    def test_cli_reads_profile_without_running_build_commands(self):
        with tempfile.TemporaryDirectory() as tmp:
            profile = Path(tmp) / "profile.json"
            profile.write_text(json.dumps(fixture()))
            out = io.StringIO()
            with mock.patch("subprocess.run") as spawn, redirect_stdout(out):
                rc = cli.main(
                    [
                        "plan",
                        "--profile",
                        str(profile),
                        "--source-dir",
                        "/a",
                        "--build-dir",
                        "/b",
                        "--json",
                    ]
                )
            spawn.assert_not_called()
            self.assertEqual(rc, 0)
            self.assertEqual(json.loads(out.getvalue())["status"], "unverified")

    def test_toml_profile_matches_json_plan_without_running_commands(self):
        text = f'''
schema_version = 1
kind = "llama_cpp_hip_build"
channel = "release"
[source]
repository = "{SOURCE}"
tag = "v0.5.0"
commit = "{COMMIT}"
[cmake]
GGML_HIP = "ON"
GGML_VULKAN = "OFF"
GGML_HIP_NO_VMM = "ON"
GPU_TARGETS = "gfx1102;gfx1103"
LLAMA_BUILD_SERVER = "ON"
'''
        with tempfile.TemporaryDirectory() as tmp:
            profile = Path(tmp) / "ctl.toml"
            profile.write_text(text)
            out = io.StringIO()
            with mock.patch("subprocess.run") as spawn, redirect_stdout(out):
                rc = cli.main(
                    [
                        "plan",
                        "--profile",
                        str(profile),
                        "--source-dir",
                        "/a",
                        "--build-dir",
                        "/b",
                        "--json",
                    ]
                )
            spawn.assert_not_called()
            self.assertEqual(rc, 0)
            self.assertEqual(
                json.loads(out.getvalue()),
                plan.build_plan(fixture(), "/a", "/b"),
            )

    def test_toml_nightly_without_tag_has_explicit_null_pin(self):
        text = f'''
schema_version = 1
kind = "llama_cpp_hip_build"
channel = "nightly"
[source]
repository = "{SOURCE}"
commit = "{COMMIT}"
[cmake]
GGML_HIP = "ON"
GGML_VULKAN = "OFF"
GGML_HIP_NO_VMM = "ON"
GPU_TARGETS = "gfx1102;gfx1103"
LLAMA_BUILD_SERVER = "ON"
'''
        with tempfile.TemporaryDirectory() as tmp:
            profile = Path(tmp) / "nightly.toml"
            profile.write_text(text)
            out = io.StringIO()
            with redirect_stdout(out):
                rc = cli.main(
                    [
                        "plan",
                        "--profile",
                        str(profile),
                        "--source-dir",
                        "/a",
                        "--build-dir",
                        "/b",
                        "--json",
                    ]
                )
            self.assertEqual(rc, 0)
            self.assertEqual(
                json.loads(out.getvalue()),
                plan.build_plan(fixture("nightly"), "/a", "/b"),
            )

    def test_toml_unknown_extension_and_invalid_syntax_fail_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            for filename, text in (
                ("broken.toml", "schema_version = ["),
                ("profile.txt", json.dumps(fixture())),
            ):
                with self.subTest(filename=filename):
                    profile = Path(tmp) / filename
                    profile.write_text(text)
                    err = io.StringIO()
                    with redirect_stderr(err):
                        rc = cli.main(
                            [
                                "plan",
                                "--profile",
                                str(profile),
                                "--source-dir",
                                "/a",
                                "--build-dir",
                                "/b",
                            ]
                        )
                    self.assertEqual(rc, 2)
                    self.assertIn("invalid profile", err.getvalue())

    def test_plain_plan_never_renders_copyable_shell_commands(self):
        with tempfile.TemporaryDirectory() as tmp:
            profile = Path(tmp) / "profile.json"
            profile.write_text(json.dumps(fixture()))
            out = io.StringIO()
            with redirect_stdout(out):
                rc = cli.main(
                    [
                        "plan",
                        "--profile",
                        str(profile),
                        "--source-dir",
                        "/a",
                        "--build-dir",
                        "/b",
                    ]
                )
            self.assertEqual(rc, 0)
            self.assertIn('["cmake", "-S", "/a", "-B", "/b"', out.getvalue())
            self.assertIn('"-DGPU_TARGETS=gfx1102;gfx1103"', out.getvalue())
            self.assertIn("commands are not executed", out.getvalue())

    def test_cli_malformed_profile_fails_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            profile = Path(tmp) / "profile.json"
            for payload in (
                {"schema_version": 1, "kind": "bad"},
                {**fixture(), "cmake": []},
            ):
                with self.subTest(payload=payload):
                    profile.write_text(json.dumps(payload))
                    err = io.StringIO()
                    with redirect_stderr(err):
                        rc = cli.main(
                            [
                                "plan",
                                "--profile",
                                str(profile),
                                "--source-dir",
                                "/a",
                                "--build-dir",
                                "/b",
                            ]
                        )
                    self.assertNotEqual(rc, 0)
                    self.assertIn("invalid", err.getvalue().lower())


if __name__ == "__main__":
    unittest.main()
