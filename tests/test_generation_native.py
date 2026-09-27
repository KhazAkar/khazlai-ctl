import copy
import hashlib
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from typing import cast
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from test_artifacts import closure_fixture
from test_elf_reader import pin
from test_generation import mdl, setup_profile, svc
from test_generation_stage import pure_verify
from test_stack_cli import toml_document

from khazlai_ctl import generation_stage


def manifest_entry(manifest):
    return manifest["entrypoints"][0]


def attach_manifests(test, setup, tmp):
    manifest = closure_fixture(test)
    manifest_bytes = json.dumps(manifest).encode("utf-8")
    manifest_path = Path(tmp) / "worker-manifest.json"
    manifest_path.write_bytes(manifest_bytes)
    digest = hashlib.sha256(manifest_bytes).hexdigest()
    worker = svc(setup, "worker")
    worker["payload"]["executable"] = manifest_entry(manifest)
    worker["payload"]["artifact_manifest"] = str(manifest_path)
    worker["payload"]["artifact_manifest_sha256"] = digest
    worker["settings"]["library_path"] = list(manifest["library_path"])
    image = svc(setup, "image-service")
    image_path = Path(tmp) / "image-manifest.json"
    image_path.write_bytes(manifest_bytes)
    image["payload"]["executable"] = manifest_entry(manifest)
    image["payload"]["artifact_manifest"] = str(image_path)
    image["payload"]["artifact_manifest_sha256"] = digest
    image["settings"]["library_path"] = list(manifest["library_path"])
    return manifest


def stage_native(test, tmp):
    store = str(Path(tmp) / "store")
    stage = str(Path(tmp) / "stage")
    setup = setup_profile()
    manifest = attach_manifests(test, setup, tmp)
    report = generation_stage.stage_generation(setup, store, stage, execute=True)
    assert report["status"] == "staged_configuration", report
    return setup, store, stage, manifest


def rewrite_worker_manifest(setup, tmp, mutate):
    path = Path(svc(setup, "worker")["payload"]["artifact_manifest"])
    manifest = json.loads(path.read_text())
    mutate(manifest)
    raw = json.dumps(manifest).encode("utf-8")
    target = Path(tmp) / "worker-2.json"
    target.write_bytes(raw)
    svc(setup, "worker")["payload"]["artifact_manifest"] = str(target)
    svc(setup, "worker")["payload"]["artifact_manifest_sha256"] = hashlib.sha256(
        raw
    ).hexdigest()


def restage(setup, tmp, suffix="2"):
    store = str(Path(tmp) / ("store" + suffix))
    stage = str(Path(tmp) / ("stage" + suffix))
    report = generation_stage.stage_generation(setup, store, stage, execute=True)
    assert report["status"] == "staged_configuration", report
    return store, stage


def worker_report(report):
    return next(
        item for item in report["native_verification"] if item["service"] == "worker"
    )


class NativeHappyPathTests(unittest.TestCase):
    def test_json_native_verified(self):
        with tempfile.TemporaryDirectory() as tmp:
            setup, store, stage, _ = stage_native(self, tmp)
            report = pure_verify(setup, store, stage, verify_native=True)
            self.assertEqual(report["status"], "native_artifacts_verified")
            self.assertTrue(report["configuration_verified"])
            for item in report["native_verification"]:
                self.assertEqual(item["status"], "verified")
                self.assertTrue(item["manifest_sha256_verified"])
                self.assertTrue(item["manifest_binding_verified"])
                self.assertEqual(item["artifact_verification"]["status"], "verified")
            self.assertFalse(report["payloads_verified"])

    def test_toml_native_verified(self):
        with tempfile.TemporaryDirectory() as tmp:
            setup, store, stage, manifest = stage_native(self, tmp)
            toml_bytes = toml_document(manifest).encode("utf-8")
            toml_path = Path(tmp) / "worker-manifest.toml"
            toml_path.write_bytes(toml_bytes)
            worker = svc(setup, "worker")
            worker["payload"]["artifact_manifest"] = str(toml_path)
            worker["payload"]["artifact_manifest_sha256"] = hashlib.sha256(
                toml_bytes
            ).hexdigest()
            store, stage = restage(setup, tmp, "t")
            report = generation_stage.verify_generation(
                setup, store, stage, verify_native=True
            )
            self.assertEqual(worker_report(report)["status"], "verified")

    def test_flag_off_never_loads_native(self):
        with tempfile.TemporaryDirectory() as tmp:
            setup, store, stage, _ = stage_native(self, tmp)
            with mock.patch(
                "khazlai_ctl.generation_native.verify_native_services"
            ) as native:
                report = generation_stage.verify_generation(setup, store, stage)
            native.assert_not_called()
            self.assertEqual(report["status"], "configuration_verified")
            self.assertFalse(report["native_artifacts_checked"])

    def test_bad_archive_skips_native(self):
        with tempfile.TemporaryDirectory() as tmp:
            setup, store, stage, _ = stage_native(self, tmp)
            (Path(stage) / "manifest.json").write_bytes(b"corrupt")
            with mock.patch(
                "khazlai_ctl.generation_native.verify_native_services"
            ) as native:
                report = generation_stage.verify_generation(
                    setup, store, stage, verify_native=True
                )
            native.assert_not_called()
            self.assertEqual(report["status"], "failed")
            self.assertFalse(report["configuration_verified"])


class NativeBindingTests(unittest.TestCase):
    def test_pin_mismatch_fails_before_parse_or_elf(self):
        with tempfile.TemporaryDirectory() as tmp:
            setup, store, stage, _ = stage_native(self, tmp)
            svc(setup, "worker")["payload"]["artifact_manifest_sha256"] = "0" * 64
            store, stage = restage(setup, tmp)
            from khazlai_ctl import artifacts

            with (
                mock.patch(
                    "khazlai_ctl.artifacts.verify_artifacts",
                    wraps=artifacts.verify_artifacts,
                ) as elf,
                mock.patch("json.loads", wraps=json.loads) as parse,
            ):
                report = generation_stage.verify_generation(
                    setup, store, stage, verify_native=True
                )
            worker = worker_report(report)
            self.assertEqual(worker["status"], "failed")
            self.assertFalse(worker["manifest_sha256_verified"])
            self.assertIsNone(worker["artifact_verification"])
            self.assertEqual(elf.call_count, 1)
            self.assertEqual(parse.call_count, 1)

    def test_entrypoint_not_declared_fails_binding(self):
        with tempfile.TemporaryDirectory() as tmp:
            setup, store, stage, _manifest = stage_native(self, tmp)
            (Path(tmp) / "bin").mkdir(exist_ok=True)
            extra = pin(Path(tmp) / "bin", "second-server", mode=0o755, etype=2)

            def change(doc):
                doc["files"].append(extra)
                doc["entrypoints"] = [extra["path"]]

            rewrite_worker_manifest(setup, tmp, change)
            from khazlai_ctl import artifacts
            from khazlai_ctl.artifact_manifest import validate_artifact_manifest

            validate_artifact_manifest(
                json.loads(
                    Path(
                        svc(setup, "worker")["payload"]["artifact_manifest"]
                    ).read_text()
                )
            )
            store, stage = restage(setup, tmp)
            with mock.patch(
                "khazlai_ctl.artifacts.verify_artifacts",
                wraps=artifacts.verify_artifacts,
            ) as elf:
                report = generation_stage.verify_generation(
                    setup, store, stage, verify_native=True
                )
            worker = worker_report(report)
            self.assertEqual(worker["status"], "failed")
            self.assertTrue(worker["manifest_sha256_verified"])
            self.assertFalse(worker["manifest_binding_verified"])
            self.assertIn(
                "service executable is not a manifest entrypoint", worker["errors"]
            )
            self.assertEqual(elf.call_count, 1)

    def test_library_path_order_binds(self):
        with tempfile.TemporaryDirectory() as tmp:
            setup, store, stage, manifest = stage_native(self, tmp)
            extra_lib = Path(tmp) / "extra-lib"
            extra_lib.mkdir()
            base = list(manifest["library_path"]) + [str(extra_lib)]

            def change(doc):
                doc["library_path"] = list(reversed(base))

            rewrite_worker_manifest(setup, tmp, change)
            svc(setup, "worker")["settings"]["library_path"] = base
            store, stage = restage(setup, tmp)
            report = generation_stage.verify_generation(
                setup, store, stage, verify_native=True
            )
            worker = worker_report(report)
            self.assertEqual(worker["status"], "failed")
            self.assertFalse(worker["manifest_binding_verified"])
            self.assertIsNone(worker["artifact_verification"])


class NativeFailureMatrixTests(unittest.TestCase):
    def test_manifest_path_states_fail_closed(self):
        cases = (
            "missing",
            "directory",
            "fifo",
            "symlink",
            "hardlink",
            "oversized",
            "bad-json",
            "bad-schema",
        )
        for label in cases:
            with self.subTest(case=label), tempfile.TemporaryDirectory() as tmp:
                setup, store, stage, _manifest = stage_native(self, tmp)
                mpath = Path(svc(setup, "worker")["payload"]["artifact_manifest"])
                if label == "missing":
                    mpath.unlink()
                elif label == "directory":
                    mpath.unlink()
                    mpath.mkdir()
                elif label == "fifo":
                    mpath.unlink()
                    os.mkfifo(mpath)
                elif label == "symlink":
                    target = mpath.read_bytes()
                    mpath.unlink()
                    real = Path(tmp) / "real.json"
                    real.write_bytes(target)
                    mpath.symlink_to(real)
                elif label == "hardlink":
                    os.link(mpath, Path(tmp) / "link.json")
                elif label == "oversized":
                    mpath.write_bytes(b"x" * (4 * 1024 * 1024 + 1))
                else:
                    if label == "bad-json":
                        raw = b"{invalid json"
                    else:
                        doc = json.loads(mpath.read_text())
                        doc["kind"] = "wrong"
                        raw = json.dumps(doc).encode()
                    mpath.write_bytes(raw)
                    svc(setup, "worker")["payload"]["artifact_manifest_sha256"] = (
                        hashlib.sha256(raw).hexdigest()
                    )
                    store, stage = restage(setup, tmp, "x")
                report = generation_stage.verify_generation(
                    setup, store, stage, verify_native=True
                )
                worker = worker_report(report)
                self.assertEqual(worker["status"], "failed")
                self.assertEqual(report["status"], "failed")
                self.assertTrue(report["configuration_verified"], report["errors"])

    def test_modified_elf_fails_verification(self):
        with tempfile.TemporaryDirectory() as tmp:
            setup, store, stage, manifest = stage_native(self, tmp)
            elf_path = next(
                f["path"]
                for f in manifest["files"]
                if f["path"] == manifest["entrypoints"][0]
            )
            Path(elf_path).write_bytes(Path(elf_path).read_bytes() + b"x")
            report = generation_stage.verify_generation(
                setup, store, stage, verify_native=True
            )
            worker = worker_report(report)
            self.assertEqual(worker["status"], "failed")
            self.assertTrue(worker["manifest_sha256_verified"])
            self.assertTrue(worker["manifest_binding_verified"])
            self.assertIsNotNone(worker["artifact_verification"])

    def test_unpinned_dependency_fails_closure_verification(self):
        with tempfile.TemporaryDirectory() as tmp:
            setup, _, _, _ = stage_native(self, tmp)

            def omit_library(document):
                document["files"] = [
                    entry
                    for entry in document["files"]
                    if Path(entry["path"]).name != "liba.so"
                ]

            rewrite_worker_manifest(setup, tmp, omit_library)
            store, stage = restage(setup, tmp)
            report = pure_verify(setup, store, stage, verify_native=True)
            worker = worker_report(report)
            self.assertTrue(report["configuration_verified"])
            self.assertTrue(worker["manifest_binding_verified"])
            self.assertEqual(worker["status"], "failed")
            self.assertTrue(
                any(
                    "unpinned" in error["message"]
                    for error in worker["artifact_verification"]["errors"]
                )
            )

    def test_manifest_changed_after_elf_detected(self):
        with tempfile.TemporaryDirectory() as tmp:
            setup, store, stage, _manifest = stage_native(self, tmp)
            mpath = Path(svc(setup, "worker")["payload"]["artifact_manifest"])
            from khazlai_ctl import artifacts as real_artifacts

            real_verify = real_artifacts.verify_artifacts

            calls = [0]

            def swap_after(doc):
                calls[0] += 1
                result = real_verify(doc)
                if calls[0] == 2:
                    mpath.write_bytes(b"Y" * mpath.stat().st_size)
                return result

            with mock.patch.object(real_artifacts, "verify_artifacts", swap_after):
                report = generation_stage.verify_generation(
                    setup, store, stage, verify_native=True
                )
            worker = worker_report(report)
            self.assertEqual(worker["status"], "failed")
            self.assertTrue(worker["manifest_sha256_verified"])
            self.assertTrue(worker["manifest_binding_verified"])
            self.assertIsNotNone(worker["artifact_verification"])
            self.assertIn("chang", " ".join(worker["errors"]))


class NativeProtectedTests(unittest.TestCase):
    def _audit_opened(self, fn):
        opened = []
        real_open = os.open

        def audit(path, flags, mode=0o777, *, dir_fd=None):
            if not flags & os.O_DIRECTORY:
                base = (
                    os.readlink(f"/proc/self/fd/{dir_fd}")
                    if dir_fd is not None
                    else os.getcwd()
                )
                opened.append(os.path.normpath(os.path.join(base, os.fsdecode(path))))
            if dir_fd is None:
                return real_open(path, flags, mode)
            return real_open(path, flags, mode, dir_fd=dir_fd)

        with mock.patch("os.open", audit):
            result = fn()
        return result, opened

    def test_model_alias_manifest_never_opened(self):
        with tempfile.TemporaryDirectory() as tmp:
            setup, store, stage, _ = stage_native(self, tmp)
            secret = Path(tmp) / "secret.json"
            secret.write_bytes(b"TOPSECRET")
            mdl(setup, "chat")["files"][0]["path"] = str(secret)
            svc(setup, "worker")["payload"]["artifact_manifest"] = str(secret)
            store, stage = restage(setup, tmp)
            report, opened = self._audit_opened(
                lambda: generation_stage.verify_generation(
                    setup, store, stage, verify_native=True
                )
            )
            worker = worker_report(report)
            self.assertEqual(worker["status"], "failed")
            self.assertIn("protected", " ".join(worker["errors"]))
            self.assertNotIn(str(secret), opened)

    def test_env_alias_manifest_never_opened(self):
        with tempfile.TemporaryDirectory() as tmp:
            setup, store, stage, _ = stage_native(self, tmp)
            secret = Path(tmp) / "env-secret.json"
            secret.write_bytes(b"TOPSECRET")
            svc(setup, "gateway")["environment_files"] = [str(secret)]
            svc(setup, "worker")["payload"]["artifact_manifest"] = str(secret)
            store, stage = restage(setup, tmp)
            report, opened = self._audit_opened(
                lambda: generation_stage.verify_generation(
                    setup, store, stage, verify_native=True
                )
            )
            worker = worker_report(report)
            self.assertEqual(worker["status"], "failed")
            self.assertNotIn(str(secret), opened)

    def test_symlink_alias_and_hardlink_to_target_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            setup, _store, _stage, _manifest = stage_native(self, tmp)
            target = Path(tmp) / "model.json"
            target.write_bytes(b"SECRET")
            declared = Path(tmp) / "declared-model.json"
            declared.symlink_to(target)
            mdl(setup, "chat")["files"][0]["path"] = str(declared)
            alias = Path(tmp) / "alias.json"
            alias.symlink_to(target)
            hard = Path(tmp) / "hard.json"
            os.link(target, hard)
            for i, candidate in enumerate((alias, hard)):
                local = copy.deepcopy(setup)
                svc(local, "worker")["payload"]["artifact_manifest"] = str(candidate)
                store_i, stage_i = restage(local, tmp, str(i))
                report, opened = self._audit_opened(
                    lambda s=store_i, st=stage_i, su=local: (
                        generation_stage.verify_generation(
                            su, s, st, verify_native=True
                        )
                    )
                )
                worker = worker_report(report)
                self.assertEqual(worker["status"], "failed", str(candidate))
                self.assertIn("protected", " ".join(worker["errors"]))
                self.assertNotIn(str(candidate), opened)

    def test_stage_descendant_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            setup, store, stage, _manifest = stage_native(self, tmp)
            inside = Path(tmp) / "stage2" / "blobs" / "not-a-native-artifact"
            rewrite_worker_manifest(
                setup,
                tmp,
                lambda doc: doc["files"].append(
                    {"path": str(inside), "sha256": "a" * 64}
                ),
            )
            store, stage = restage(setup, tmp)
            report, opened = self._audit_opened(
                lambda: generation_stage.verify_generation(
                    setup, store, stage, verify_native=True
                )
            )
            self.assertTrue(report["configuration_verified"])
            self.assertIn("protected", " ".join(worker_report(report)["errors"]))
            self.assertNotIn(str(inside), opened)

    def test_guard_is_refreshed_before_manifest_reread(self):
        from khazlai_ctl import artifacts, generation_native

        with tempfile.TemporaryDirectory() as tmp:
            setup, _, _, _ = stage_native(self, tmp)
            secret_ref = Path(tmp) / "external-secret.json"
            svc(setup, "gateway")["environment_files"] = [str(secret_ref)]
            store, stage = restage(setup, tmp)
            manifest_path = svc(setup, "worker")["payload"]["artifact_manifest"]
            real_verify = artifacts.verify_artifacts
            calls = 0

            def change_reference(document):
                nonlocal calls
                calls += 1
                result = real_verify(document)
                if calls == 2:
                    secret_ref.symlink_to(manifest_path)
                return result

            with (
                mock.patch.object(artifacts, "verify_artifacts", change_reference),
                mock.patch.object(
                    generation_native,
                    "_manifest_bytes",
                    wraps=generation_native._manifest_bytes,
                ) as reader,
            ):
                report = generation_stage.verify_generation(
                    setup, store, stage, verify_native=True
                )
            worker = worker_report(report)
            self.assertEqual(worker["artifact_verification"]["status"], "verified")
            self.assertEqual(worker["status"], "failed")
            self.assertIn("protected", " ".join(worker["errors"]))
            self.assertEqual(
                [call.args[0] for call in reader.call_args_list].count(manifest_path),
                1,
            )

    def test_archive_blob_hardlink_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            setup, store, stage, _manifest = stage_native(self, tmp)
            link = Path(tmp) / "link.json"
            svc(setup, "worker")["payload"]["artifact_manifest"] = str(link)
            store, stage = restage(setup, tmp)
            blob = next((Path(stage) / "blobs").iterdir())
            from khazlai_ctl import generation_native

            real_index = generation_native._protected_index

            def link_during_index(resolved_setup, stage_dir):
                if not link.exists():
                    os.link(blob, link)
                return real_index(resolved_setup, stage_dir)

            with mock.patch.object(
                generation_native, "_protected_index", link_during_index
            ):
                report = generation_stage.verify_generation(
                    setup, store, stage, verify_native=True
                )
            worker = worker_report(report)
            self.assertEqual(worker["status"], "failed")
            self.assertIn("protected", " ".join(worker["errors"]))

    def test_manifest_file_protected_alias(self):
        with tempfile.TemporaryDirectory() as tmp:
            setup, store, stage, _manifest = stage_native(self, tmp)
            secret = Path(tmp) / "model-data.json"
            secret.write_bytes(b"SECRET")
            mdl(setup, "chat")["files"][0]["path"] = str(secret)

            def change(doc):
                doc["files"][0]["path"] = str(secret)
                doc["files"][0]["sha256"] = hashlib.sha256(b"SECRET").hexdigest()

            rewrite_worker_manifest(setup, tmp, change)
            store, stage = restage(setup, tmp)
            report, opened = self._audit_opened(
                lambda: generation_stage.verify_generation(
                    setup, store, stage, verify_native=True
                )
            )
            worker = worker_report(report)
            self.assertEqual(worker["status"], "failed")
            self.assertIn("protected", " ".join(worker["errors"]))
            self.assertNotIn(str(secret), opened)

    def test_nonbool_flag_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            store, stage = str(Path(tmp) / "s"), str(Path(tmp) / "st")
            with self.assertRaises(TypeError):
                generation_stage.verify_generation(
                    setup_profile(),
                    store,
                    stage,
                    verify_native=cast(bool, "yes"),
                )


if __name__ == "__main__":
    unittest.main()
