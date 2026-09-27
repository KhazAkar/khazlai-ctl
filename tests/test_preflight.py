import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from test_lifecycle import FakeManager, fixture, patched

from khazlai_ctl import lifecycle


class PreflightTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.fx = fixture(self.tmp.name)
        self.setup, self.store, self.stage, self.runtime = self.fx
        self.manager = FakeManager(self.runtime)

    def _patches(self):
        patchers = patched(self.fx, self.manager)
        for patcher in patchers:
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_preflight_passed_no_writes(self):
        self._patches()
        snapshot = sorted(Path(self.tmp.name).rglob("*"))
        report = lifecycle.preflight(self.setup, self.store)
        self.assertEqual(report["status"], "preflight_passed")
        self.assertFalse(report["writes_files"])
        self.assertFalse(report["execute"])
        self.assertFalse(report["runtime_verified"])
        self.assertFalse(report["production_ready"])
        self.assertEqual(report["activation_scope"], "user_session")
        after = sorted(Path(self.tmp.name).rglob("*"))
        self.assertEqual(snapshot, after)
        self.assertFalse((Path(self.runtime) / "khazlai").exists())

    def test_invalid_setup_no_host_io(self):
        self._patches()
        bad = {"kind": "local_ai_setup"}
        with self.assertRaises(ValueError):
            lifecycle.preflight(bad, self.store)
        self.assertEqual(self.manager.commands, [])

    def test_unverified_store(self):
        self._patches()
        import shutil

        shutil.rmtree(self.store)
        report = lifecycle.preflight(self.setup, self.store)
        self.assertEqual(report["status"], "failed")
        self.assertEqual(self.manager.commands, [])

    def test_model_sha_mismatch_and_alias(self):
        self._patches()
        model = Path(self.setup["models"][0]["files"][0]["path"])
        model.write_bytes(b"different")
        report = lifecycle.preflight(self.setup, self.store)
        self.assertEqual(report["status"], "failed")
        env = Path(self.setup["services"][2]["environment_files"][0])
        model.unlink()
        os.link(env, model)
        report = lifecycle.preflight(self.setup, self.store)
        self.assertEqual(report["status"], "failed")

    def test_missing_model_fails(self):
        self._patches()
        model = Path(self.setup["models"][1]["files"][0]["path"])
        model.unlink()
        report = lifecycle.preflight(self.setup, self.store)
        self.assertEqual(report["status"], "failed")

    def test_image_digest_missing(self):
        self._patches()
        self.manager.images.clear()
        report = lifecycle.preflight(self.setup, self.store)
        self.assertEqual(report["status"], "failed")

    def test_listener_busy_fails(self):
        self._patches()
        with mock.patch.object(lifecycle.host, "listener_free", lambda h, p: False):
            report = lifecycle.preflight(self.setup, self.store)
        self.assertEqual(report["status"], "failed")

    def test_not_fedora_fails(self):
        self._patches()
        with mock.patch.object(lifecycle.host, "os_release_id", lambda: "debian"):
            report = lifecycle.preflight(self.setup, self.store)
        self.assertEqual(report["status"], "failed")

    def test_manager_down_fails(self):
        self._patches()

        def dead_manager(*a, **k):
            return 1, "cannot connect"

        with mock.patch.object(lifecycle.host, "capture", dead_manager):
            report = lifecycle.preflight(self.setup, self.store)
        self.assertEqual(report["status"], "failed")


if __name__ == "__main__":
    unittest.main()
