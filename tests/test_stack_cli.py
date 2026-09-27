import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from test_stack_plan import stack_profile

from khazlai_ctl import cli


def toml_value(value):
    if isinstance(value, str):
        return json.dumps(value)
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, list):
        return "[" + ", ".join(toml_value(v) for v in value) + "]"
    if isinstance(value, dict):
        inner = ", ".join(f"{k} = {toml_value(v)}" for k, v in value.items())
        return "{ " + inner + " }"
    raise AssertionError(f"unsupported fixture value {value!r}")


def toml_document(doc):
    return (
        "\n".join(f"{key} = {toml_value(value)}" for key, value in doc.items()) + "\n"
    )


def stack_argv(profile_path):
    return ["plan-stack", "--profile", str(profile_path)]


class PlanStackCliTests(unittest.TestCase):
    def test_json_and_toml_parity_no_normalization(self):
        profile = stack_profile()
        with tempfile.TemporaryDirectory() as tmp:
            json_path = Path(tmp) / "p.json"
            json_path.write_text(json.dumps(profile))
            toml_path = Path(tmp) / "p.toml"
            toml_path.write_text(toml_document(profile))
            reports = []
            for path in (json_path, toml_path):
                with (
                    mock.patch("subprocess.run") as spawned,
                    mock.patch("subprocess.Popen") as popen,
                ):
                    out = io.StringIO()
                    with redirect_stdout(out):
                        rc = cli.main([*stack_argv(path), "--json"])
                self.assertEqual(rc, 0)
                spawned.assert_not_called()
                popen.assert_not_called()
                reports.append(json.loads(out.getvalue()))
            self.assertEqual(reports[0], reports[1])
            self.assertEqual(reports[0]["status"], "unverified")
            self.assertEqual(reports[0]["name"], "example")
            self.assertFalse(reports[0]["executes"])
            self.assertFalse(reports[0]["deployment_ready"])

    def test_plain_output_summarizes_plan(self):
        with tempfile.TemporaryDirectory() as tmp:
            profile_path = Path(tmp) / "p.json"
            profile_path.write_text(json.dumps(stack_profile()))
            out = io.StringIO()
            with redirect_stdout(out):
                rc = cli.main(stack_argv(profile_path))
            self.assertEqual(rc, 0)
            text = out.getvalue()
            self.assertIn("unverified", text)
            self.assertIn("example", text)
            self.assertIn("khazlai-example.worker.service", text)
            self.assertIn("khazlai-example.gateway.service", text)
            self.assertIn("worker-admission", text)
            self.assertIn("http://127.0.0.1:19005", text)
            self.assertIn("assistant", text)
            self.assertIn("service_rendering_and_apply_not_implemented", text)
            self.assertIn(
                "No units written, processes started or deployment authorized",
                text,
            )

    def test_invalid_inputs_exit_two(self):
        with tempfile.TemporaryDirectory() as tmp:
            for label, content in (
                ("json", "{not json"),
                ("toml", "x = ["),
                ("unknown", "x"),
            ):
                with self.subTest(case=label):
                    path = Path(tmp) / f"p.{label}"
                    path.write_text(content)
                    err = io.StringIO()
                    with redirect_stderr(err):
                        rc = cli.main(stack_argv(path))
                    self.assertEqual(rc, 2)
                    self.assertIn("invalid stack profile", err.getvalue())
            err = io.StringIO()
            with redirect_stderr(err):
                rc = cli.main(stack_argv(Path(tmp) / "absent.json"))
            self.assertEqual(rc, 2)
            self.assertIn("invalid stack profile", err.getvalue())
            profile_path = Path(tmp) / "p.json"
            profile_path.write_text(json.dumps({"schema_version": 1}))
            err = io.StringIO()
            with redirect_stderr(err):
                rc = cli.main(stack_argv(profile_path))
            self.assertEqual(rc, 2)
            self.assertIn("invalid stack profile", err.getvalue())

    def test_execute_flag_rejected_by_parser(self):
        with self.assertRaises(SystemExit):
            err = io.StringIO()
            with redirect_stderr(err):
                cli.main(
                    [
                        "plan-stack",
                        "--profile",
                        "x.json",
                        "--execute",
                    ]
                )


if __name__ == "__main__":
    unittest.main()
