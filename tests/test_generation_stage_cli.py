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


def stage_argv(setup_path, store, stage, *extra):
    return [
        "stage-generation",
        "--setup",
        str(setup_path),
        "--store-root",
        str(store),
        "--stage-dir",
        str(stage),
        *extra,
    ]


def verify_argv(setup_path, store, stage, *extra):
    return [
        "verify-generation",
        "--setup",
        str(setup_path),
        "--store-root",
        str(store),
        "--stage-dir",
        str(stage),
        *extra,
    ]


class StageVerifyCliTests(unittest.TestCase):
    def test_json_toml_parity_and_exit_codes(self):
        setup = setup_profile()
        with tempfile.TemporaryDirectory() as tmp:
            store = Path(tmp) / "store"
            stage = Path(tmp) / "stage"
            json_path = Path(tmp) / "setup.json"
            json_path.write_text(json.dumps(setup))
            toml_path = Path(tmp) / "setup.toml"
            toml_path.write_text(toml_document(setup))
            reports = []
            for path in (json_path, toml_path):
                with mock.patch("subprocess.run") as spawned:
                    out = io.StringIO()
                    with redirect_stdout(out):
                        rc = cli.main(
                            [
                                *stage_argv(
                                    path,
                                    store,
                                    Path(tmp) / f"prev{len(reports)}",
                                ),
                                "--json",
                            ]
                        )
                self.assertEqual(rc, 0)
                spawned.assert_not_called()
                reports.append(json.loads(out.getvalue()))
            self.assertEqual(reports[0]["operation"], "stage_generation")
            self.assertEqual(reports[0]["status"], "planned")
            self.assertEqual(
                reports[0]["generation_id"],
                reports[1]["generation_id"],
            )
            for value in (reports[0], reports[1]):
                value["stage_dir"] = "X"
                for entry in value["files"]:
                    entry["blob"] = "X"
            self.assertEqual(reports[0], reports[1])
            out = io.StringIO()
            with redirect_stdout(out):
                rc = cli.main(
                    [
                        *stage_argv(json_path, store, stage),
                        "--execute",
                    ]
                )
            self.assertEqual(rc, 0)
            text = out.getvalue()
            self.assertIn("staged_configuration", text)
            self.assertIn(
                "No units INSTALLED, processes started or deployment authorized",
                text,
            )
            out = io.StringIO()
            with redirect_stdout(out):
                rc = cli.main([*verify_argv(json_path, store, stage), "--json"])
            self.assertEqual(rc, 0)
            report = json.loads(out.getvalue())
            self.assertEqual(report["operation"], "verify_generation")
            self.assertEqual(report["status"], "configuration_verified")
            self.assertFalse(report["execute"])

    def test_blocked_and_failed(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Path(tmp) / "store"
            stage = Path(tmp) / "stage"
            stage.mkdir()
            path = Path(tmp) / "setup.json"
            path.write_text(json.dumps(setup_profile()))
            out = io.StringIO()
            err = io.StringIO()
            with redirect_stdout(out), redirect_stderr(err):
                rc = cli.main([*stage_argv(path, store, stage), "--json"])
            self.assertEqual(rc, 1)
            self.assertEqual(json.loads(out.getvalue())["status"], "blocked")
            out = io.StringIO()
            with redirect_stdout(out):
                rc = cli.main([*verify_argv(path, store, stage), "--json"])
            self.assertEqual(rc, 1)
            self.assertEqual(json.loads(out.getvalue())["status"], "failed")

    def test_invalid_input_exits_two(self):
        with tempfile.TemporaryDirectory() as tmp:
            bad = Path(tmp) / "bad.json"
            bad.write_text("{")
            good = Path(tmp) / "setup.json"
            good.write_text(json.dumps(setup_profile()))
            for argv in (
                stage_argv(
                    Path(tmp) / "absent.json",
                    Path(tmp) / "s",
                    Path(tmp) / "st",
                ),
                verify_argv(bad, Path(tmp) / "s", Path(tmp) / "st"),
                stage_argv(good, "relative", Path(tmp) / "st"),
                stage_argv(good, Path(tmp) / "s", "relative"),
            ):
                with self.subTest(argv=argv):
                    err = io.StringIO()
                    with redirect_stderr(err):
                        rc = cli.main(argv)
                    self.assertEqual(rc, 2)

    def test_wrong_flags_rejected(self):
        for argv in (
            [
                "stage-generation",
                "--setup",
                "a.json",
                "--store-root",
                "/srv/x",
                "--stage-dir",
                "/srv/y",
                "--verify-native",
            ],
            [
                "verify-generation",
                "--setup",
                "a.json",
                "--store-root",
                "/srv/x",
                "--stage-dir",
                "/srv/y",
                "--execute",
            ],
        ):
            with self.subTest(argv=argv):
                err = io.StringIO()
                with (
                    redirect_stderr(err),
                    self.assertRaises(SystemExit) as ctx,
                ):
                    cli.main(argv)
                self.assertEqual(ctx.exception.code, 2)


class InterruptCliTests(unittest.TestCase):
    def test_native_and_final_archive_interrupts_emit_json(self):
        from khazlai_ctl import generation_native, generation_stage

        for phase in ("native", "final-archive", "stage-readback"):
            with self.subTest(phase=phase), tempfile.TemporaryDirectory() as tmp:
                setup = setup_profile()
                path = Path(tmp) / "setup.json"
                path.write_text(json.dumps(setup))
                stage = Path(tmp) / "stage"
                store = Path(tmp) / "store"
                actual_verify = generation_stage._verify_archive
                checks = 0

                def interrupted_check(*args, _phase=phase, _verify=actual_verify):
                    nonlocal checks
                    checks += 1
                    if _phase == "stage-readback" or checks == 2:
                        raise KeyboardInterrupt
                    return _verify(*args)

                if phase != "stage-readback":
                    generation_stage.stage_generation(
                        setup, str(store), str(stage), execute=True
                    )
                argv = (
                    stage_argv(path, store, stage, "--execute")
                    if phase == "stage-readback"
                    else verify_argv(path, store, stage, "--verify-native")
                )
                output = io.StringIO()
                with (
                    mock.patch.object(
                        generation_native,
                        "verify_native_services",
                        side_effect=KeyboardInterrupt if phase == "native" else None,
                        return_value=[],
                    ),
                    mock.patch.object(
                        generation_stage, "_verify_archive", interrupted_check
                    ),
                    redirect_stdout(output),
                ):
                    rc = cli.main([*argv, "--json"])
                report = json.loads(output.getvalue())
                self.assertEqual(rc, 130)
                self.assertEqual(report["status"], "interrupted")
                self.assertEqual(report["stage_created"], phase == "stage-readback")
                self.assertFalse(report["configuration_verified"])
                self.assertFalse(report["native_artifacts_verified"])

    def test_interrupted_phases_emit_json_130(self):
        import khazlai_ctl.generation_stage as stage_mod

        setup = setup_profile()
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "setup.json"
            path.write_text(json.dumps(setup))
            store = Path(tmp) / "store"
            stage = Path(tmp) / "stage"
            with mock.patch.object(
                stage_mod.archive,
                "open_dir",
                side_effect=KeyboardInterrupt,
            ):
                out = io.StringIO()
                with redirect_stdout(out):
                    rc = cli.main([*stage_argv(path, store, stage), "--json"])
            self.assertEqual(rc, 130)
            report = json.loads(out.getvalue())
            self.assertEqual(report["status"], "interrupted")
            self.assertFalse(report["stage_created"])
            out = io.StringIO()
            with redirect_stdout(out):
                rc = cli.main(
                    [
                        *stage_argv(path, store, stage),
                        "--execute",
                        "--json",
                    ]
                )
            self.assertEqual(rc, 0)
            with mock.patch.object(
                stage_mod,
                "_verify_archive",
                side_effect=KeyboardInterrupt,
            ):
                out = io.StringIO()
                with redirect_stdout(out):
                    rc = cli.main([*verify_argv(path, store, stage), "--json"])
            self.assertEqual(rc, 130)
            report = json.loads(out.getvalue())
            self.assertEqual(report["status"], "interrupted")


if __name__ == "__main__":
    unittest.main()
