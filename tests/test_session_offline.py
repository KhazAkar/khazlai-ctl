import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from test_generation import setup_profile

from khazlai_ctl import generation, session_io, unit_text

QUADLET = "/usr/libexec/podman/quadlet"
SYSTEMD_ANALYZE = "/usr/bin/systemd-analyze"


def _dryrun_service(quadlet_dir, input_dir):
    env = {
        "PATH": "/usr/bin:/bin",
        "HOME": input_dir,
        "QUADLET_UNIT_DIRS": input_dir,
    }
    result = subprocess.run(
        [QUADLET, "-dryrun", "-user"],
        capture_output=True,
        text=True,
        env=env,
        cwd=quadlet_dir,
        timeout=30,
        check=False,
    )
    if result.returncode != 0:
        raise AssertionError(f"quadlet dryrun failed: {result.stderr}")
    marker = "---khazlai-example.gateway.service---"
    if marker not in result.stdout:
        raise AssertionError("quadlet dryrun missing service output")
    return result.stdout.split(marker, 1)[1]


def _verify(runtime, unit_path):
    env = {
        "PATH": "/usr/bin:/bin",
        "SYSTEMD_UNIT_PATH": f"{runtime}/systemd/user:{runtime}/systemd/generator:",
    }
    return subprocess.run(
        [SYSTEMD_ANALYZE, "verify", "--man=no", unit_path],
        capture_output=True,
        text=True,
        env=env,
        timeout=30,
        check=False,
    )


@unittest.skipUnless(
    os.path.exists(QUADLET) and os.path.exists(SYSTEMD_ANALYZE),
    "packaged quadlet/systemd-analyze unavailable",
)
class SafetyDropInProofTests(unittest.TestCase):
    def _fixture(self, tmp):
        bundle = generation.generate_stack(setup_profile(), "/tmp/x")
        container = next(f for f in bundle["files"] if f["path"].endswith(".container"))
        input_dir = Path(tmp) / "quadlet-src"
        input_dir.mkdir()
        (input_dir / "khazlai-example.gateway.container").write_text(
            container["content"]
        )
        service_text = _dryrun_service(tmp, str(input_dir))
        runtime = Path(tmp) / "runtime"
        generator = runtime / "systemd" / "generator"
        generator.mkdir(parents=True)
        unit_path = generator / "khazlai-example.gateway.service"
        poisoned = service_text.replace(
            "/usr/bin/podman --remote=false rm",
            "/nonexistent-khazlai-stop-check rm",
        )
        assert "nonexistent-khazlai-stop-check" in poisoned
        unit_path.write_text(poisoned)
        return bundle, str(runtime), str(unit_path), poisoned

    def test_dropin_resets_name_based_stop_commands(self):
        with tempfile.TemporaryDirectory() as tmp:
            bundle, runtime, unit_path, _service_text = self._fixture(tmp)
            baseline = _verify(runtime, unit_path)
            self.assertEqual(baseline.returncode, 1)
            self.assertIn(
                "/nonexistent-khazlai-stop-check is not executable",
                baseline.stderr,
            )

            unit = "khazlai-example.gateway.service"
            files = session_io.unit_files(bundle)
            safety = files[unit + ".safety.conf"]
            self.assertIn("ExecStop=", safety)
            self.assertIn("ExecStopPost=", safety)
            self.assertIn("KillMode=control-group", safety)

            generation_dir = Path(tmp) / "generation"
            generation_dir.mkdir()
            (generation_dir / f"{unit}.safety.conf").write_text(safety)
            dropin_dir = Path(runtime) / "systemd" / "user" / f"{unit}.d"
            dropin_dir.mkdir(parents=True)
            links = session_io.session_link_paths(runtime, "example", bundle)
            conf_link = next(
                link for link in links if link.endswith(".d/zz-khazlai.conf")
            )
            self.assertEqual(Path(conf_link), dropin_dir / "zz-khazlai.conf")
            os.symlink(generation_dir / f"{unit}.safety.conf", conf_link)

            with_dropin = _verify(runtime, unit_path)
            self.assertEqual(with_dropin.returncode, 0, with_dropin.stderr)
            self.assertNotIn("nonexistent-khazlai-stop-check", with_dropin.stderr)

    def test_service_override_changes_only_gateway_revision(self):
        setup = setup_profile()
        current = generation.generate_stack(setup, "/tmp/x")
        with mock.patch.object(generation, "BIFROST_SERVICE_OVERRIDE", "[Service]\n"):
            patched = generation.generate_stack(setup, "/tmp/x")
        gw_new = next(s for s in current["services"] if s["id"] == "gateway")
        gw_old = next(s for s in patched["services"] if s["id"] == "gateway")
        self.assertNotEqual(gw_new["revision"], gw_old["revision"])
        self.assertNotEqual(current["generation_id"], patched["generation_id"])
        for sid in ("worker", "image-service"):
            self.assertEqual(
                next(s["revision"] for s in current["services"] if s["id"] == sid),
                next(s["revision"] for s in patched["services"] if s["id"] == sid),
            )
        self.assertEqual(
            unit_text.BIFROST_SERVICE_OVERRIDE,
            "[Service]\nExecStop=\nExecStopPost=\nKillMode=control-group\n",
        )


if __name__ == "__main__":
    unittest.main()
