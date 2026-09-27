import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from test_verify_source import make_repo

GUARD = """
import importlib.abc, sys
BLOCKED = {
    "elftools",
    "khazlai_ctl.artifacts",
    "khazlai_ctl.artifact_manifest",
    "khazlai_ctl.elf_reader",
    "khazlai_ctl.stage",
    "khazlai_ctl.stage_snapshot",
    "khazlai_ctl.build_sandbox",
    "khazlai_ctl.startup",
}
class Blocker(importlib.abc.MetaPathFinder):
    def find_spec(self, name, path=None, target=None):
        if name in BLOCKED or name.startswith("elftools."):
            raise AssertionError("forbidden import " + name)
        return None
sys.meta_path.insert(0, Blocker())
from khazlai_ctl import cli
sys.exit(cli.main(sys.argv[1:]))
"""


def guarded_cli(args):
    return subprocess.run(
        [sys.executable, "-I", "-c", GUARD, *args],
        capture_output=True,
        timeout=60,
        check=False,
    )


class LazyImportTests(unittest.TestCase):
    def test_guard_actually_blocks_forbidden_imports(self):
        result = subprocess.run(
            [
                sys.executable,
                "-I",
                "-c",
                GUARD.replace(
                    "cli.main(sys.argv[1:])",
                    "__import__('khazlai_ctl.artifacts')",
                ),
            ],
            capture_output=True,
            timeout=60,
            check=False,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(b"forbidden import", result.stderr)

    def test_help_and_doctor_load_no_heavy_modules(self):
        for args in (["--help"], ["doctor"]):
            with self.subTest(command=args):
                result = guarded_cli(args)
                self.assertEqual(result.returncode, 0, result.stderr.decode())

    def test_plan_and_verify_source_load_no_heavy_modules(self):
        source, manifest = make_repo(self, channel="nightly", tag=None)
        from test_stack_plan import stack_profile

        with tempfile.TemporaryDirectory() as tmp:
            profile = Path(tmp) / "profile.json"
            profile.write_text(json.dumps(manifest))
            stack = Path(tmp) / "stack.json"
            stack.write_text(json.dumps(stack_profile()))
            stack_old = Path(tmp) / "stack-old.json"
            stack_old.write_text(json.dumps(stack_profile()))
            from test_generation import setup_profile

            setup_file = Path(tmp) / "setup.json"
            setup_file.write_text(json.dumps(setup_profile()))
            for args in (
                [
                    "plan",
                    "--profile",
                    str(profile),
                    "--source-dir",
                    "/src",
                    "--build-dir",
                    "/build",
                ],
                [
                    "verify-source",
                    "--profile",
                    str(profile),
                    "--source-dir",
                    str(source),
                ],
                ["plan-stack", "--profile", str(stack)],
                ["compare", "--help"],
                [
                    "compare",
                    "--current",
                    str(stack_old),
                    "--candidate",
                    str(stack),
                    "--service",
                    "worker",
                ],
                [
                    "generate",
                    "--setup",
                    str(setup_file),
                    "--store-root",
                    str(Path(tmp) / "store"),
                ],
                [
                    "stage-generation",
                    "--setup",
                    str(setup_file),
                    "--store-root",
                    str(Path(tmp) / "store"),
                    "--stage-dir",
                    str(Path(tmp) / "stage-preview"),
                ],
                [
                    "stage-generation",
                    "--setup",
                    str(setup_file),
                    "--store-root",
                    str(Path(tmp) / "store"),
                    "--stage-dir",
                    str(Path(tmp) / "stage"),
                    "--execute",
                ],
                ["stage-generation", "--help"],
                ["verify-generation", "--help"],
                [
                    "publish-generation",
                    "--setup",
                    str(setup_file),
                    "--store-root",
                    str(Path(tmp) / "store"),
                    "--stage-dir",
                    str(Path(tmp) / "stage"),
                ],
                [
                    "publish-generation",
                    "--setup",
                    str(setup_file),
                    "--store-root",
                    str(Path(tmp) / "store"),
                    "--stage-dir",
                    str(Path(tmp) / "stage"),
                    "--execute",
                ],
                [
                    "verify-store",
                    "--setup",
                    str(setup_file),
                    "--store-root",
                    str(Path(tmp) / "store"),
                ],
                ["publish-generation", "--help"],
                ["verify-store", "--help"],
                ["preflight", "--help"],
                ["apply", "--help"],
                ["rollback", "--help"],
                ["stop", "--help"],
                ["recover", "--help"],
                ["status", "--help"],
                ["logs", "--help"],
                [
                    "verify-generation",
                    "--setup",
                    str(setup_file),
                    "--store-root",
                    str(Path(tmp) / "store"),
                    "--stage-dir",
                    str(Path(tmp) / "stage"),
                ],
            ):
                with self.subTest(command=args[0]):
                    result = guarded_cli(args)
                    self.assertEqual(result.returncode, 0, result.stderr.decode())
            probe = subprocess.run(
                [
                    sys.executable,
                    "-I",
                    "-c",
                    GUARD.replace(
                        "sys.exit(cli.main(sys.argv[1:]))",
                        "cli.main(sys.argv[1:]); "
                        "assert 'khazlai_ctl.stack_changes' not in sys.modules, "
                        "'plan-stack must not import compare machinery'",
                    ),
                    "plan-stack",
                    "--profile",
                    str(stack),
                ],
                capture_output=True,
                timeout=60,
                check=False,
            )
            self.assertEqual(probe.returncode, 0, probe.stderr.decode())


if __name__ == "__main__":
    unittest.main()
