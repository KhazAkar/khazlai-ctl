import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from test_lifecycle import FakeManager, fixture, patched

from khazlai_ctl import cli


def run(argv):
    out = io.StringIO()
    err = io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        rc = cli.main(argv)
    return rc, out.getvalue(), err.getvalue()


class LifecycleCliTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.fx = fixture(self.tmp.name)
        self.setup, self.store, self.stage, self.runtime = self.fx
        self.manager = FakeManager(self.runtime)
        self.setup_file = Path(self.tmp.name) / "setup.json"
        self.setup_file.write_text(json.dumps(self.setup))
        for patcher in patched(self.fx, self.manager):
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_preflight_json(self):
        rc, out, _ = run(
            [
                "preflight",
                "--setup",
                str(self.setup_file),
                "--store-root",
                self.store,
                "--json",
            ]
        )
        self.assertEqual(rc, 0)
        report = json.loads(out)
        self.assertEqual(report["status"], "preflight_passed")
        self.assertEqual(report["activation_scope"], "user_session")

    def test_apply_and_status_and_logs(self):
        rc, out, _ = run(
            [
                "apply",
                "--setup",
                str(self.setup_file),
                "--store-root",
                self.store,
                "--json",
            ]
        )
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(out)["status"], "planned")
        rc, out, _ = run(
            [
                "apply",
                "--setup",
                str(self.setup_file),
                "--store-root",
                self.store,
                "--execute",
                "--json",
            ]
        )
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(out)["status"], "applied")
        rc, out, _ = run(["status", "--name", "example", "--json"])
        self.assertEqual(rc, 0)
        report = json.loads(out)
        self.assertEqual(report["status"], "observed")
        self.assertEqual(len(report["units"]), 3)
        self.assertEqual(report["active_generation_id"], report["generation_id"])
        self.assertIsNotNone(report["active_generation_id"])
        rc, out, _ = run(
            [
                "logs",
                "--name",
                "example",
                "--service",
                "worker",
                "--lines",
                "10",
                "--json",
            ]
        )
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(out)["status"], "logs_read")
        rc, out, _ = run(
            [
                "logs",
                "--name",
                "example",
                "--service",
                "nope",
                "--json",
            ]
        )
        self.assertEqual(rc, 2)

    def test_stop_rollback_recover(self):
        run(
            [
                "apply",
                "--setup",
                str(self.setup_file),
                "--store-root",
                self.store,
                "--execute",
            ]
        )
        rc, out, _ = run(
            ["stop", "--name", "example", "--service", "worker", "--execute", "--json"]
        )
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(out)["status"], "stopped")
        rc, out, _ = run(["rollback", "--name", "example", "--json"])
        self.assertEqual(rc, 1)
        rc, out, _ = run(["recover", "--name", "example", "--json"])
        self.assertEqual(rc, 1)

    def test_apply_interrupt_json_130(self):
        import khazlai_ctl.lifecycle as lc

        def flaky(argv, **kw):
            if argv[:3] == ["systemctl", "--user", "daemon-reload"]:
                raise KeyboardInterrupt
            return self.manager(argv, **kw)

        with mock.patch.object(lc.host, "capture", flaky):
            rc, out, _ = run(
                [
                    "apply",
                    "--setup",
                    str(self.setup_file),
                    "--store-root",
                    self.store,
                    "--execute",
                    "--json",
                ]
            )
        self.assertEqual(rc, 130)
        report = json.loads(out)
        self.assertEqual(report["status"], "interrupted")
        self.assertTrue(report["recovery_required"])

    def test_invalid_input_two(self):
        rc, _, err = run(
            [
                "preflight",
                "--setup",
                str(self.setup_file),
                "--store-root",
                "relative",
                "--json",
            ]
        )
        self.assertEqual(rc, 2)
        self.assertIn("khazlai:", err)

    def test_stop_preview_prints_conditional_cleanup(self):
        run(
            [
                "apply",
                "--setup",
                str(self.setup_file),
                "--store-root",
                self.store,
                "--execute",
                "--json",
            ]
        )
        rc, out, _ = run(["stop", "--name", "example"])
        self.assertEqual(rc, 0)
        self.assertIn("(planned)", out)
        self.assertIn("  plan:", out)
        self.assertIn("conditional:", out)
        self.assertIn("verified container ID remains", out)
        self.assertIn(self.manager.containers["khazlai-example.gateway"]["id"], out)
        self.assertIn("API/model/GPU qualification not established", out)
        self.assertEqual(
            self.manager.units["khazlai-example.gateway.service"]["ActiveState"],
            "active",
        )
        self.assertIn("khazlai-example.gateway", self.manager.containers)

    def test_interrupted_apply_prints_recovery_required(self):
        real_manager = self.manager
        fired = []

        def interrupt(argv, **kwargs):
            if argv[:3] == ["systemctl", "--user", "daemon-reload"] and not fired:
                fired.append(argv)
                raise KeyboardInterrupt
            return real_manager(argv, **kwargs)

        with mock.patch.object(self.manager, "__call__", interrupt):
            from khazlai_ctl import host

            with mock.patch.object(host, "capture", interrupt):
                rc, out, _ = run(
                    [
                        "apply",
                        "--setup",
                        str(self.setup_file),
                        "--store-root",
                        self.store,
                        "--execute",
                    ]
                )
        self.assertEqual(rc, 130)
        self.assertIn("recovery required: preview khazlai recover --name example", out)

    def test_scope_blocked_reports_outside_scope(self):
        run(
            [
                "apply",
                "--setup",
                str(self.setup_file),
                "--store-root",
                self.store,
                "--execute",
                "--json",
            ]
        )
        import copy

        from test_generation import svc

        from khazlai_ctl import generation_stage, generation_store

        candidate = copy.deepcopy(self.setup)
        svc(candidate, "worker")["settings"]["models"]["chat"]["context_size"] = 8192
        candidate["models"][0]["api_name"] = "renamed-chat"
        stage = str(Path(self.tmp.name) / "candidate")
        generation_stage.stage_generation(candidate, self.store, stage, execute=True)
        generation_store.publish_generation(candidate, self.store, stage, execute=True)
        candidate_file = Path(self.tmp.name) / "candidate.json"
        candidate_file.write_text(json.dumps(candidate))
        rc, out, _ = run(
            [
                "apply",
                "--setup",
                str(candidate_file),
                "--store-root",
                self.store,
                "--service",
                "worker",
            ]
        )
        self.assertEqual(rc, 1)
        self.assertIn("outside requested scope: gateway", out)

    def test_cache_status_requires_name(self):
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            cli.main(["cache-status", "--json"])

    def test_cache_status_no_session(self):
        rc, out, _ = run(["cache-status", "--name", "example", "--json"])
        self.assertEqual(rc, 1)
        report = json.loads(out)
        self.assertEqual(report["operation"], "cache_status")
        self.assertEqual(report["status"], "failed")


if __name__ == "__main__":
    unittest.main()
