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
from test_startup import stage_fixture

from khazlai_ctl import cli


def canned_report(status="planned", stage_dir="/tmp/stage"):
    return {
        "schema_version": 1,
        "operation": "check_startup",
        "stage_dir": stage_dir,
        "execute": False,
        "timeout_seconds": 30,
        "status": status,
        "artifact_verification": None,
        "commands": [
            {
                "name": "llama-server",
                "argv": ["/usr/bin/bwrap", "--", "/x", "--version"],
                "returncode": 0 if status == "startup_passed" else None,
                "output": "fixture \x1b output\n",
                "output_limit_bytes": 65536,
            }
        ],
        "errors": [],
        "startup_verified": status == "startup_passed",
        "runtime_verified": False,
        "promotes": False,
        "limitations": [],
    }


def startup_argv(manifest_path, stage_dir):
    return [
        "check-startup",
        "--manifest",
        str(manifest_path),
        "--stage-dir",
        str(stage_dir),
    ]


class CheckStartupCliTests(unittest.TestCase):
    def test_preview_plain_and_json(self):
        with tempfile.TemporaryDirectory() as tmp:
            manifest_path = Path(tmp) / "a.json"
            manifest_path.write_text(json.dumps({"schema_version": 1}))
            argv = startup_argv(manifest_path, f"{tmp}/s")
            with mock.patch(
                "khazlai_ctl.startup.check_startup",
                return_value=canned_report(),
            ):
                out = io.StringIO()
                with redirect_stdout(out):
                    rc = cli.main([*argv, "--json"])
            self.assertEqual(rc, 0)
            report = json.loads(out.getvalue())
            self.assertEqual(report["status"], "planned")
            self.assertEqual(report["operation"], "check_startup")
            with mock.patch(
                "khazlai_ctl.startup.check_startup",
                return_value=canned_report("startup_passed"),
            ):
                out = io.StringIO()
                with redirect_stdout(out):
                    rc = cli.main(argv)
            self.assertEqual(rc, 0)
            text = out.getvalue()
            self.assertIn("startup_passed", text)
            self.assertIn("llama-server: rc=0", text)
            self.assertIn("\\u001b", text)
            self.assertNotIn("\x1b", text)
            self.assertIn("No runtime validation or promotion performed", text)

    def test_invalid_input_exits_two(self):
        with tempfile.TemporaryDirectory() as tmp:
            bad = Path(tmp) / "bad.json"
            bad.write_text("{not json")
            err = io.StringIO()
            with redirect_stderr(err):
                rc = cli.main(startup_argv(bad, f"{tmp}/s"))
            self.assertEqual(rc, 2)
            self.assertIn("invalid startup input", err.getvalue())
            good = Path(tmp) / "good.json"
            good.write_text(json.dumps({"schema_version": 1}))
            with mock.patch(
                "khazlai_ctl.startup.check_startup",
                side_effect=ValueError("stage dir must not exist"),
            ):
                err = io.StringIO()
                with redirect_stderr(err):
                    rc = cli.main(startup_argv(good, f"{tmp}/s"))
            self.assertEqual(rc, 2)
            self.assertIn("must not exist", err.getvalue())

    def test_status_exit_codes(self):
        with tempfile.TemporaryDirectory() as tmp:
            manifest_path = Path(tmp) / "a.json"
            manifest_path.write_text(json.dumps({"schema_version": 1}))
            argv = startup_argv(manifest_path, f"{tmp}/s")
            for status, expected in (
                ("planned", 0),
                ("startup_passed", 0),
                ("blocked", 1),
                ("failed", 1),
                ("timed_out", 1),
                ("output_limited", 1),
                ("interrupted", 130),
            ):
                with self.subTest(status=status):
                    with mock.patch(
                        "khazlai_ctl.startup.check_startup",
                        return_value=canned_report(status),
                    ):
                        out = io.StringIO()
                        with redirect_stdout(out):
                            rc = cli.main([*argv, "--json"])
                    self.assertEqual(rc, expected)

    def test_toml_manifest_parity_and_raw_loading(self):
        with tempfile.TemporaryDirectory() as tmp:
            manifest, stage_dir = stage_fixture(tmp)
            json_path = Path(tmp) / "a.json"
            json_path.write_text(json.dumps(manifest))
            toml_path = Path(tmp) / "a.toml"
            toml_path.write_text(toml_document(manifest))
            reports = []
            for path in (json_path, toml_path):
                with (
                    mock.patch.object(cli, "_load_profile") as normalized,
                    mock.patch("khazlai_ctl.startup.run_command") as run,
                ):
                    out = io.StringIO()
                    with redirect_stdout(out):
                        rc = cli.main([*startup_argv(path, str(stage_dir)), "--json"])
                self.assertEqual(rc, 0)
                normalized.assert_not_called()
                run.assert_not_called()
                reports.append(json.loads(out.getvalue()))
            self.assertEqual(reports[0], reports[1])
            self.assertEqual(reports[0]["status"], "planned")
            self.assertEqual(reports[0]["artifact_verification"]["status"], "verified")

    def test_output_inspection_oserror_json_blocked(self):
        with tempfile.TemporaryDirectory() as tmp:
            manifest, stage_dir = stage_fixture(tmp)
            manifest_path = Path(tmp) / "a.json"
            manifest_path.write_text(json.dumps(manifest))
            with mock.patch(
                "khazlai_ctl.startup._check_outputs",
                side_effect=OSError("gone"),
            ):
                out = io.StringIO()
                with redirect_stdout(out):
                    rc = cli.main(
                        [
                            *startup_argv(manifest_path, str(stage_dir)),
                            "--json",
                        ]
                    )
            self.assertEqual(rc, 1)
            report = json.loads(out.getvalue())
            self.assertEqual(report["status"], "blocked")
            self.assertIn("startup output inspection failed", str(report["errors"]))

    def test_execute_interrupted_real_flow_returns_130(self):
        with tempfile.TemporaryDirectory() as tmp:
            manifest, stage_dir = stage_fixture(tmp)
            manifest_path = Path(tmp) / "a.json"
            manifest_path.write_text(json.dumps(manifest))
            with mock.patch(
                "khazlai_ctl.startup.run_command",
                side_effect=KeyboardInterrupt,
            ) as run:
                out = io.StringIO()
                with redirect_stdout(out):
                    rc = cli.main(
                        [
                            *startup_argv(manifest_path, str(stage_dir)),
                            "--execute",
                            "--json",
                        ]
                    )
            self.assertEqual(rc, 130)
            self.assertEqual(run.call_count, 1)
            report = json.loads(out.getvalue())
            self.assertEqual(report["status"], "interrupted")


if __name__ == "__main__":
    unittest.main()
