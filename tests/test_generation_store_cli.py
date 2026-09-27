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

from khazlai_ctl import cli, generation_stage


def stage_setup(tmp, setup=None):
    doc = setup or setup_profile()
    setup_path = Path(tmp) / "setup.json"
    setup_path.write_text(json.dumps(doc))
    store = Path(tmp) / "store"
    stage = Path(tmp) / "stage"
    generation_stage.stage_generation(doc, str(store), str(stage), execute=True)
    return setup_path, store, stage


def run(argv):
    out = io.StringIO()
    err = io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        rc = cli.main(argv)
    return rc, out.getvalue(), err.getvalue()


class PublishCliTests(unittest.TestCase):
    def test_json_and_toml_parity(self):
        setup = setup_profile()
        with tempfile.TemporaryDirectory() as tmp:
            setup_path, store, stage = stage_setup(tmp)
            toml_path = Path(tmp) / "setup.toml"
            toml_path.write_text(toml_document(setup))
            reports = []
            for path in (setup_path, toml_path):
                rc, out, _ = run(
                    [
                        "publish-generation",
                        "--setup",
                        str(path),
                        "--store-root",
                        str(store),
                        "--stage-dir",
                        str(stage),
                        "--json",
                    ]
                )
                self.assertEqual(rc, 0)
                reports.append(json.loads(out))
            self.assertEqual(reports[0], reports[1])

    def test_publish_and_verify_store_flow(self):
        with tempfile.TemporaryDirectory() as tmp:
            setup_path, store, stage = stage_setup(tmp)
            rc, out, _ = run(
                [
                    "publish-generation",
                    "--setup",
                    str(setup_path),
                    "--store-root",
                    str(store),
                    "--stage-dir",
                    str(stage),
                ]
            )
            self.assertEqual(rc, 0)
            self.assertIn("planned", out)
            self.assertEqual(out.splitlines()[0], f"Publish: {store} (planned)")
            self.assertIn("worker: create ", out)
            self.assertIn("writes_files=False", out)
            rc, out, _ = run(
                [
                    "publish-generation",
                    "--setup",
                    str(setup_path),
                    "--store-root",
                    str(store),
                    "--stage-dir",
                    str(stage),
                    "--execute",
                    "--json",
                ]
            )
            self.assertEqual(rc, 0)
            report = json.loads(out)
            self.assertEqual(report["status"], "published_configuration")
            self.assertTrue(report["store_created"])
            rc, out, _ = run(
                [
                    "verify-store",
                    "--setup",
                    str(setup_path),
                    "--store-root",
                    str(store),
                    "--json",
                ]
            )
            self.assertEqual(rc, 0)
            report = json.loads(out)
            self.assertEqual(report["status"], "store_verified")

    def test_failures_and_invalid(self):
        with tempfile.TemporaryDirectory() as tmp:
            setup_path, store, stage = stage_setup(tmp)
            rc, out, _ = run(
                [
                    "verify-store",
                    "--setup",
                    str(setup_path),
                    "--store-root",
                    str(store),
                    "--json",
                ]
            )
            self.assertEqual(rc, 1)
            self.assertEqual(json.loads(out)["status"], "failed")
            store.write_bytes(b"unmanaged")
            rc, out, _ = run(
                [
                    "verify-store",
                    "--setup",
                    str(setup_path),
                    "--store-root",
                    str(store),
                    "--json",
                ]
            )
            self.assertEqual(rc, 1)
            self.assertEqual(json.loads(out)["status"], "failed")
            bad = Path(tmp) / "bad.json"
            bad.write_text("{")
            rc, _, err = run(
                [
                    "verify-store",
                    "--setup",
                    str(bad),
                    "--store-root",
                    str(store),
                ]
            )
            self.assertEqual(rc, 2)
            self.assertIn("khazlai:", err)
            rc, _, _ = run(
                [
                    "publish-generation",
                    "--setup",
                    str(setup_path),
                    "--store-root",
                    "relative",
                    "--stage-dir",
                    str(stage),
                ]
            )
            self.assertEqual(rc, 2)

    def test_verify_store_rejects_execute_flag(self):
        err = io.StringIO()
        with redirect_stderr(err), self.assertRaises(SystemExit) as ctx:
            cli.main(
                [
                    "verify-store",
                    "--setup",
                    "a.json",
                    "--store-root",
                    "/srv/x",
                    "--execute",
                ]
            )
        self.assertEqual(ctx.exception.code, 2)

    def test_interrupted_execute_reports_json_130(self):
        import khazlai_ctl.generation_store as gs

        with tempfile.TemporaryDirectory() as tmp:
            setup_path, store, stage = stage_setup(tmp)
            with mock.patch.object(
                gs.archive,
                "mkdir_child",
                side_effect=KeyboardInterrupt,
            ):
                rc, out, _ = run(
                    [
                        "publish-generation",
                        "--setup",
                        str(setup_path),
                        "--store-root",
                        str(store),
                        "--stage-dir",
                        str(stage),
                        "--execute",
                        "--json",
                    ]
                )
            self.assertEqual(rc, 130)
            report = json.loads(out)
            self.assertEqual(report["status"], "interrupted")
            self.assertFalse(report["store_created"])

    def test_verify_store_interrupted_reports_json_130(self):
        import khazlai_ctl.generation_store as gs

        with tempfile.TemporaryDirectory() as tmp:
            setup_path, store, stage = stage_setup(tmp)
            run(
                [
                    "publish-generation",
                    "--setup",
                    str(setup_path),
                    "--store-root",
                    str(store),
                    "--stage-dir",
                    str(stage),
                    "--execute",
                ]
            )
            with mock.patch.object(
                gs.integrity,
                "inspect_all",
                side_effect=KeyboardInterrupt,
            ):
                rc, out, _ = run(
                    [
                        "verify-store",
                        "--setup",
                        str(setup_path),
                        "--store-root",
                        str(store),
                        "--json",
                    ]
                )
            self.assertEqual(rc, 130)
            report = json.loads(out)
            self.assertEqual(report["status"], "interrupted")
            self.assertFalse(report["store_verified"])

    def test_post_rename_interrupt_json_130(self):
        import khazlai_ctl.generation_store as gs

        with tempfile.TemporaryDirectory() as tmp:
            setup_path, store, stage = stage_setup(tmp)
            real = gs.load_rename_noreplace()

            def stop(sd, sn, dd, dn):
                if sn == "stack":
                    raise KeyboardInterrupt
                return real(sd, sn, dd, dn)

            with mock.patch.object(gs, "load_rename_noreplace", lambda: stop):
                rc, out, _ = run(
                    [
                        "publish-generation",
                        "--setup",
                        str(setup_path),
                        "--store-root",
                        str(store),
                        "--stage-dir",
                        str(stage),
                        "--execute",
                        "--json",
                    ]
                )
            self.assertEqual(rc, 130)
            report = json.loads(out)
            self.assertEqual(report["status"], "interrupted")
            self.assertTrue(report["store_created"])
            self.assertFalse(report["generation_published"])
            self.assertTrue(Path(report["transaction_dir"]).exists())


if __name__ == "__main__":
    unittest.main()
