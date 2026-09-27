import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from test_artifacts import closure_fixture, manifest
from test_elf_reader import make_dir, pin

from khazlai_ctl import cli


def toml_document(manifest_in):
    lines = [
        "schema_version = 1",
        'kind = "elf_artifact_set"',
        "entrypoints = ["
        + ", ".join(json.dumps(p) for p in manifest_in["entrypoints"])
        + "]",
        "library_path = ["
        + ", ".join(json.dumps(p) for p in manifest_in["library_path"])
        + "]",
    ]
    for record in manifest_in["files"]:
        lines.append("[[files]]")
        lines.append(f"path = {json.dumps(record['path'])}")
        lines.append(f"sha256 = {json.dumps(record['sha256'])}")
    return "\n".join(lines) + "\n"


class VerifyArtifactsCliTests(unittest.TestCase):
    def test_json_and_plain_verified(self):
        manifest_in = closure_fixture(self)
        with tempfile.TemporaryDirectory() as tmp:
            profile = Path(tmp) / "artifacts.json"
            profile.write_text(json.dumps(manifest_in))
            argv = ["verify-artifacts", "--manifest", str(profile)]
            out = io.StringIO()
            with redirect_stdout(out):
                rc = cli.main([*argv, "--json"])
            self.assertEqual(rc, 0)
            report = json.loads(out.getvalue())
            self.assertEqual(report["status"], "verified")
            self.assertEqual(report["operation"], "verify_artifacts")
            self.assertFalse(report["runtime_verified"])
            self.assertFalse(report["promotes"])
            out = io.StringIO()
            with redirect_stdout(out):
                rc = cli.main(argv)
            self.assertEqual(rc, 0)
            text = out.getvalue()
            self.assertIn("Artifact set: verified", text)
            self.assertIn("Not verified: static dependency closure", text)
            self.assertIn("No runtime verification or promotion performed", text)

    def test_failed_inspection_exits_one(self):
        manifest_in = closure_fixture(self)
        manifest_in["files"] = [
            record
            for record in manifest_in["files"]
            if not record["path"].endswith("libc.so.6")
        ]
        with tempfile.TemporaryDirectory() as tmp:
            profile = Path(tmp) / "artifacts.json"
            profile.write_text(json.dumps(manifest_in))
            argv = ["verify-artifacts", "--manifest", str(profile)]
            out = io.StringIO()
            with redirect_stdout(out):
                rc = cli.main(argv)
            self.assertEqual(rc, 1)
            text = out.getvalue()
            self.assertIn("Artifact set: failed", text)
            self.assertIn("unpinned file", text)
            out = io.StringIO()
            with redirect_stdout(out):
                rc = cli.main([*argv, "--json"])
            self.assertEqual(rc, 1)
            report = json.loads(out.getvalue())
            self.assertEqual(report["status"], "failed")
            self.assertFalse(report["promotes"])
            self.assertEqual(len(report["errors"]), 1)
            self.assertIn("unpinned", report["errors"][0]["message"])
            self.assertTrue(report["errors"][0]["path"].endswith("liba.so"))

    def test_invalid_manifest_exits_two_to_stderr(self):
        manifest_in = closure_fixture(self)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            good = root / "good.json"
            good.write_text(json.dumps(manifest_in))
            bad = root / "bad.json"
            bad.write_text(json.dumps({"kind": "elf_artifact_set"}))
            weird = root / "weird.txt"
            weird.write_text(json.dumps(manifest_in))
            broken_toml = root / "broken.toml"
            broken_toml.write_text("schema_version = [")
            for name in ("bad.json", "weird.txt", "broken.toml", "missing.json"):
                with self.subTest(manifest=name):
                    err = io.StringIO()
                    with redirect_stderr(err):
                        rc = cli.main(
                            [
                                "verify-artifacts",
                                "--manifest",
                                str(root / name),
                            ]
                        )
                    self.assertEqual(rc, 2)
                    self.assertIn("invalid artifact manifest", err.getvalue())

    def test_toml_document_matches_json_report_without_normalization(self):
        manifest_in = closure_fixture(self)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            toml_path = root / "artifacts.toml"
            toml_path.write_text(toml_document(manifest_in))
            json_path = root / "artifacts.json"
            json_path.write_text(json.dumps(manifest_in))
            reports = []
            for profile in (toml_path, json_path):
                out = io.StringIO()
                with redirect_stdout(out):
                    rc = cli.main(
                        [
                            "verify-artifacts",
                            "--manifest",
                            str(profile),
                            "--json",
                        ]
                    )
                self.assertEqual(rc, 0)
                reports.append(json.loads(out.getvalue()))
            self.assertEqual(reports[0], reports[1])
            self.assertEqual(reports[0]["status"], "verified")

    def test_symlink_loop_fails_with_parseable_report(self):
        root = make_dir(self)
        bin_dir = root / "bin"
        lib_dir = root / "lib"
        bin_dir.mkdir()
        lib_dir.mkdir()
        (lib_dir / "libloop.so").symlink_to("libloop.so")
        server = pin(bin_dir, "server", mode=0o755, needed=("libloop.so",), etype=2)
        manifest_in = manifest([server["path"]], [server], [str(lib_dir)])
        with tempfile.TemporaryDirectory() as tmp:
            profile = Path(tmp) / "artifacts.json"
            profile.write_text(json.dumps(manifest_in))
            out = io.StringIO()
            with redirect_stdout(out):
                rc = cli.main(
                    [
                        "verify-artifacts",
                        "--manifest",
                        str(profile),
                        "--json",
                    ]
                )
            self.assertEqual(rc, 1)
            report = json.loads(out.getvalue())
            self.assertEqual(report["status"], "failed")
            self.assertEqual(
                report["errors"][0]["message"],
                "cannot inspect declared artifact or dependency",
            )


if __name__ == "__main__":
    unittest.main()
