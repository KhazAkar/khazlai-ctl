import copy
import hashlib
import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from typing import cast
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from test_generation import setup_profile, svc

from khazlai_ctl import generation_stage


def stage_pair(tmp):
    return str(Path(tmp) / "final-store"), str(Path(tmp) / "stage")


def pure_stage(setup, store, stage, **kwargs):
    with (
        mock.patch("subprocess.run") as spawned,
        mock.patch("subprocess.Popen") as popen,
        mock.patch("socket.socket") as socket_call,
    ):
        report = generation_stage.stage_generation(setup, store, stage, **kwargs)
    spawned.assert_not_called()
    popen.assert_not_called()
    socket_call.assert_not_called()
    return report


def pure_verify(setup, store, stage, **kwargs):
    with (
        mock.patch("subprocess.run") as spawned,
        mock.patch("subprocess.Popen") as popen,
        mock.patch("socket.socket") as socket_call,
    ):
        report = generation_stage.verify_generation(setup, store, stage, **kwargs)
    spawned.assert_not_called()
    popen.assert_not_called()
    socket_call.assert_not_called()
    return report


class StagePreviewTests(unittest.TestCase):
    def test_preview_is_inert(self):
        with tempfile.TemporaryDirectory() as tmp:
            store, stage = stage_pair(tmp)
            before = sorted(Path(tmp).iterdir())
            report = pure_stage(setup_profile(), store, stage)
            self.assertEqual(report["status"], "planned")
            self.assertEqual(report["operation"], "stage_generation")
            self.assertFalse(report["execute"])
            self.assertFalse(report["stage_created"])
            self.assertFalse(report["writes_files"])
            self.assertFalse(report["configuration_verified"])
            self.assertEqual(sorted(Path(tmp).iterdir()), before)
            self.assertEqual(report["errors"], [])
            self.assertEqual(len(report["generation_id"]), 64)
            self.assertEqual(len(report["expected_manifest_sha256"]), 64)

    def test_preview_blocked_when_leaf_or_parent_missing(self):
        with tempfile.TemporaryDirectory() as tmp:
            store, stage = stage_pair(tmp)
            Path(stage).mkdir()
            report = pure_stage(setup_profile(), store, stage)
            self.assertEqual(report["status"], "blocked")
            report = pure_stage(setup_profile(), store, str(Path(tmp) / "none/x"))
            self.assertEqual(report["status"], "blocked")

    def test_execute_flag_strict(self):
        with tempfile.TemporaryDirectory() as tmp:
            store, stage = stage_pair(tmp)
            for bad in (1, "yes", None):
                with (
                    self.subTest(execute=bad),
                    self.assertRaises(TypeError),
                ):
                    generation_stage.stage_generation(
                        setup_profile(),
                        store,
                        stage,
                        execute=cast(bool, bad),
                    )
            with self.assertRaises((ValueError, TypeError)):
                generation_stage.stage_generation(setup_profile(), store, "relative")

    def test_blocked_setup_stages_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            store, stage = stage_pair(tmp)
            setup = setup_profile()
            svc(setup, "worker")["admission"] = {
                "required": True,
                "listen": {"host": "127.0.0.1", "port": 19002},
            }
            report = pure_stage(setup, store, stage, execute=True)
            self.assertEqual(report["status"], "blocked")
            self.assertFalse(report["stage_created"])
            self.assertFalse(Path(stage).exists())


class StageExecuteTests(unittest.TestCase):
    def _staged(self, tmp):
        store, stage = stage_pair(tmp)
        report = pure_stage(setup_profile(), store, stage, execute=True)
        return store, stage, report

    def test_archive_layout(self):
        with tempfile.TemporaryDirectory() as tmp:
            store, stage, report = self._staged(tmp)
            self.assertEqual(report["status"], "staged_configuration")
            self.assertTrue(report["stage_created"])
            self.assertTrue(report["writes_files"])
            self.assertTrue(report["configuration_verified"])
            self.assertFalse(Path(store).exists())
            root = Path(stage)
            self.assertEqual(oct(root.stat().st_mode & 0o777), "0o700")
            names = sorted(p.name for p in root.iterdir())
            self.assertEqual(names, ["blobs", "manifest.json"])
            blobs = root / "blobs"
            self.assertEqual(oct(blobs.stat().st_mode & 0o777), "0o700")
            blob_names = sorted(p.name for p in blobs.iterdir())
            self.assertEqual(len(blob_names), 6)
            for name in blob_names:
                blob = blobs / name
                self.assertTrue(blob.is_file())
                self.assertFalse(os.access(blob, os.X_OK))
                self.assertEqual(oct(blob.stat().st_mode & 0o777), "0o600")
                for ext in (".service", ".container", ".target"):
                    self.assertNotIn(ext, name)
                self.assertEqual(len(name), 64)
            manifest = json.loads((root / "manifest.json").read_text())
            self.assertEqual(manifest["kind"], "staged_ai_configuration")
            self.assertEqual(manifest["generation_id"], report["generation_id"])
            self.assertEqual(len(manifest["files"]), 6)
            for entry in manifest["files"]:
                self.assertEqual(set(entry), {"path", "sha256", "mode"})
                self.assertEqual(entry["mode"], "0644")
                blob = blobs / entry["sha256"]
                self.assertEqual(
                    hashlib.sha256(blob.read_bytes()).hexdigest(),
                    entry["sha256"],
                )
            for entry in report["files"]:
                self.assertEqual(set(entry), {"path", "blob", "sha256", "mode"})
                self.assertTrue(entry["blob"].startswith(str(root) + "/blobs/"))
            canonical = (
                json.dumps(
                    manifest,
                    sort_keys=True,
                    indent=2,
                    ensure_ascii=False,
                    allow_nan=False,
                )
                + "\n"
            ).encode("utf-8")
            self.assertEqual(
                hashlib.sha256(canonical).hexdigest(),
                report["expected_manifest_sha256"],
            )

    def test_verify_good(self):
        with tempfile.TemporaryDirectory() as tmp:
            store, stage, _ = self._staged(tmp)
            report = pure_verify(setup_profile(), store, stage)
            self.assertEqual(report["status"], "configuration_verified")
            self.assertTrue(report["configuration_verified"])
            self.assertFalse(report["execute"])
            self.assertFalse(report["stage_created"])
            self.assertFalse(report["writes_files"])
            self.assertFalse(report["native_artifacts_checked"])
            self.assertFalse(report["payloads_verified"])

    def test_verify_uses_supplied_setup_not_archive_claims(self):
        with tempfile.TemporaryDirectory() as tmp:
            store, stage, _ = self._staged(tmp)
            tuned = setup_profile()
            svc(tuned, "worker")["settings"]["models"]["chat"]["context_size"] = 8192
            report = pure_verify(tuned, store, stage)
            self.assertEqual(report["status"], "failed")
            other_store = str(Path(tmp) / "other-store")
            report = pure_verify(setup_profile(), other_store, stage)
            self.assertEqual(report["status"], "failed")

    def test_tamper_cases_fail(self):
        with tempfile.TemporaryDirectory() as tmp:
            store, stage, _ = self._staged(tmp)
            root = Path(stage)
            blob = next((root / "blobs").iterdir())
            blob.write_bytes(b"tampered")
            report = pure_verify(setup_profile(), store, stage)
            self.assertEqual(report["status"], "failed")
            self.assertFalse(report["configuration_verified"])
            report = pure_stage(setup_profile(), store, stage, execute=True)
            self.assertEqual(report["status"], "blocked")

    def test_missing_and_extra_entries_fail(self):

        with tempfile.TemporaryDirectory() as tmp:
            store, stage = stage_pair(tmp)
            root = Path(stage)

            def remove_blob():
                next((root / "blobs").iterdir()).unlink()

            for label, mutate in (
                ("manifest-missing", lambda: (root / "manifest.json").unlink()),
                ("blob-missing", lambda: remove_blob()),
                ("extra-file", lambda: (root / "extra.service").write_text("x")),
                ("extra-blob", lambda: (root / "blobs" / ("f" * 64)).write_text("x")),
                ("extra-subdir", lambda: (root / "blobs" / "sub").mkdir()),
            ):
                with self.subTest(case=label):
                    pure_stage(setup_profile(), store, stage, execute=True)
                    mutate()
                    report = pure_verify(setup_profile(), store, stage)
                    self.assertEqual(report["status"], "failed")
                    shutil.rmtree(root)

    def test_mode_and_special_files_fail(self):
        with tempfile.TemporaryDirectory() as tmp:
            store, stage = stage_pair(tmp)
            pure_stage(setup_profile(), store, stage, execute=True)
            root = Path(stage)
            blob = next((root / "blobs").iterdir())
            blob.chmod(0o644)
            report = pure_verify(setup_profile(), store, stage)
            self.assertEqual(report["status"], "failed")
            blob.chmod(0o600)
            outside = Path(tmp) / "outside-hardlink"
            os.link(blob, outside)
            report = pure_verify(setup_profile(), store, stage)
            self.assertEqual(report["status"], "failed")
            outside.unlink()
            target = blob.resolve()
            blob.unlink()
            os.mkfifo(blob)
            report = pure_verify(setup_profile(), store, stage)
            self.assertEqual(report["status"], "failed")
            blob.unlink()
            blob.symlink_to(target)
            report = pure_verify(setup_profile(), store, stage)
            self.assertEqual(report["status"], "failed")

    def test_permuted_input_same_bytes(self):
        with tempfile.TemporaryDirectory() as tmp:
            store, stage = stage_pair(tmp)
            first = pure_stage(setup_profile(), store, stage, execute=True)
            manifest = (Path(stage) / "manifest.json").read_bytes()
            permuted = setup_profile()
            permuted["services"] = list(reversed(permuted["services"]))
            permuted["models"] = list(reversed(permuted["models"]))
            permuted["routes"] = list(reversed(permuted["routes"]))
            stage2 = str(Path(tmp) / "stage2")
            second = pure_stage(permuted, store, stage2, execute=True)
            self.assertEqual(
                manifest,
                (Path(stage2) / "manifest.json").read_bytes(),
            )
            self.assertEqual(
                first["expected_manifest_sha256"],
                second["expected_manifest_sha256"],
            )

    def test_overlap_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            store, _stage = stage_pair(tmp)
            for bad_stage in (
                store,
                store + "/inner",
                str(Path(store).parent),
            ):
                with (
                    self.subTest(stage=bad_stage),
                    self.assertRaises(ValueError),
                ):
                    generation_stage.stage_generation(setup_profile(), store, bad_stage)
            with self.assertRaises(ValueError):
                generation_stage.stage_generation(
                    setup_profile(), store, "/srv/example/models"
                )

    def test_write_failure_preserves_partial(self):
        with tempfile.TemporaryDirectory() as tmp:
            store, stage = stage_pair(tmp)
            real_write = os.write
            calls = []

            def flaky(fd, data):
                calls.append(fd)
                if len(calls) > 1:
                    raise OSError("injected write failure")
                return real_write(fd, data)

            with mock.patch("os.write", flaky):
                report = pure_stage(setup_profile(), store, stage, execute=True)
            self.assertEqual(report["status"], "failed")
            self.assertTrue(report["stage_created"])
            self.assertTrue(Path(stage).exists())
            self.assertTrue(report["errors"])

    def test_interrupted_write(self):
        with tempfile.TemporaryDirectory() as tmp:
            store, stage = stage_pair(tmp)
            with mock.patch("os.write", side_effect=KeyboardInterrupt):
                report = pure_stage(setup_profile(), store, stage, execute=True)
            self.assertEqual(report["status"], "interrupted")
            self.assertTrue(Path(stage).exists())

    def test_fd_closure_on_success_and_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            store, stage = stage_pair(tmp)
            fd_dir = Path("/proc/self/fd")
            if not fd_dir.exists():
                self.skipTest("procfs unavailable")
            baseline = len(list(fd_dir.iterdir()))
            pure_stage(setup_profile(), store, stage, execute=True)
            pure_verify(setup_profile(), store, stage)
            with mock.patch("os.write", side_effect=OSError("x")):
                pure_stage(
                    setup_profile(),
                    store,
                    str(Path(tmp) / "s2"),
                    execute=True,
                )
            pure_verify(setup_profile(), store, str(Path(tmp) / "nope"))
            self.assertEqual(len(list(fd_dir.iterdir())), baseline)


class StageFaultInjectionTests(unittest.TestCase):
    def test_zero_write_fails_without_spin(self):
        with tempfile.TemporaryDirectory() as tmp:
            store, stage = stage_pair(tmp)
            calls = []

            def zero(fd, data):
                calls.append(1)
                if len(calls) > 50:
                    raise AssertionError("write loop spun")
                return 0

            with mock.patch("os.write", zero):
                report = pure_stage(setup_profile(), store, stage, execute=True)
            self.assertEqual(report["status"], "failed")
            self.assertTrue(report["stage_created"])
            self.assertTrue(report["writes_files"])
            self.assertIn("no progress", report["errors"][0]["message"])

    def test_short_writes_complete(self):
        with tempfile.TemporaryDirectory() as tmp:
            store, stage = stage_pair(tmp)
            real = os.write

            def partial(fd, data):
                return real(fd, data[: max(1, len(data) // 3)])

            with mock.patch("os.write", partial):
                report = pure_stage(setup_profile(), store, stage, execute=True)
            self.assertEqual(report["status"], "staged_configuration")

    def test_fsync_failures_fail_and_close(self):
        fd_dir = Path("/proc/self/fd")
        real_fsync = os.fsync
        blob_count = len(
            {
                item["sha256"]
                for item in generation_stage.generate_stack(
                    setup_profile(), "/srv/test-store"
                )["files"]
            }
        )
        for position in range(1, blob_count + 5):
            with (
                self.subTest(position=position),
                tempfile.TemporaryDirectory() as tmp,
            ):
                store, stage = stage_pair(tmp)
                calls = []

                def flaky(fd, _calls=calls, _pos=position, _real=real_fsync):
                    _calls.append(fd)
                    if len(_calls) == _pos:
                        raise OSError("injected fsync")
                    return _real(fd)

                baseline = len(list(fd_dir.iterdir())) if fd_dir.exists() else None
                with mock.patch("os.fsync", flaky):
                    report = pure_stage(setup_profile(), store, stage, execute=True)
                self.assertEqual(len(calls), position)
                self.assertEqual(report["status"], "failed")
                self.assertTrue(report["stage_created"])
                if baseline is not None:
                    self.assertEqual(len(list(fd_dir.iterdir())), baseline)

    def test_interrupt_before_mkdir_not_created(self):
        with tempfile.TemporaryDirectory() as tmp:
            store, stage = stage_pair(tmp)
            with mock.patch("os.mkdir", side_effect=KeyboardInterrupt):
                report = pure_stage(setup_profile(), store, stage, execute=True)
            self.assertEqual(report["status"], "interrupted")
            self.assertFalse(report["stage_created"])
            self.assertFalse(report["writes_files"])

    def test_interrupt_during_readback(self):
        with tempfile.TemporaryDirectory() as tmp:
            store, stage = stage_pair(tmp)
            with mock.patch.object(
                generation_stage,
                "_verify_archive",
                side_effect=KeyboardInterrupt,
            ):
                report = pure_stage(setup_profile(), store, stage, execute=True)
            self.assertEqual(report["status"], "interrupted")
            self.assertTrue(report["stage_created"])
            self.assertFalse(report["configuration_verified"])
            self.assertTrue(Path(stage).exists())

    def test_preview_interrupt(self):
        with tempfile.TemporaryDirectory() as tmp:
            store, stage = stage_pair(tmp)
            with mock.patch.object(
                generation_stage.archive,
                "open_dir",
                side_effect=KeyboardInterrupt,
            ):
                report = pure_stage(setup_profile(), store, stage)
            self.assertEqual(report["status"], "interrupted")
            self.assertFalse(report["stage_created"])

    def test_creation_flags_do_not_adopt_a_competing_directory(self):
        with tempfile.TemporaryDirectory() as tmp:
            store, stage = stage_pair(tmp)
            real_mkdir = os.mkdir

            def competing(name, mode=0o777, *, dir_fd=None):
                real_mkdir(name, mode, dir_fd=dir_fd)
                raise FileExistsError("created by another writer")

            with mock.patch("os.mkdir", competing):
                report = pure_stage(setup_profile(), store, stage, execute=True)
            self.assertEqual(report["status"], "blocked")
            self.assertFalse(report["stage_created"])
            self.assertFalse(report["writes_files"])
            self.assertTrue(Path(stage).is_dir())

    def test_root_open_failure_retains_creation_flags(self):
        with tempfile.TemporaryDirectory() as tmp:
            store, stage = stage_pair(tmp)
            real_open = os.open

            def denied(path, flags, mode=0o777, *, dir_fd=None):
                if path == "stage" and dir_fd is not None:
                    raise PermissionError("injected root open failure")
                return real_open(path, flags, mode, dir_fd=dir_fd)

            with mock.patch("os.open", denied):
                report = pure_stage(setup_profile(), store, stage, execute=True)
            self.assertEqual(report["status"], "failed")
            self.assertTrue(report["stage_created"])
            self.assertTrue(report["writes_files"])
            self.assertTrue(Path(stage).is_dir())

    def test_parent_replacement_does_not_redirect_writes(self):
        with tempfile.TemporaryDirectory() as tmp:
            parent = Path(tmp) / "parent"
            parent.mkdir()
            outside = Path(tmp) / "outside"
            outside.mkdir()
            moved = Path(tmp) / "moved"
            stage = str(parent / "stage")
            store = str(Path(tmp) / "store")
            real_mkdir = generation_stage.archive.mkdir_child

            def replace_parent(parent_fd, name):
                parent.rename(moved)
                parent.symlink_to(outside, target_is_directory=True)
                return real_mkdir(parent_fd, name)

            with mock.patch.object(
                generation_stage.archive, "mkdir_child", replace_parent
            ):
                report = pure_stage(setup_profile(), store, stage, execute=True)
            self.assertEqual(report["status"], "failed")
            self.assertTrue(report["stage_created"])
            self.assertEqual(list(outside.iterdir()), [])
            self.assertTrue((moved / "stage" / "manifest.json").is_file())

    def test_files_index_present_on_preview_and_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            store, stage = stage_pair(tmp)
            report = pure_stage(setup_profile(), store, stage)
            self.assertEqual(report["status"], "planned")
            self.assertEqual(len(report["files"]), 6)
            for entry in report["files"]:
                self.assertEqual(set(entry), {"path", "blob", "sha256", "mode"})
            Path(stage).mkdir()
            report = pure_stage(setup_profile(), store, stage, execute=True)
            self.assertEqual(report["status"], "blocked")
            self.assertEqual(len(report["files"]), 6)

    def test_dedup_single_blob_two_logical_paths(self):
        with tempfile.TemporaryDirectory() as tmp:
            store, stage = stage_pair(tmp)
            setup = setup_profile()
            clone = copy.deepcopy(svc(setup, "worker"))
            clone["id"] = "worker-copy"
            clone["depends_on"] = ["worker"]
            clone["listen"] = {"host": "127.0.0.1", "port": 19003}
            setup["services"].append(clone)
            setup["routes"].append(
                {
                    "name": "assistant-copy",
                    "service": "worker-copy",
                    "model": "chat",
                    "via": "gateway",
                }
            )
            report = pure_stage(setup, store, stage, execute=True)
            self.assertEqual(report["status"], "staged_configuration")
            manifest = json.loads((Path(stage) / "manifest.json").read_text())
            worker_cfg = next(
                f
                for f in manifest["files"]
                if "/worker/" in f["path"] and f["path"].endswith(".ini")
            )
            copy_cfg = next(
                f
                for f in manifest["files"]
                if "/worker-copy/" in f["path"] and f["path"].endswith(".ini")
            )
            self.assertEqual(worker_cfg["sha256"], copy_cfg["sha256"])
            blob_names = {p.name for p in (Path(stage) / "blobs").iterdir()}
            self.assertEqual(
                len(blob_names),
                len({f["sha256"] for f in manifest["files"]}),
            )

    def test_input_setup_untouched(self):
        with tempfile.TemporaryDirectory() as tmp:
            store, stage = stage_pair(tmp)
            setup = setup_profile()
            snapshot = copy.deepcopy(setup)
            pure_stage(setup, store, stage, execute=True)
            pure_verify(setup, store, stage)
            self.assertEqual(setup, snapshot)

    def test_default_verify_reads_only_archive(self):
        with tempfile.TemporaryDirectory() as tmp:
            store, stage = stage_pair(tmp)
            pure_stage(setup_profile(), store, stage, execute=True)
            opened = []
            real_open = os.open

            def audit(path, flags, mode=0o777, *, dir_fd=None):
                if not flags & os.O_DIRECTORY:
                    base = (
                        os.readlink(f"/proc/self/fd/{dir_fd}")
                        if dir_fd is not None
                        else os.getcwd()
                    )
                    opened.append(
                        os.path.normpath(os.path.join(base, os.fsdecode(path)))
                    )
                if dir_fd is None:
                    return real_open(path, flags, mode)
                return real_open(path, flags, mode, dir_fd=dir_fd)

            with mock.patch("os.open", audit):
                report = pure_verify(setup_profile(), store, stage)
            self.assertEqual(report["status"], "configuration_verified")
            expected = {str(Path(stage) / "manifest.json")}
            expected.update(str(path) for path in (Path(stage) / "blobs").iterdir())
            self.assertEqual(set(opened), expected)

    def test_blobs_dir_swap_detected(self):
        with tempfile.TemporaryDirectory() as tmp:
            store, stage = stage_pair(tmp)
            pure_stage(setup_profile(), store, stage, execute=True)
            root = Path(stage)
            good = root / "blobs"
            renamed = Path(tmp) / "blobs-away"
            real_read = generation_stage.archive.read_blob
            swapped = False

            def swap_after_read(directory, name, size):
                nonlocal swapped
                result = real_read(directory, name, size)
                if name != "manifest.json" and not swapped:
                    swapped = True
                    good.rename(renamed)
                    good.mkdir(mode=0o700)
                return result

            with mock.patch.object(
                generation_stage.archive, "read_blob", swap_after_read
            ):
                report = pure_verify(setup_profile(), store, stage)
            self.assertTrue(swapped)
            self.assertEqual(report["status"], "failed")
            self.assertFalse(report["configuration_verified"])

    def test_root_replacement_detected(self):
        with tempfile.TemporaryDirectory() as tmp:
            store, stage = stage_pair(tmp)
            pure_stage(setup_profile(), store, stage, execute=True)
            root = Path(stage)
            real = generation_stage.archive.read_blob

            def swap_on_manifest(dir_fd, name, size):
                result = real(dir_fd, name, size)
                if name == "manifest.json":
                    away = Path(tmp) / "stage-away"
                    root.rename(away)
                    root.mkdir(mode=0o700)
                    shutil.copytree(away, root, dirs_exist_ok=True)
                return result

            with mock.patch.object(
                generation_stage.archive, "read_blob", swap_on_manifest
            ):
                report = pure_verify(setup_profile(), store, stage)
            self.assertEqual(report["status"], "failed")

    def test_changes_after_initial_checks_are_detected(self):
        for case in ("root-mode", "blobs-mode", "extra-entry", "earlier-blob"):
            with self.subTest(case=case), tempfile.TemporaryDirectory() as tmp:
                store, stage = stage_pair(tmp)
                pure_stage(setup_profile(), store, stage, execute=True)
                root = Path(stage)
                names = sorted(path.name for path in (root / "blobs").iterdir())
                real_read = generation_stage.archive.read_blob

                def change_after_check(
                    directory,
                    name,
                    size,
                    _real=real_read,
                    _case=case,
                    _root=root,
                    _names=names,
                ):
                    result = _real(directory, name, size)
                    if name == "manifest.json":
                        if _case == "root-mode":
                            _root.chmod(0o755)
                        elif _case == "blobs-mode":
                            (_root / "blobs").chmod(0o755)
                        elif _case == "extra-entry":
                            (_root / "late-entry").write_bytes(b"x")
                    if name == _names[-1] and _case == "earlier-blob":
                        first = _root / "blobs" / _names[0]
                        first.write_bytes(b"x" * first.stat().st_size)
                    return result

                with mock.patch.object(
                    generation_stage.archive, "read_blob", change_after_check
                ):
                    report = pure_verify(setup_profile(), store, stage)
                self.assertEqual(report["status"], "failed", report)
                self.assertFalse(report["configuration_verified"])

    def test_manifest_content_rechecked_not_trusted(self):
        with tempfile.TemporaryDirectory() as tmp:
            store, stage = stage_pair(tmp)
            pure_stage(setup_profile(), store, stage, execute=True)
            root = Path(stage)
            manifest = json.loads((root / "manifest.json").read_text())
            original = manifest["files"][0]["path"]
            manifest["files"][0]["path"] = original.replace("services", "servicez", 1)
            self.assertNotEqual(manifest["files"][0]["path"], original)
            record = (
                json.dumps(
                    manifest,
                    sort_keys=True,
                    indent=2,
                    ensure_ascii=False,
                    allow_nan=False,
                )
                + chr(10)
            ).encode()
            blob = root / "blobs" / manifest["files"][0]["sha256"]
            (root / "manifest.json").unlink()
            (root / "manifest.json").write_bytes(record)
            (root / "manifest.json").chmod(0o600)
            self.assertTrue(blob.exists())
            report = pure_verify(setup_profile(), store, stage)
            self.assertEqual(report["status"], "failed")
            self.assertIn("content mismatch", report["errors"][0]["message"])


if __name__ == "__main__":
    unittest.main()
