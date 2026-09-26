import io
import json
import sys
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from khazlai_ctl import cli, doctor


class BuildReportTests(unittest.TestCase):
    def test_exact_structure_and_executable_order(self):
        os_release = {"ID": "fedora", "VERSION_ID": "42", "EXTRA": "x"}
        which = lambda name: f"/usr/bin/{name}" if name != "docker" else None
        report = doctor.build_report(os_release, "6.9.0", which)
        self.assertEqual(report["schema_version"], 1)
        self.assertEqual(report["os"], {"id": "fedora", "version_id": "42"})
        self.assertEqual(report["kernel"], "6.9.0")
        self.assertEqual(
            list(report["executables"]),
            ["hipcc", "rocminfo", "cmake", "ninja", "podman", "docker", "systemctl"],
        )
        self.assertIsNone(report["executables"]["docker"])
        self.assertEqual(report["executables"]["hipcc"], "/usr/bin/hipcc")

    def test_missing_commands_report_none(self):
        report = doctor.build_report({}, "k", lambda name: None)
        self.assertTrue(all(v is None for v in report["executables"].values()))

    def test_missing_id_fields_not_classified(self):
        report = doctor.build_report({"NAME": "Weird"}, "k", lambda name: None)
        self.assertIsNone(report["os"]["id"])
        self.assertIsNone(report["os"]["version_id"])
        self.assertNotIn("supported", report)
        self.assertNotIn("capable", report)


class CliTests(unittest.TestCase):
    def _run(self, argv, os_release=None, os_error=None):
        out, err = io.StringIO(), io.StringIO()
        with ExitStack() as stack:
            stack.enter_context(mock.patch.object(sys, "stdout", out))
            stack.enter_context(mock.patch.object(sys, "stderr", err))
            if os_error is None:
                stack.enter_context(
                    mock.patch.object(
                        cli.platform,
                        "freedesktop_os_release",
                        return_value=os_release or {},
                    )
                )
            else:
                stack.enter_context(
                    mock.patch.object(
                        cli.platform, "freedesktop_os_release", side_effect=os_error
                    )
                )
            stack.enter_context(
                mock.patch.object(cli.platform, "release", return_value="0.0-test")
            )
            stack.enter_context(
                mock.patch.object(cli.shutil, "which", return_value=None)
            )
            rc = cli.main(argv)
        return rc, out.getvalue(), err.getvalue()

    def test_json_mode_is_parseable_and_no_subprocess(self):
        with mock.patch("subprocess.run") as spawn:
            rc, out, _ = self._run(
                ["doctor", "--json"], {"ID": "fedora", "VERSION_ID": "42"}
            )
        spawn.assert_not_called()
        report = json.loads(out)
        self.assertEqual(rc, 0)
        self.assertEqual(report["schema_version"], 1)
        self.assertEqual(report["os"]["id"], "fedora")

    def test_plain_mode_reports_not_evaluated(self):
        rc, out, _ = self._run(["doctor"], {})
        self.assertEqual(rc, 0)
        self.assertIn("Support status: not evaluated", out)

    def test_os_release_failure_is_nonzero(self):
        rc, _, err = self._run(["doctor"], os_error=OSError("no file"))
        self.assertNotEqual(rc, 0)
        self.assertIn("no file", err)


if __name__ == "__main__":
    unittest.main()
