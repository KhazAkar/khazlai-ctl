import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from test_generation import setup_profile
from test_stack_cli import toml_document

from khazlai_ctl import cli


def generate_argv(setup_path, store_root):
    return [
        "generate",
        "--setup",
        str(setup_path),
        "--store-root",
        store_root,
    ]


class GenerateCliTests(unittest.TestCase):
    def test_json_and_toml_parity(self):
        setup = setup_profile()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "store"
            json_path = Path(tmp) / "setup.json"
            json_path.write_text(json.dumps(setup))
            toml_path = Path(tmp) / "setup.toml"
            toml_path.write_text(toml_document(setup))
            reports = []
            for path in (json_path, toml_path):
                with mock.patch("subprocess.run") as spawned:
                    out = io.StringIO()
                    with redirect_stdout(out):
                        rc = cli.main([*generate_argv(path, str(root)), "--json"])
                self.assertEqual(rc, 0)
                spawned.assert_not_called()
                reports.append(json.loads(out.getvalue()))
            self.assertEqual(reports[0], reports[1])
            self.assertEqual(reports[0]["status"], "generated_unverified")
            self.assertFalse(root.exists())
            self.assertEqual(reports[0]["operation"], "generate_stack")

    def test_plain_output(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "setup.json"
            path.write_text(json.dumps(setup_profile()))
            out = io.StringIO()
            with redirect_stdout(out):
                rc = cli.main(generate_argv(path, str(Path(tmp) / "s")))
            self.assertEqual(rc, 0)
            text = out.getvalue()
            self.assertIn("generated_unverified", text)
            self.assertIn("worker", text)
            self.assertIn(".target", text)
            self.assertIn("session_apply_unqualified_on_live_host", text)
            self.assertIn(
                "No units written, processes started or deployment authorized",
                text,
            )

    def test_blocked_exits_one(self):
        setup = setup_profile()
        setup["services"][0]["admission"] = {
            "required": True,
            "listen": {"host": "127.0.0.1", "port": 19002},
        }
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "setup.json"
            path.write_text(json.dumps(setup))
            out = io.StringIO()
            with redirect_stdout(out):
                rc = cli.main([*generate_argv(path, str(Path(tmp) / "s")), "--json"])
            self.assertEqual(rc, 1)
            report = json.loads(out.getvalue())
            self.assertEqual(report["status"], "blocked")
            self.assertEqual(report["files"], [])

    def test_invalid_exits_two(self):
        with tempfile.TemporaryDirectory() as tmp:
            bad = Path(tmp) / "bad.json"
            bad.write_text("{not json")
            good = Path(tmp) / "setup.json"
            good.write_text(json.dumps(setup_profile()))
            for args in (
                generate_argv(Path(tmp) / "absent.json", "/srv/x"),
                generate_argv(bad, "/srv/x"),
                generate_argv(good, "relative/root"),
                generate_argv(good, "/srv/x,comma"),
            ):
                with self.subTest(args=args):
                    err = io.StringIO()
                    with redirect_stderr(err):
                        rc = cli.main(args)
                    self.assertEqual(rc, 2)
                    self.assertIn("invalid generate input", err.getvalue())

    def test_bad_gateway_payload_exits_two(self):
        for payload in (None, [], "x", 1, True):
            setup = setup_profile()
            setup["services"][2]["payload"] = payload
            with tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "setup.json"
                path.write_text(json.dumps(setup))
                err = io.StringIO()
                with redirect_stderr(err):
                    rc = cli.main(generate_argv(path, str(Path(tmp) / "s")))
                self.assertEqual(rc, 2, payload)
                self.assertIn("invalid generate input", err.getvalue())

    def test_execute_rejected(self):
        with self.assertRaises(SystemExit), redirect_stderr(io.StringIO()):
            cli.main(
                [
                    "generate",
                    "--setup",
                    "x.json",
                    "--store-root",
                    "/srv/x",
                    "--execute",
                ]
            )


if __name__ == "__main__":
    unittest.main()
