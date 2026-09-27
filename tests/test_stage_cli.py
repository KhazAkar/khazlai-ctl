import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from test_artifacts_cli import toml_document
from test_verify_source import make_repo

from khazlai_ctl import cli


def canned_report(status="planned", stage_dir="/tmp/stage"):
    return {
        "schema_version": 1,
        "operation": "stage_build",
        "source_dir": "/tmp/source",
        "stage_dir": stage_dir,
        "status": status,
        "execute": False,
        "stage_created": False,
        "jobs": 1,
        "timeout_seconds": 3600,
        "source_verification": {"status": "verified"},
        "snapshot_verified": False,
        "artifact_verification": None,
        "observed_outputs": [],
        "commands": [
            {
                "name": "configure",
                "argv": ["/usr/bin/bwrap", "--", "/usr/bin/cmake"],
                "log_path": f"{stage_dir}/logs/configure.log",
                "returncode": None,
            }
        ],
        "errors": [],
        "runtime_verified": False,
        "promotes": False,
        "limitations": [
            "build isolation is not a VM or CPU/RAM resource quota; the host toolchain is not pinned"
        ],
    }


def stage_argv(profile_path, source_dir, stage_dir):
    return [
        "stage-build",
        "--profile",
        str(profile_path),
        "--source-dir",
        str(source_dir),
        "--stage-dir",
        str(stage_dir),
    ]


class StageBuildCliTests(unittest.TestCase):
    def test_preview_plain_and_json(self):
        source, manifest = make_repo(self, channel="nightly", tag=None)
        with tempfile.TemporaryDirectory() as tmp:
            profile_path = Path(tmp) / "p.json"
            profile_path.write_text(json.dumps(manifest))
            argv = stage_argv(profile_path, str(source), f"{tmp}/new stage")
            with mock.patch(
                "khazlai_ctl.stage.stage_build",
                return_value=canned_report(),
            ) as build:
                out = io.StringIO()
                with redirect_stdout(out):
                    rc = cli.main([*argv, "--json"])
            self.assertEqual(rc, 0)
            report = json.loads(out.getvalue())
            self.assertEqual(report["status"], "planned")
            self.assertEqual(report["operation"], "stage_build")
            build.assert_called_once()
            kwargs = build.call_args.kwargs
            self.assertFalse(kwargs["execute"])
            self.assertEqual(kwargs["jobs"], 1)
            self.assertEqual(kwargs["timeout"], 3600)
            self.assertIsNone(kwargs["artifact_manifest"])
            with mock.patch(
                "khazlai_ctl.stage.stage_build",
                return_value=canned_report(),
            ):
                out = io.StringIO()
                with redirect_stdout(out):
                    rc = cli.main(argv)
            self.assertEqual(rc, 0)
            text = out.getvalue()
            self.assertIn("Stage: planned (preview)", text)
            self.assertIn("Source: verified", text)
            self.assertIn("configure", text)
            self.assertIn("No runtime validation or promotion performed", text)

    def test_invalid_input_exits_two_to_stderr(self):
        with tempfile.TemporaryDirectory() as tmp:
            bad = Path(tmp) / "bad.json"
            bad.write_text(json.dumps({"kind": "x"}))
            source, _ignored = make_repo(self, channel="nightly", tag=None)
            argv = stage_argv(bad, str(source), f"{tmp}/s")
            err = io.StringIO()
            with redirect_stderr(err):
                rc = cli.main(argv)
            self.assertEqual(rc, 2)
            self.assertIn("invalid staging input", err.getvalue())
            good = Path(tmp) / "good.json"
            good.write_text(json.dumps(_ignored))
            with mock.patch(
                "khazlai_ctl.stage.stage_build",
                side_effect=ValueError("stage dir must not exist"),
            ):
                err = io.StringIO()
                with redirect_stderr(err):
                    rc = cli.main(stage_argv(good, str(source), f"{tmp}/s"))
            self.assertEqual(rc, 2)
            self.assertIn("must not exist", err.getvalue())

    def test_status_exit_codes(self):
        source, rc_manifest = make_repo(self, channel="nightly", tag=None)
        with tempfile.TemporaryDirectory() as tmp:
            profile_path = Path(tmp) / "p.json"
            profile_path.write_text(json.dumps(rc_manifest))
            argv = stage_argv(profile_path, str(source), f"{tmp}/s")
            for status, expected in (
                ("planned", 0),
                ("built_unverified", 0),
                ("staged_verified", 0),
                ("blocked", 1),
                ("failed", 1),
                ("timed_out", 1),
                ("interrupted", 130),
            ):
                with self.subTest(status=status):
                    with mock.patch(
                        "khazlai_ctl.stage.stage_build",
                        return_value=canned_report(status),
                    ):
                        out = io.StringIO()
                        with redirect_stdout(out):
                            rc = cli.main(argv)
                    self.assertEqual(rc, expected)
            with mock.patch(
                "khazlai_ctl.stage.stage_build",
                side_effect=KeyboardInterrupt,
            ):
                err = io.StringIO()
                with redirect_stderr(err):
                    rc = cli.main(argv)
            self.assertEqual(rc, 130)

    def test_toml_profile_and_artifact_manifest_wiring(self):
        source, manifest = make_repo(self, channel="nightly", tag=None)
        with tempfile.TemporaryDirectory() as tmp:
            profile_path = Path(tmp) / "p.toml"
            lines = [
                "schema_version = 1",
                'kind = "llama_cpp_hip_build"',
                'channel = "nightly"',
                "[source]",
                f'repository = "{manifest["source"]["repository"]}"',
                f'commit = "{manifest["source"]["commit"]}"',
                "[cmake]",
            ]
            for key, value in manifest["cmake"].items():
                lines.append(f"{key} = {json.dumps(value)}")
            profile_path.write_text("\n".join(lines) + "\n")
            artifact = {
                "schema_version": 1,
                "kind": "elf_artifact_set",
                "entrypoints": ["/x/build/bin/llama-server"],
                "library_path": [],
                "files": [
                    {
                        "path": "/x/build/bin/llama-server",
                        "sha256": "a" * 64,
                    }
                ],
            }
            artifact_path = Path(tmp) / "a.json"
            artifact_path.write_text(json.dumps(artifact))
            captured = {}

            def spy(manifest_arg, source, target, **kwargs):
                captured["profile"] = manifest_arg
                captured.update(kwargs)
                return canned_report("planned")

            with mock.patch("khazlai_ctl.stage.stage_build", side_effect=spy):
                out = io.StringIO()
                with redirect_stdout(out):
                    rc = cli.main(
                        [
                            "stage-build",
                            "--profile",
                            str(profile_path),
                            "--source-dir",
                            str(source),
                            "--stage-dir",
                            f"{tmp}/s",
                            "--artifact-manifest",
                            str(artifact_path),
                            "--jobs",
                            "8",
                            "--timeout",
                            "60",
                            "--execute",
                            "--json",
                        ]
                    )
            self.assertEqual(rc, 0)
            self.assertEqual(captured["artifact_manifest"], artifact)
            self.assertEqual(captured["jobs"], 8)
            self.assertEqual(captured["timeout"], 60)
            self.assertTrue(captured["execute"])
            self.assertIn("reference_build", captured["profile"])
            self.assertIsNone(captured["profile"]["reference_build"])

    def test_execute_interrupted_prints_report_and_exits_130(self):
        source, manifest = make_repo(self, channel="nightly", tag=None)
        with tempfile.TemporaryDirectory() as tmp:
            profile_path = Path(tmp) / "p.json"
            profile_path.write_text(json.dumps(manifest))
            stage_dir = f"{tmp}/s"
            with mock.patch(
                "khazlai_ctl.stage.run_build_command",
                side_effect=KeyboardInterrupt,
            ) as run:
                out = io.StringIO()
                with redirect_stdout(out):
                    rc = cli.main(
                        [
                            "stage-build",
                            "--profile",
                            str(profile_path),
                            "--source-dir",
                            str(source),
                            "--stage-dir",
                            stage_dir,
                            "--execute",
                            "--json",
                        ]
                    )
            self.assertEqual(rc, 130)
            self.assertEqual(run.call_count, 1)
            report = json.loads(out.getvalue())
            self.assertEqual(report["status"], "interrupted")
            self.assertIsNone(report["artifact_verification"])
            persisted = json.loads((Path(stage_dir) / "report.json").read_text())
            self.assertEqual(persisted, report)

    def test_preview_profile_and_artifact_format_parity(self):
        source, manifest = make_repo(self, channel="nightly", tag=None)
        with tempfile.TemporaryDirectory() as tmp:
            stage_dir = f"{tmp}/s"
            json_profile = Path(tmp) / "p.json"
            json_profile.write_text(json.dumps(manifest))
            lines = [
                "schema_version = 1",
                'kind = "llama_cpp_hip_build"',
                'channel = "nightly"',
                "[source]",
                f'repository = "{manifest["source"]["repository"]}"',
                f'commit = "{manifest["source"]["commit"]}"',
                "[cmake]",
            ]
            for key, value in manifest["cmake"].items():
                lines.append(f"{key} = {json.dumps(value)}")
            toml_profile = Path(tmp) / "p.toml"
            toml_profile.write_text("\n".join(lines) + "\n")
            expected = {
                "schema_version": 1,
                "kind": "elf_artifact_set",
                "entrypoints": [
                    f"{stage_dir}/build/bin/{name}"
                    for name in ("llama-server", "llama-bench")
                ],
                "library_path": [],
                "files": [
                    {
                        "path": f"{stage_dir}/build/bin/{name}",
                        "sha256": "a" * 64,
                    }
                    for name in ("llama-server", "llama-bench")
                ],
            }
            art_json = Path(tmp) / "a.json"
            art_json.write_text(json.dumps(expected))
            art_toml = Path(tmp) / "a.toml"
            art_toml.write_text(toml_document(expected))
            reports = []
            for profile_path, artifact_path in (
                (json_profile, art_json),
                (toml_profile, art_toml),
            ):
                with mock.patch("khazlai_ctl.stage.run_build_command") as run:
                    out = io.StringIO()
                    with redirect_stdout(out):
                        rc = cli.main(
                            [
                                "stage-build",
                                "--profile",
                                str(profile_path),
                                "--source-dir",
                                str(source),
                                "--stage-dir",
                                stage_dir,
                                "--artifact-manifest",
                                str(artifact_path),
                                "--json",
                            ]
                        )
                self.assertEqual(rc, 0)
                run.assert_not_called()
                reports.append(json.loads(out.getvalue()))
            self.assertEqual(reports[0], reports[1])
            self.assertEqual(reports[0]["status"], "planned")
            self.assertFalse((Path(stage_dir)).exists())


if __name__ == "__main__":
    unittest.main()
