import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from test_stack_cli import toml_document
from test_stack_plan import stack_profile

from khazlai_ctl import cli


def write_pair(tmp):
    current = stack_profile()
    candidate = stack_profile()
    current_path = Path(tmp) / "current.json"
    candidate_path = Path(tmp) / "candidate.json"
    current_path.write_text(json.dumps(current))
    candidate_path.write_text(json.dumps(candidate))
    return current, candidate, current_path, candidate_path


class PlanStackAgainstCliTests(unittest.TestCase):
    def test_json_and_toml_parity(self):
        with tempfile.TemporaryDirectory() as tmp:
            _current, candidate, current_path, candidate_path = write_pair(tmp)
            candidate["services"][0]["listen"]["port"] = 19101
            candidate_path.write_text(json.dumps(candidate))
            toml_path = Path(tmp) / "candidate.toml"
            toml_path.write_text(toml_document(candidate))
            reports = []
            for path in (candidate_path, toml_path):
                with mock.patch("subprocess.run") as spawned:
                    out = io.StringIO()
                    with redirect_stdout(out):
                        rc = cli.main(
                            [
                                "plan-stack",
                                "--profile",
                                str(path),
                                "--against",
                                str(current_path),
                                "--json",
                            ]
                        )
                self.assertEqual(rc, 0)
                spawned.assert_not_called()
                reports.append(json.loads(out.getvalue()))
            self.assertEqual(reports[0], reports[1])
            transition = reports[0]["transition"]
            self.assertEqual(transition["status"], "unverified")
            self.assertTrue(transition["scope_satisfied"])
            self.assertTrue(transition["requires_approval"])
            self.assertFalse(transition["activation_ready"])

    def test_plain_output_scope_expansion(self):
        with tempfile.TemporaryDirectory() as tmp:
            _current, candidate, current_path, candidate_path = write_pair(tmp)
            candidate["services"][0]["admission"]["listen"]["port"] = 19102
            candidate_path.write_text(json.dumps(candidate))
            out = io.StringIO()
            with redirect_stdout(out):
                rc = cli.main(
                    [
                        "plan-stack",
                        "--profile",
                        str(candidate_path),
                        "--against",
                        str(current_path),
                        "--service",
                        "worker",
                    ]
                )
            self.assertEqual(rc, 0)
            text = out.getvalue()
            self.assertIn("scope_expansion_required", text)
            self.assertIn("gateway", text)
            self.assertIn("modified", text)
            self.assertIn(
                "No switching performed; scope matching is not approval",
                text,
            )
            self.assertNotIn("will restart", text)
            self.assertIn(
                "No units written, processes started or deployment authorized",
                text,
            )

    def test_no_against_report_unchanged(self):
        with tempfile.TemporaryDirectory() as tmp:
            _, _, _, candidate_path = write_pair(tmp)
            out = io.StringIO()
            with redirect_stdout(out):
                rc = cli.main(
                    [
                        "plan-stack",
                        "--profile",
                        str(candidate_path),
                        "--json",
                    ]
                )
            self.assertEqual(rc, 0)
            self.assertNotIn("transition", json.loads(out.getvalue()))

    def test_validation_errors_exit_two(self):
        with tempfile.TemporaryDirectory() as tmp:
            _, _, current_path, candidate_path = write_pair(tmp)
            for args in (
                [
                    "plan-stack",
                    "--profile",
                    str(candidate_path),
                    "--service",
                    "worker",
                ],
                [
                    "plan-stack",
                    "--profile",
                    str(candidate_path),
                    "--against",
                    str(Path(tmp) / "absent.json"),
                ],
                [
                    "plan-stack",
                    "--profile",
                    str(candidate_path),
                    "--against",
                    "",
                ],
                [
                    "plan-stack",
                    "--profile",
                    str(candidate_path),
                    "--against",
                    str(current_path),
                    "--service",
                    "worker-admission",
                ],
            ):
                with self.subTest(args=args):
                    err = io.StringIO()
                    with redirect_stderr(err):
                        rc = cli.main(args)
                    self.assertEqual(rc, 2)
                    self.assertIn("invalid stack profile", err.getvalue())

    def test_current_toml_candidate_json_parity(self):
        with tempfile.TemporaryDirectory() as tmp:
            _, candidate, current_path, candidate_path = write_pair(tmp)
            current_toml = Path(tmp) / "current.toml"
            current_toml.write_text(toml_document(stack_profile()))
            candidate["services"][0]["listen"]["port"] = 19101
            candidate_path.write_text(json.dumps(candidate))
            reports = []
            for against in (current_path, current_toml):
                out = io.StringIO()
                with redirect_stdout(out):
                    rc = cli.main(
                        [
                            "plan-stack",
                            "--profile",
                            str(candidate_path),
                            "--against",
                            str(against),
                            "--json",
                        ]
                    )
                self.assertEqual(rc, 0)
                reports.append(json.loads(out.getvalue()))
            self.assertEqual(reports[0], reports[1])

    def test_repeated_service_scope(self):
        with tempfile.TemporaryDirectory() as tmp:
            _, candidate, current_path, candidate_path = write_pair(tmp)
            candidate["services"][0]["admission"]["listen"]["port"] = 19102
            candidate_path.write_text(json.dumps(candidate))
            out = io.StringIO()
            with redirect_stdout(out):
                rc = cli.main(
                    [
                        "plan-stack",
                        "--profile",
                        str(candidate_path),
                        "--against",
                        str(current_path),
                        "--service",
                        "worker",
                        "--service",
                        "gateway",
                        "--json",
                    ]
                )
            self.assertEqual(rc, 0)
            transition = json.loads(out.getvalue())["transition"]
            self.assertTrue(transition["scope_satisfied"])
            self.assertEqual(
                transition["scope"]["requested_services"],
                ["gateway", "worker"],
            )

    def test_execute_rejected(self):
        with self.assertRaises(SystemExit), redirect_stderr(io.StringIO()):
            cli.main(
                [
                    "plan-stack",
                    "--profile",
                    "x.json",
                    "--against",
                    "y.json",
                    "--execute",
                ]
            )

    def test_scope_expansion_still_zero(self):
        with tempfile.TemporaryDirectory() as tmp:
            _, candidate, current_path, candidate_path = write_pair(tmp)
            candidate["services"][0]["listen"]["port"] = 19101
            candidate["target"]["rocm_version"] = "7.2"
            candidate_path.write_text(json.dumps(candidate))
            out = io.StringIO()
            with redirect_stdout(out):
                rc = cli.main(
                    [
                        "plan-stack",
                        "--profile",
                        str(candidate_path),
                        "--against",
                        str(current_path),
                        "--service",
                        "worker",
                        "--json",
                    ]
                )
            self.assertEqual(rc, 0)
            transition = json.loads(out.getvalue())["transition"]
            self.assertEqual(transition["status"], "scope_expansion_required")
            self.assertFalse(transition["scope_satisfied"])


if __name__ == "__main__":
    unittest.main()
