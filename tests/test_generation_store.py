import fcntl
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

from khazlai_ctl import (
    generation_stage,
    generation_store,
    store_layout,
)


def staged(tmp):
    store = str(Path(tmp) / "store")
    stage = str(Path(tmp) / "stage")
    generation_stage.stage_generation(setup_profile(), store, stage, execute=True)
    return setup_profile(), store, stage


def publish(setup, store, stage, **kwargs):
    return generation_store.publish_generation(setup, store, stage, **kwargs)


def publish_ok(setup, store, stage):
    report = publish(setup, store, stage, execute=True)
    assert report["status"] == "published_configuration", report
    return report


class PublishPreviewTests(unittest.TestCase):
    def test_preview_pure_and_planned(self):
        with tempfile.TemporaryDirectory() as tmp:
            setup, store, stage = staged(tmp)
            before = sorted(p.name for p in Path(tmp).iterdir())
            with (
                mock.patch("subprocess.run") as spawned,
                mock.patch("socket.socket") as socket_call,
                mock.patch("ctypes.CDLL", side_effect=AssertionError("no ctypes")),
            ):
                report = publish(setup, store, stage)
            self.assertEqual(report["status"], "planned")
            self.assertFalse(report["writes_files"])
            self.assertFalse(report["store_created"])
            self.assertFalse(report["generation_published"])
            self.assertTrue(report["archive_verified"])
            self.assertEqual(sorted(p.name for p in Path(tmp).iterdir()), before)
            self.assertEqual(len(report["services"]), 3)
            for entry in report["services"]:
                self.assertEqual(entry["action"], "create")
                self.assertEqual(len(entry["revision"]), 64)
            spawned.assert_not_called()
            socket_call.assert_not_called()

    def test_preview_rejects_bad_archive(self):
        with tempfile.TemporaryDirectory() as tmp:
            setup, store, stage = staged(tmp)
            (Path(stage) / "manifest.json").write_bytes(b"corrupt")
            report = publish(setup, store, stage, execute=True)
            self.assertEqual(report["status"], "failed")
            self.assertFalse(report["archive_verified"])
            self.assertFalse(report["store_created"])
            self.assertFalse(Path(store).exists())

    def test_blocked_setup_no_io(self):
        with tempfile.TemporaryDirectory() as tmp:
            setup = setup_profile()
            svc(setup, "worker")["admission"] = {
                "required": True,
                "listen": {"host": "192.0.2.1", "port": 19099},
            }
            store = str(Path(tmp) / "store")
            stage = str(Path(tmp) / "stage")
            generation_stage.stage_generation(
                setup_profile(), store, stage, execute=True
            )
            report = publish(setup, store, stage, execute=True)
            self.assertEqual(report["status"], "blocked")
            self.assertFalse(Path(store).exists())

    def test_overlap_invalid(self):
        with tempfile.TemporaryDirectory() as tmp:
            setup, store, stage = staged(tmp)
            for bad in (
                (str(Path(tmp) / "stage"), stage),
                (store, str(Path(tmp))),
                ("/srv/example", stage),
            ):
                with (
                    self.subTest(bad=bad),
                    self.assertRaises(ValueError),
                ):
                    generation_store.publish_generation(setup, bad[0], bad[1])
            with self.assertRaises(TypeError):
                generation_store.publish_generation(
                    setup, store, stage, execute=cast(bool, "yes")
                )


class PublishExecuteTests(unittest.TestCase):
    def test_publish_fresh_store(self):
        with tempfile.TemporaryDirectory() as tmp:
            setup, store, stage = staged(tmp)
            report = publish_ok(setup, store, stage)
            self.assertEqual(report["status"], "published_configuration")
            self.assertTrue(report["store_created"])
            self.assertTrue(report["generation_published"])
            self.assertTrue(report["store_verified"])
            self.assertTrue(report["writes_files"])
            self.assertIsNone(report["initialization_dir"])
            self.assertIsNotNone(report["transaction_dir"])
            self.assertEqual(len(report["created_revisions"]), 3)
            self.assertEqual(report["reused_revisions"], [])
            root = Path(store)
            self.assertEqual(oct(root.stat().st_mode & 0o777), "0o700")
            names = sorted(p.name for p in root.iterdir())
            self.assertEqual(
                names,
                [
                    ".khazlai-store.json",
                    ".lock",
                    ".transactions",
                    "services",
                    "stacks",
                ],
            )
            self.assertEqual(
                (root / ".khazlai-store.json").read_bytes(),
                store_layout.MARKER_BYTES,
            )
            self.assertEqual(
                oct((root / ".lock").stat().st_mode & 0o777),
                "0o600",
            )
            self.assertEqual((root / ".lock").stat().st_size, 0)
            txn_dirs = list((root / ".transactions").iterdir())
            self.assertEqual(len(txn_dirs), 1)
            self.assertTrue((txn_dirs[0] / "source-archive.json").exists())
            for path in root.rglob("*"):
                for ext in (".service", ".container", ".target"):
                    self.assertFalse(path.name.endswith(ext), str(path))
            catalog = Path(report["catalog_path"])
            record = json.loads(catalog.read_bytes())
            self.assertEqual(record["kind"], "published_ai_configuration")
            self.assertEqual(len(record["files"]), len(report["files"]))

    def test_verify_store_read_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            setup, store, stage = staged(tmp)
            publish_ok(setup, store, stage)
            mtimes = {p: p.stat().st_mtime_ns for p in Path(store).rglob("*")}
            report = generation_store.verify_store(setup, store)
            self.assertEqual(report["status"], "store_verified")
            self.assertTrue(report["store_verified"])
            self.assertTrue(report["generation_published"])
            self.assertFalse(report["writes_files"])
            self.assertFalse(report["archive_verified"])
            self.assertFalse(report["execute"])
            self.assertIsNone(report["stage_dir"])
            self.assertEqual(
                mtimes,
                {p: p.stat().st_mtime_ns for p in Path(store).rglob("*")},
            )

    def test_exact_republish_no_writes(self):
        with tempfile.TemporaryDirectory() as tmp:
            setup, store, stage = staged(tmp)
            publish_ok(setup, store, stage)
            before = {str(p): os.stat(p).st_mtime_ns for p in Path(store).rglob("*")}
            report = publish_ok(setup, store, stage)
            self.assertEqual(report["created_revisions"], [])
            self.assertEqual(len(report["reused_revisions"]), 3)
            self.assertFalse(report["store_created"])
            self.assertFalse(report["writes_files"])
            after = {str(p): os.stat(p).st_mtime_ns for p in Path(store).rglob("*")}
            self.assertEqual(before, after)

    def test_redundant_dependency_reuses_catalog(self):
        with tempfile.TemporaryDirectory() as tmp:
            setup, store, stage = staged(tmp)
            publish_ok(setup, store, stage)
            setup2 = setup_profile()
            svc(setup2, "gateway")["depends_on"] = [
                "worker",
                "image-service",
            ]
            stage2 = str(Path(tmp) / "stage2")
            generation_stage.stage_generation(setup2, store, stage2, execute=True)
            report = publish_ok(setup2, store, stage2)
            self.assertEqual(report["created_revisions"], [])
            self.assertTrue(report["generation_published"])

    def test_changed_service_new_revision_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            setup, store, stage = staged(tmp)
            first = publish_ok(setup, store, stage)
            catalog_dir = Path(first["catalog_path"]).parent
            old_catalog = catalog_dir.stat().st_mtime_ns
            tuned = setup_profile()
            svc(tuned, "worker")["settings"]["models"]["chat"]["context_size"] = 8192
            stage2 = str(Path(tmp) / "stage2")
            generation_stage.stage_generation(tuned, store, stage2, execute=True)
            report = publish_ok(tuned, store, stage2)
            self.assertEqual(
                [r["id"] for r in report["created_revisions"]],
                ["worker"],
            )
            reused = {r["id"] for r in report["reused_revisions"]}
            self.assertEqual(reused, {"gateway", "image-service"})
            self.assertTrue(Path(stage).exists())
            self.assertEqual(catalog_dir.stat().st_mtime_ns, old_catalog)


class StoreRejectionTests(unittest.TestCase):
    def _existing(self, tmp, setup):
        store = str(Path(tmp) / "store")
        stage = str(Path(tmp) / "stage")
        generation_stage.stage_generation(setup, store, stage, execute=True)
        return store, stage

    def test_unmarked_existing_root_never_adopted(self):
        for label in ("empty-dir", "file", "symlink", "broken"):
            with self.subTest(case=label), tempfile.TemporaryDirectory() as tmp:
                setup, store, stage = staged(tmp)
                target = Path(store)
                if label == "empty-dir":
                    target.mkdir()
                elif label == "file":
                    target.write_text("x")
                elif label == "symlink":
                    real = Path(tmp) / "elsewhere"
                    real.mkdir()
                    target.symlink_to(real)
                else:
                    target.symlink_to("missing-dest")
                report = publish(setup, store, stage, execute=True)
                self.assertEqual(report["status"], "failed")
                self.assertFalse(report["store_created"])

    def test_bad_marker_and_inventory(self):
        with tempfile.TemporaryDirectory() as tmp:
            setup, store, stage = staged(tmp)
            publish_ok(setup, store, stage)
            root = Path(store)
            (root / ".khazlai-store.json").write_bytes(b"wrong")
            report = publish(setup, store, stage, execute=True)
            self.assertEqual(report["status"], "failed")
            (root / ".khazlai-store.json").write_bytes(store_layout.MARKER_BYTES)
            (root / "unexpected").mkdir()
            report = publish(setup, store, stage, execute=True)
            self.assertEqual(report["status"], "failed")

    def test_lock_busy_blocked(self):
        with tempfile.TemporaryDirectory() as tmp:
            setup, store, stage = staged(tmp)
            publish_ok(setup, store, stage)
            lock_fd = os.open(Path(store) / ".lock", os.O_RDONLY)
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                report = publish(setup, store, stage, execute=True)
                self.assertEqual(report["status"], "blocked")
                self.assertFalse(report["writes_files"])
                report = generation_store.verify_store(setup, store)
                self.assertEqual(report["status"], "blocked")
            finally:
                os.close(lock_fd)

    def test_drift_cases_blocked_or_failed(self):
        with tempfile.TemporaryDirectory() as tmp:
            setup, store, stage = staged(tmp)
            publish_ok(setup, store, stage)
            root = Path(store)
            rev_dir = next((root / "services" / "example" / "worker").iterdir())
            victim = rev_dir / "models.ini"
            same_size = b" " * victim.stat().st_size
            victim.write_bytes(same_size)
            victim.chmod(0o644)
            report = generation_store.verify_store(setup, store)
            self.assertEqual(report["status"], "failed")
            report = publish(setup, store, stage, execute=True)
            self.assertEqual(report["status"], "failed")
            self.assertIsNone(report["transaction_dir"])

    def test_missing_revision_with_catalog_is_drift(self):
        with tempfile.TemporaryDirectory() as tmp:
            setup, store, stage = staged(tmp)
            publish_ok(setup, store, stage)
            root = Path(store)
            rev_dir = next((root / "services" / "example" / "worker").iterdir())
            shutil.rmtree(rev_dir)
            report = publish(setup, store, stage, execute=True)
            self.assertEqual(report["status"], "failed")

    def test_partial_revision_without_catalog_blocks(self):
        with tempfile.TemporaryDirectory() as tmp:
            setup, store, stage = staged(tmp)
            report = publish_ok(setup, store, stage)
            root = Path(store)
            catalog_dir = Path(report["catalog_path"]).parent
            shutil.rmtree(catalog_dir)
            rev_dir = next((root / "services" / "example" / "worker").iterdir())
            (rev_dir / "models.ini").write_bytes(b"partial")
            report = publish(setup, store, stage, execute=True)
            self.assertEqual(report["status"], "failed")

    def test_missing_catalog_reuses_completed(self):
        with tempfile.TemporaryDirectory() as tmp:
            setup, store, stage = staged(tmp)
            report = publish_ok(setup, store, stage)
            catalog_dir = Path(report["catalog_path"]).parent
            shutil.rmtree(catalog_dir)
            report = publish(setup, store, stage, execute=True)
            self.assertEqual(report["status"], "published_configuration")
            self.assertEqual(report["created_revisions"], [])
            self.assertEqual(len(report["reused_revisions"]), 3)


class StoreRaceTests(unittest.TestCase):
    def test_racing_empty_root_never_clobbered(self):
        with tempfile.TemporaryDirectory() as tmp:
            setup, store, stage = staged(tmp)
            root = Path(store)
            import khazlai_ctl.generation_store as gs

            real_rename = gs.load_rename_noreplace()

            def race(sd, sn, dd, dn):
                root.mkdir(mode=0o700)
                return real_rename(sd, sn, dd, dn)

            with mock.patch.object(gs, "load_rename_noreplace", lambda: race):
                report = publish(setup, store, stage, execute=True)
            self.assertEqual(report["status"], "blocked")
            self.assertTrue(report["initialization_dir"].startswith(tmp))
            self.assertFalse(report["store_created"])
            self.assertEqual(list(root.iterdir()), [])

    def test_catalog_race_never_clobbered(self):
        with tempfile.TemporaryDirectory() as tmp:
            setup, store, stage = staged(tmp)
            root = Path(store)
            import khazlai_ctl.generation_store as gs

            real = gs.load_rename_noreplace()

            def raced(sd, sn, dd, dn):
                if sn == "stack":
                    fake = root / "stacks" / "example" / dn
                    fake.parent.mkdir(parents=True, exist_ok=True)
                    fake.mkdir(mode=0o700)
                return real(sd, sn, dd, dn)

            with mock.patch.object(gs, "load_rename_noreplace", lambda: raced):
                report = publish(setup, store, stage, execute=True)
            self.assertEqual(report["status"], "failed")
            self.assertFalse(report["generation_published"])
            self.assertTrue((root / "stacks" / "example").exists())

    def test_store_under_fake_search_parent_inert(self):
        with tempfile.TemporaryDirectory() as tmp:
            quadlet = Path(tmp) / "containers" / "systemd"
            quadlet.mkdir(parents=True)
            store = str(quadlet / "store")
            stage = str(Path(tmp) / "stage")
            generation_stage.stage_generation(
                setup_profile(), store, stage, execute=True
            )
            publish_ok(setup_profile(), store, stage)
            names = [p.name for p in Path(tmp).rglob("*")]
            for ext in (".service", ".container", ".target"):
                self.assertFalse(any(n.endswith(ext) for n in names), ext)


class StoreInterruptTests(unittest.TestCase):
    def test_interrupts_leave_accurate_flags(self):
        import khazlai_ctl.generation_store as gs

        real_write = gs.archive.write_blob

        def interrupt_source_write(*args, **kwargs):
            if args[1] == "source-archive.json":
                raise KeyboardInterrupt
            return real_write(*args, **kwargs)

        phases = {
            "bootstrap": lambda: mock.patch.object(
                gs.archive, "mkdir_child", side_effect=KeyboardInterrupt
            ),
            "readback": lambda: mock.patch.object(
                gs.generation_stage,
                "_verify_archive",
                side_effect=KeyboardInterrupt,
            ),
            "txn": lambda: mock.patch.object(
                gs.archive, "write_blob", side_effect=interrupt_source_write
            ),
        }
        for phase, patcher in phases.items():
            with self.subTest(phase=phase), tempfile.TemporaryDirectory() as tmp:
                setup, store, stage = staged(tmp)
                with patcher():
                    report = publish(setup, store, stage, execute=True)
                self.assertEqual(report["status"], "interrupted")
                self.assertFalse(report["store_verified"])
                if phase == "readback":
                    self.assertFalse(report["store_created"])
                if phase == "txn":
                    self.assertTrue(report["store_created"])
                    self.assertTrue(report["writes_files"])
                    self.assertTrue(report["transaction_dir"])

    def test_fsync_failure_no_fd_leak(self):
        fd_dir = Path("/proc/self/fd")
        if not fd_dir.exists():
            self.skipTest("procfs unavailable")
        with tempfile.TemporaryDirectory() as tmp:
            setup, store, stage = staged(tmp)
            baseline = len(list(fd_dir.iterdir()))
            real = os.fsync
            calls = []

            def flaky(fd):
                calls.append(fd)
                if len(calls) > 4:
                    raise OSError("injected fsync")
                return real(fd)

            with mock.patch("os.fsync", flaky):
                report = publish(setup, store, stage, execute=True)
            self.assertEqual(report["status"], "failed")
            self.assertEqual(len(list(fd_dir.iterdir())), baseline)

    def test_partial_publish_retained_and_retry(self):
        import khazlai_ctl.generation_store as gs

        with tempfile.TemporaryDirectory() as tmp:
            setup, store, stage = staged(tmp)
            real = gs.load_rename_noreplace()

            def fail_catalog(sd, sn, dd, dn):
                if sn == "stack":
                    raise OSError(17, "simulated catalog rename failure")
                return real(sd, sn, dd, dn)

            with mock.patch.object(gs, "load_rename_noreplace", lambda: fail_catalog):
                report = publish(setup, store, stage, execute=True)
            self.assertEqual(report["status"], "failed")
            self.assertTrue(report["writes_files"])
            self.assertTrue(Path(store).exists())
            self.assertIsNotNone(report["transaction_dir"])
            self.assertFalse(report["generation_published"])
            second = publish(setup, store, stage, execute=True)
            self.assertEqual(second["status"], "published_configuration")
            self.assertEqual(second["created_revisions"], [])
            self.assertEqual(len(second["reused_revisions"]), 3)
            self.assertTrue(second["generation_published"])


class StoreHardeningTests(unittest.TestCase):
    def _fd_count(self):
        return len(list(Path("/proc/self/fd").iterdir()))

    def test_no_fd_leaks_any_flow(self):
        if not Path("/proc/self/fd").exists():
            self.skipTest("procfs unavailable")
        with tempfile.TemporaryDirectory() as tmp:
            setup, store, stage = staged(tmp)
            baseline = self._fd_count()
            publish_ok(setup, store, stage)
            self.assertEqual(self._fd_count(), baseline)
            publish_ok(setup, store, stage)
            self.assertEqual(self._fd_count(), baseline)
            generation_store.verify_store(setup, store)
            self.assertEqual(self._fd_count(), baseline)
            publish(setup, store, stage)
            self.assertEqual(self._fd_count(), baseline)
            tuned = setup_profile()
            svc(tuned, "worker")["settings"]["models"]["chat"]["context_size"] = 8192
            stage2 = str(Path(tmp) / "stage2")
            generation_stage.stage_generation(tuned, store, stage2, execute=True)
            publish_ok(tuned, store, stage2)
            self.assertEqual(self._fd_count(), baseline)

    def test_every_fsync_position_fails_clean(self):
        if not Path("/proc/self/fd").exists():
            self.skipTest("procfs unavailable")
        with tempfile.TemporaryDirectory() as tmp:
            setup, store, stage = staged(tmp)
            count = []

            real_fsync = os.fsync

            def counting(fd):
                count.append(fd)
                return real_fsync(fd)

            with mock.patch("os.fsync", counting):
                publish_ok(setup, store, stage)
            total = len(count)
            self.assertGreater(total, 4)
        for target in range(total):
            with (
                self.subTest(position=target),
                tempfile.TemporaryDirectory() as tmp,
            ):
                setup, store, stage = staged(tmp)
                baseline = self._fd_count()
                calls = []

                def flaky(fd, calls=calls, target=target):
                    if len(calls) == target:
                        raise OSError("injected fsync")
                    calls.append(fd)
                    return real_fsync(fd)

                with mock.patch("os.fsync", flaky):
                    report = publish(setup, store, stage, execute=True)
                self.assertEqual(report["status"], "failed")
                self.assertFalse(report["store_verified"])
                self.assertEqual(self._fd_count(), baseline)

    def test_fsync_after_each_rename_boundary(self):
        import khazlai_ctl.generation_store as gs

        cases: dict[str, dict] = {
            "bootstrap": {
                "match": lambda sn: sn.startswith(".khazlai-store-"),
                "created": True,
                "init_dir": None,
                "published": False,
                "created_revs": 0,
            },
            "service": {
                "match": lambda sn: sn == "service-gateway",
                "created": True,
                "init_dir": None,
                "published": False,
                "created_revs": 1,
            },
            "catalog": {
                "match": lambda sn: sn == "stack",
                "created": True,
                "init_dir": None,
                "published": True,
                "created_revs": 3,
            },
        }
        for name, cfg in cases.items():
            with (
                self.subTest(boundary=name),
                tempfile.TemporaryDirectory() as tmp,
            ):
                setup, store, stage = staged(tmp)
                real_rename = gs.load_rename_noreplace()
                real_fsync = os.fsync
                hit = {"fail": False}
                baseline = self._fd_count()

                def rn(sd, sn, dd, dn, _cfg=cfg, _hit=hit, _rn=real_rename):
                    _rn(sd, sn, dd, dn)
                    if _cfg["match"](sn):
                        _hit["fail"] = True

                def fs(fd, _hit=hit, _real=real_fsync):
                    if _hit["fail"]:
                        _hit["fail"] = False
                        raise OSError("post-rename fsync")
                    return _real(fd)

                with (
                    mock.patch.object(gs, "load_rename_noreplace", lambda: rn),
                    mock.patch("os.fsync", fs),
                ):
                    report = publish(setup, store, stage, execute=True)
                self.assertEqual(report["status"], "failed")
                self.assertEqual(report["store_created"], cfg["created"])
                self.assertEqual(report["initialization_dir"], cfg["init_dir"])
                self.assertEqual(report["generation_published"], cfg["published"])
                self.assertFalse(report["store_verified"])
                self.assertEqual(len(report["created_revisions"]), cfg["created_revs"])
                self.assertEqual(self._fd_count(), baseline)

    def test_root_path_rebound_mid_verify(self):
        with tempfile.TemporaryDirectory() as tmp:
            setup, store, stage = staged(tmp)
            publish_ok(setup, store, stage)
            import khazlai_ctl.store_integrity as integrity

            real = integrity.archive.read_regular
            hit = {"done": False}

            def wrapper(dir_fd, name, hit=hit, **kwargs):
                result = real(dir_fd, name, **kwargs)
                if not hit["done"] and name == "manifest.json":
                    hit["done"] = True
                    old = store + "-old"
                    os.rename(store, old)
                    shutil.copytree(old, store, symlinks=True)
                return result

            with mock.patch.object(integrity.archive, "read_regular", wrapper):
                report = generation_store.verify_store(setup, store)
            self.assertEqual(report["status"], "failed")
            self.assertFalse(report["store_verified"])

    def test_earlier_group_mutated_during_catalog_read(self):
        mutations = {
            "same-size-bytes": lambda rev: (rev / "models.ini").write_bytes(
                b" " * (rev / "models.ini").stat().st_size
            ),
            "extra-file": lambda rev: (rev / "extra.txt").write_text("x"),
            "chmod-dir": lambda rev: rev.chmod(0o750),
            "missing-file": lambda rev: (rev / "models.ini").unlink(),
        }
        for name, mutate in mutations.items():
            with (
                self.subTest(case=name),
                tempfile.TemporaryDirectory() as tmp,
            ):
                setup, store, stage = staged(tmp)
                publish_ok(setup, store, stage)
                root = Path(store)
                rev = next((root / "services" / "example" / "worker").iterdir())
                import khazlai_ctl.store_integrity as integrity

                real = integrity.archive.read_regular
                hit = {"done": False}

                def wrapper(
                    dir_fd,
                    fname,
                    _hit=hit,
                    _mutate=mutate,
                    _rev=rev,
                    _real=real,
                    **kwargs,
                ):
                    result = _real(dir_fd, fname, **kwargs)
                    if not _hit["done"] and fname == "manifest.json":
                        _hit["done"] = True
                        _mutate(_rev)
                    return result

                with mock.patch.object(integrity.archive, "read_regular", wrapper):
                    report = generation_store.verify_store(setup, store)
                self.assertEqual(report["status"], "failed")
                self.assertFalse(report["store_verified"])

    def test_revision_rename_collision_never_clobbers(self):
        import khazlai_ctl.generation_store as gs

        with tempfile.TemporaryDirectory() as tmp:
            setup, store, stage = staged(tmp)
            root = Path(store)
            real_rename = gs.load_rename_noreplace()

            def collide(sd, sn, dd, dn):
                if sn == "service-gateway":
                    victim = root / "services" / "example" / "gateway" / dn
                    victim.mkdir(parents=True, mode=0o700)
                    hit["ino"] = victim.stat().st_ino
                return real_rename(sd, sn, dd, dn)

            hit = {}
            with mock.patch.object(gs, "load_rename_noreplace", lambda: collide):
                report = publish(setup, store, stage, execute=True)
            self.assertEqual(report["status"], "failed")
            foreign = next((root / "services" / "example" / "gateway").iterdir())
            self.assertEqual(foreign.stat().st_ino, hit["ino"])
            self.assertEqual(list(foreign.iterdir()), [])
            self.assertTrue(report["transaction_dir"])

    def test_enosys_no_fallback_and_no_clobber(self):
        import errno

        import khazlai_ctl.generation_store as gs

        with tempfile.TemporaryDirectory() as tmp:
            setup, store, stage = staged(tmp)
            gs.load_rename_noreplace()

            def enosys(sd, sn, dd, dn):
                raise OSError(errno.ENOSYS, "not supported")

            with mock.patch.object(gs, "load_rename_noreplace", lambda: enosys):
                report = publish(setup, store, stage, execute=True)
            self.assertEqual(report["status"], "failed")
            self.assertFalse(report["store_created"])
            self.assertIsNotNone(report["initialization_dir"])
            self.assertTrue(Path(report["initialization_dir"]).exists())
            self.assertFalse(Path(store).exists())

    def test_missing_libc_symbol_blocked_no_writes(self):
        import khazlai_ctl.generation_store as gs
        from khazlai_ctl.store_io import StoreError

        with tempfile.TemporaryDirectory() as tmp:
            setup, store, stage = staged(tmp)

            def missing():
                raise StoreError("renameat2 unavailable")

            with mock.patch.object(gs, "load_rename_noreplace", missing):
                report = publish(setup, store, stage, execute=True)
            self.assertEqual(report["status"], "blocked")
            self.assertFalse(report["writes_files"])
            self.assertFalse(Path(store).exists())

    def test_source_tamper_mid_publish_blocks_catalog(self):
        import khazlai_ctl.generation_store as gs

        with tempfile.TemporaryDirectory() as tmp:
            setup, store, stage = staged(tmp)
            real_rename = gs.load_rename_noreplace()
            blob = next((Path(stage) / "blobs").iterdir())

            def tamper(sd, sn, dd, dn):
                if sn == "service-image-service":
                    blob.write_bytes(b"tampered")
                return real_rename(sd, sn, dd, dn)

            with mock.patch.object(gs, "load_rename_noreplace", lambda: tamper):
                report = publish(setup, store, stage, execute=True)
            self.assertEqual(report["status"], "failed")
            self.assertFalse(report["generation_published"])
            self.assertEqual(
                sorted(r["id"] for r in report["created_revisions"]),
                ["gateway", "image-service", "worker"],
            )
            self.assertFalse(Path(report["catalog_path"]).exists())
            generation_stage.stage_generation(
                setup,
                store,
                str(Path(tmp) / "restage"),
                execute=True,
            )
            stage2 = str(Path(tmp) / "restage")
            report = publish(setup, store, stage2, execute=True)
            self.assertEqual(report["status"], "published_configuration")
            self.assertEqual(report["created_revisions"], [])
            self.assertEqual(len(report["reused_revisions"]), 3)

    def test_cross_device_deep_parent_rejected(self):
        import khazlai_ctl.store_integrity as integrity

        with tempfile.TemporaryDirectory() as tmp:
            setup, store, stage = staged(tmp)
            publish_ok(setup, store, stage)
            real_check = integrity.archive.check_dir

            def fake_check(fd, name):
                entry = real_check(fd, name)
                if name == "worker":
                    fields = list(entry)
                    fields[2] = entry.st_dev + 42
                    return os.stat_result(tuple(fields[:10]))
                return entry

            with mock.patch.object(integrity.archive, "check_dir", fake_check):
                report = generation_store.verify_store(setup, store)
            self.assertEqual(report["status"], "failed")

    def test_lock_busy_preview_too(self):
        with tempfile.TemporaryDirectory() as tmp:
            setup, store, stage = staged(tmp)
            publish_ok(setup, store, stage)
            lock_fd = os.open(Path(store) / ".lock", os.O_RDONLY)
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                report = publish(setup, store, stage)
                self.assertEqual(report["status"], "blocked")
            finally:
                os.close(lock_fd)

    def test_content_open_audit_execute_and_verify(self):

        with tempfile.TemporaryDirectory() as tmp:
            setup, store, stage = staged(tmp)
            declared = generation_store.generation_stage._reference_paths(
                generation_store.generation_stage._normalized_setup(
                    generation_store.generate_stack(setup, store)
                )
            )
            opened = []
            real_open = os.open

            def spy(path, flags=0, mode=0o777, *, dir_fd=None):
                fd = real_open(path, flags, mode, dir_fd=dir_fd)
                if not (flags & os.O_DIRECTORY):
                    if dir_fd is None:
                        target = path if os.path.isabs(path) else os.path.abspath(path)
                    else:
                        base = os.readlink(f"/proc/self/fd/{dir_fd}")
                        target = os.path.join(base, str(path))
                    opened.append(target)
                return fd

            with mock.patch("os.open", spy):
                report = publish(setup, store, stage, execute=True)
                self.assertEqual(report["status"], "published_configuration")
                report = generation_store.verify_store(setup, store)
                self.assertEqual(report["status"], "store_verified")
            forbidden = [
                t
                for t in opened
                for ref in declared
                if t == ref or t.startswith(ref + "/")
            ]
            self.assertEqual(forbidden, [])
            touched = [t for t in opened if not t.startswith((stage, store, tmp))]
            self.assertEqual(touched, [])


class StoreAnchorTests(unittest.TestCase):
    def test_parent_dir_replacement_does_not_redirect(self):
        import khazlai_ctl.store_integrity as integrity

        with tempfile.TemporaryDirectory() as outer:
            parent = Path(outer) / "holder"
            parent.mkdir()
            store = str(parent / "store")
            stage = str(parent / "stage")
            generation_stage.stage_generation(
                setup_profile(), store, stage, execute=True
            )
            publish_ok(setup_profile(), store, stage)
            real = integrity.archive.read_regular
            hit = {"done": False}
            shadow = Path(outer) / "shadow"

            def wrapper(dir_fd, name, **kwargs):
                result = real(dir_fd, name, **kwargs)
                if not hit["done"] and name == "manifest.json":
                    hit["done"] = True
                    os.rename(parent, shadow)
                    shutil.copytree(shadow, parent, symlinks=True)
                return result

            with mock.patch.object(integrity.archive, "read_regular", wrapper):
                report = generation_store.verify_store(setup_profile(), store)
            self.assertEqual(report["status"], "failed")
            self.assertFalse(report["store_verified"])
            self.assertTrue((shadow / "store").is_dir())

    def test_lock_shape_matrix(self):
        with tempfile.TemporaryDirectory() as tmp:
            setup, store, stage = staged(tmp)
            publish_ok(setup, store, stage)
            lock = Path(store) / ".lock"
            lock.chmod(0o644)
            report = generation_store.verify_store(setup, store)
            self.assertEqual(report["status"], "failed")
            lock.chmod(0o600)
            lock.write_text("junk")
            report = generation_store.verify_store(setup, store)
            self.assertEqual(report["status"], "failed")
            lock.unlink()
            (Path(store) / ".lock").mkdir()
            report = generation_store.verify_store(setup, store)
            self.assertEqual(report["status"], "failed")
            shutil.rmtree(lock)
            target = Path(tmp) / "not-a-lock"
            target.write_bytes(b"unmanaged")
            os.symlink(target, lock)
            report = generation_store.verify_store(setup, store)
            self.assertEqual(report["status"], "failed")

    def test_group_object_shape_matrix(self):
        with tempfile.TemporaryDirectory() as tmp:
            setup, store, stage = staged(tmp)
            publish_ok(setup, store, stage)
            root = Path(store)
            rev = next((root / "services" / "example" / "worker").iterdir())
            victim = rev / "models.ini"
            original = victim.read_bytes()
            victim.chmod(0o644)
            victim.write_text("junk")
            report = generation_store.verify_store(setup, store)
            self.assertEqual(report["status"], "failed")
            victim.write_bytes(original)
            alias = Path(tmp) / "alias.ini"
            os.link(victim, alias)
            report = generation_store.verify_store(setup, store)
            self.assertEqual(report["status"], "failed")
            alias.unlink()
            victim.unlink()
            os.mkfifo(rev / "models.ini")
            report = generation_store.verify_store(setup, store)
            self.assertEqual(report["status"], "failed")
            (rev / "models.ini").unlink()
            victim.symlink_to("nowhere")
            report = generation_store.verify_store(setup, store)
            self.assertEqual(report["status"], "failed")


class StoreNamespaceChecks(unittest.TestCase):
    def test_deep_ancestor_mode_and_owner_rejected(self):
        import khazlai_ctl.store_integrity as integrity

        with tempfile.TemporaryDirectory() as tmp:
            setup, store, stage = staged(tmp)
            publish_ok(setup, store, stage)
            real_check = integrity.archive.check_dir

            for field, value, label in (
                (0, 0o40750, "mode"),
                (4, os.geteuid() + 1, "uid"),
            ):
                with self.subTest(field=label):

                    def fake_check(fd, name, _f=field, _v=value):
                        entry = real_check(fd, name)
                        if name == "worker":
                            fields = list(entry)
                            fields[_f] = _v
                            return os.stat_result(tuple(fields[:10]))
                        return entry

                    with mock.patch.object(integrity.archive, "check_dir", fake_check):
                        report = generation_store.verify_store(setup, store)
                    self.assertEqual(report["status"], "failed")

    def test_drifted_store_not_touched_by_retry(self):
        with tempfile.TemporaryDirectory() as tmp:
            setup, store, stage = staged(tmp)
            publish_ok(setup, store, stage)
            root = Path(store)
            rev = next((root / "services" / "example" / "worker").iterdir())
            victim = rev / "models.ini"
            victim.write_bytes(b"junk")
            inodes = {str(p): os.stat(p).st_ino for p in Path(store).rglob("*")}
            report = publish(setup, store, stage, execute=True)
            self.assertEqual(report["status"], "failed")
            self.assertIsNone(report["transaction_dir"])
            after = {str(p): os.stat(p).st_ino for p in Path(store).rglob("*")}
            self.assertEqual(inodes, after)


class StoreFinalizationTests(unittest.TestCase):
    def test_unmanaged_root_is_rejected_before_locking(self):
        with tempfile.TemporaryDirectory() as tmp:
            setup, store, stage = staged(tmp)
            Path(store).mkdir(mode=0o700)
            (Path(store) / ".lock").touch(mode=0o600)
            with mock.patch("fcntl.flock") as lock:
                report = publish(setup, store, stage, execute=True)
            self.assertEqual(report["status"], "failed")
            self.assertFalse(report["writes_files"])
            lock.assert_not_called()

    def test_lock_hardlink_and_fifo_are_refused_without_writes(self):
        for shape in ("hardlink", "fifo"):
            with self.subTest(shape=shape), tempfile.TemporaryDirectory() as tmp:
                setup, store, stage = staged(tmp)
                publish_ok(setup, store, stage)
                lock = Path(store) / ".lock"
                if shape == "hardlink":
                    os.link(lock, Path(tmp) / "alias-lock")
                else:
                    lock.unlink()
                    os.mkfifo(lock, 0o600)
                before = {
                    p: generation_stage.archive.fingerprint(p.lstat())
                    for p in Path(store).rglob("*")
                }
                for execute in (False, True):
                    result = publish(setup, store, stage, execute=execute)
                    self.assertEqual(result["status"], "failed")
                    self.assertFalse(result["writes_files"])
                result = generation_store.verify_store(setup, store)
                self.assertEqual(result["status"], "failed")
                self.assertEqual(
                    before,
                    {
                        p: generation_stage.archive.fingerprint(p.lstat())
                        for p in Path(store).rglob("*")
                    },
                )

    def test_mid_operation_open_failures_close_descriptors(self):
        for phase in ("transaction", "provenance", "service-parent", "verify-walk"):
            with self.subTest(phase=phase), tempfile.TemporaryDirectory() as tmp:
                setup, store, stage = staged(tmp)
                if phase == "verify-walk":
                    publish_ok(setup, store, stage)
                real_open = os.open
                baseline = len(list(Path("/proc/self/fd").iterdir()))
                hit = False

                def denied(
                    path,
                    flags,
                    mode=0o777,
                    *,
                    dir_fd=None,
                    _phase=phase,
                    _store=store,
                    _real=real_open,
                ):
                    nonlocal hit
                    parent = (
                        os.readlink(f"/proc/self/fd/{dir_fd}")
                        if dir_fd is not None
                        else ""
                    )
                    fail = (
                        (
                            _phase == "transaction"
                            and parent == str(Path(_store) / ".transactions")
                        )
                        or (_phase == "provenance" and path == "source-archive.json")
                        or (
                            _phase in {"service-parent", "verify-walk"}
                            and path == "gateway"
                        )
                    )
                    if fail and not hit:
                        hit = True
                        raise PermissionError("injected open failure")
                    return _real(path, flags, mode, dir_fd=dir_fd)

                with mock.patch("os.open", denied):
                    result = (
                        generation_store.verify_store(setup, store)
                        if phase == "verify-walk"
                        else publish(setup, store, stage, execute=True)
                    )
                self.assertTrue(hit)
                self.assertEqual(result["status"], "failed")
                self.assertFalse(result["store_verified"])
                self.assertEqual(len(list(Path("/proc/self/fd").iterdir())), baseline)
                if phase != "verify-walk":
                    self.assertTrue(result["writes_files"])
                    self.assertTrue(Path(result["transaction_dir"]).is_dir())

    def test_missing_catalog_after_publication_is_not_verified(self):
        with tempfile.TemporaryDirectory() as tmp:
            setup, store, stage = staged(tmp)
            original = generation_store._execute_publish

            def lose_catalog(report, *args):
                original(report, *args)
                shutil.rmtree(Path(report["catalog_path"]).parent)

            with mock.patch.object(generation_store, "_execute_publish", lose_catalog):
                report = publish(setup, store, stage, execute=True)
            self.assertTrue(report["generation_published"])
            self.assertFalse(report["store_verified"])
            self.assertEqual(report["status"], "failed")
            self.assertFalse(Path(report["catalog_path"]).exists())

    def test_invalid_root_returns_structured_verification_failure(self):
        for shape in ("file", "symlink", "wrong-mode"):
            with self.subTest(shape=shape), tempfile.TemporaryDirectory() as tmp:
                setup, store, _ = staged(tmp)
                root = Path(store)
                if shape == "file":
                    root.write_bytes(b"unmanaged")
                elif shape == "symlink":
                    target = Path(tmp) / "other"
                    target.mkdir(mode=0o700)
                    root.symlink_to(target)
                else:
                    root.mkdir(mode=0o755)
                    root.chmod(0o755)
                report = generation_store.verify_store(setup, store)
                self.assertEqual(report["status"], "failed")
                self.assertFalse(report["writes_files"])
                self.assertTrue(report["errors"])

    def test_bootstrap_parent_replacement_stops_before_transaction(self):
        with tempfile.TemporaryDirectory() as tmp:
            parent = Path(tmp) / "parent"
            parent.mkdir()
            elsewhere = Path(tmp) / "elsewhere"
            elsewhere.mkdir()
            moved = Path(tmp) / "moved-parent"
            setup = setup_profile()
            store = str(parent / "store")
            stage = str(Path(tmp) / "stage")
            generation_stage.stage_generation(setup, store, stage, execute=True)
            original = generation_store.load_rename_noreplace()

            def swap_parent(source_fd, source, dest_fd, dest):
                original(source_fd, source, dest_fd, dest)
                if source.startswith(".khazlai-store-"):
                    parent.rename(moved)
                    parent.symlink_to(elsewhere, target_is_directory=True)

            with mock.patch.object(
                generation_store, "load_rename_noreplace", return_value=swap_parent
            ):
                report = publish(setup, store, stage, execute=True)
            self.assertEqual(report["status"], "failed")
            self.assertTrue(report["store_created"])
            self.assertIsNone(report["transaction_dir"])
            self.assertEqual(report["created_revisions"], [])
            self.assertEqual(list(elsewhere.iterdir()), [])
            self.assertEqual(list((moved / "store" / "services").iterdir()), [])


class NestedPublishTests(unittest.TestCase):
    """LocalAI utility services publish nested relative paths."""

    def _utility_staged(self, tmp):
        from test_localai import utility_profile

        store = str(Path(tmp) / "store")
        stage = str(Path(tmp) / "stage")
        setup = utility_profile()
        generation_stage.stage_generation(setup, store, stage, execute=True)
        return setup, store, stage

    def _revision_dir(self, store, name):
        root = Path(store) / "services" / name / "utility"
        return next(root.iterdir())

    def test_nested_files_materialize_at_exact_paths(self):
        with tempfile.TemporaryDirectory() as tmp:
            setup, store, stage = self._utility_staged(tmp)
            report = publish_ok(setup, store, stage)
            self.assertEqual(len(report["created_revisions"]), 4)
            for entry in report["files"]:
                stored = Path(entry["stored_path"])
                self.assertTrue(stored.is_file(), stored)
                digest = hashlib.sha256(stored.read_bytes()).hexdigest()
                self.assertEqual(digest, entry["sha256"], entry["path"])
                self.assertEqual(
                    oct(stored.stat().st_mode & 0o777),
                    oct(int(entry["mode"], 8)),
                )
            revision = self._revision_dir(store, "example")
            self.assertTrue((revision / "models" / "models.yaml").is_file())
            for model in ("utility-chat", "utility-embed", "utility-rerank"):
                self.assertTrue(
                    (revision / "models" / model / "weights.gguf").is_file(),
                    model,
                )
            self.assertFalse((revision / "weights.gguf").exists())

    def test_nested_verify_store_and_republish_idempotent(self):
        with tempfile.TemporaryDirectory() as tmp:
            setup, store, stage = self._utility_staged(tmp)
            publish_ok(setup, store, stage)
            report = generation_store.verify_store(setup, store)
            self.assertEqual(report["status"], "store_verified")
            before = {str(p): p.stat().st_mtime_ns for p in Path(store).rglob("*")}
            publish_ok(setup, store, stage)
            after = {str(p): p.stat().st_mtime_ns for p in Path(store).rglob("*")}
            self.assertEqual(before, after)

    def test_legacy_flattened_layout_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            setup, store, stage = self._utility_staged(tmp)
            publish_ok(setup, store, stage)
            revision = self._revision_dir(store, "example")
            # simulate the old flat publication shape
            models_dir = revision / "models"
            for leaf in sorted(models_dir.rglob("*")):
                if leaf.is_file():
                    target = revision / leaf.name
                    target.write_bytes(leaf.read_bytes())
            shutil.rmtree(models_dir)
            self.assertTrue((revision / "models.yaml").is_file())
            self.assertTrue((revision / "weights.gguf").is_file())
            self.assertFalse(models_dir.exists())
            report = generation_store.verify_store(setup, store)
            self.assertEqual(report["status"], "failed")
            after = {str(p): p.stat().st_mtime_ns for p in Path(store).rglob("*")}
            republish = publish(setup, store, stage, execute=True)
            self.assertNotEqual(republish["status"], "published_configuration")
            self.assertFalse(models_dir.exists())
            self.assertEqual(
                after,
                {str(p): p.stat().st_mtime_ns for p in Path(store).rglob("*")},
            )

    def test_nested_drift_matrix_fails(self):
        def tamper(revision, case):
            nested = revision / "models" / "utility-chat" / "weights.gguf"
            if case == "extra file":
                (revision / "models" / "extra.yaml").write_text("x\n")
            elif case == "extra empty dir":
                (revision / "models" / "utility-chat" / "subdir").mkdir()
            elif case == "missing file":
                nested.unlink()
            elif case == "changed content":
                nested.write_bytes(b"different")
            elif case == "symlink subdir":
                target = revision / "models" / "utility-chat"
                target.rename(revision.parent / "saved")
                target.symlink_to(revision.parent / "saved")
            elif case == "wrong dir mode":
                os.chmod(revision / "models", 0o755)
            elif case == "nested hardlink":
                other = revision / "models" / "utility-stt" / "config.json"
                nested.unlink()
                os.link(other, nested)

        cases = (
            "extra file",
            "extra empty dir",
            "missing file",
            "changed content",
            "symlink subdir",
            "wrong dir mode",
            "nested hardlink",
        )
        for case in cases:
            with self.subTest(case=case), tempfile.TemporaryDirectory() as tmp:
                setup, store, stage = self._utility_staged(tmp)
                publish_ok(setup, store, stage)
                revision = self._revision_dir(store, "example")
                tamper(revision, case)
                report = generation_store.verify_store(setup, store)
                self.assertEqual(
                    report["status"], "failed", (case, report.get("errors"))
                )
                republish = publish(setup, store, stage, execute=True)
                self.assertNotEqual(
                    republish["status"], "published_configuration", case
                )
                self.assertFalse(republish["writes_files"], case)

    def test_nested_race_detected_by_proof_recheck(self):
        from khazlai_ctl import generation_archive as archive_mod

        with tempfile.TemporaryDirectory() as tmp:
            setup, store, stage = self._utility_staged(tmp)
            publish_ok(setup, store, stage)
            revision = self._revision_dir(store, "example")
            nested = revision / "models" / "utility-chat" / "weights.gguf"
            real = archive_mod.read_regular
            fired = []

            def race(dir_fd, name, **kwargs):
                result = real(dir_fd, name, **kwargs)
                if not fired and name == "manifest.json":
                    nested.write_bytes(b"racing writer")
                    fired.append(True)
                return result

            with mock.patch.object(archive_mod, "read_regular", race):
                report = generation_store.verify_store(setup, store)
            self.assertEqual(report["status"], "failed", report.get("errors"))
            self.assertTrue(fired)

    def test_nested_interrupted_publish_no_false_verify(self):
        import khazlai_ctl.generation_store as gs

        with tempfile.TemporaryDirectory() as tmp:
            setup, store, stage = self._utility_staged(tmp)
            real_write = gs.archive.write_blob
            fired = []

            def interrupt_nested(dir_fd, name, content, **kwargs):
                if not fired and name == "preprocessor_config.json":
                    fired.append(True)
                    raise OSError("simulated nested write failure")
                return real_write(dir_fd, name, content, **kwargs)

            with mock.patch.object(
                gs.archive, "write_blob", side_effect=interrupt_nested
            ):
                report = publish(setup, store, stage, execute=True)
            self.assertIn(report["status"], {"failed", "interrupted"}, report)
            self.assertTrue(fired)
            self.assertFalse(report["store_verified"])
            txn = report.get("transaction_dir")
            self.assertIsNotNone(txn)
            self.assertTrue(Path(txn).exists(), txn)
            verify = generation_store.verify_store(setup, store)
            self.assertEqual(verify["status"], "failed")


if __name__ == "__main__":
    unittest.main()
