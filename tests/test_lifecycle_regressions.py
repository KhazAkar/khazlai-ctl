import copy
import json
import os
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest import mock

from test_generation import svc
from test_lifecycle import FakeManager, fixture, patched

from khazlai_ctl import generation, generation_stage, generation_store, host, lifecycle


class LifecycleRegressionTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name)
        self.fx = fixture(temporary.name)
        self.setup, self.store, _, self.runtime = self.fx
        self.manager = FakeManager(self.runtime)
        patches = ExitStack()
        self.addCleanup(patches.close)
        for patcher in patched(self.fx, self.manager):
            patches.enter_context(patcher)
        self.root = self.runtime / "khazlai" / "example"

    def apply(self, setup=None, **kwargs):
        return lifecycle.apply_stack(
            setup or self.setup, self.store, execute=True, **kwargs
        )

    def candidate(self):
        candidate = copy.deepcopy(self.setup)
        svc(candidate, "worker")["settings"]["models"]["chat"]["context_size"] = 8192
        stage = str(self.base / "candidate")
        generation_stage.stage_generation(candidate, self.store, stage, execute=True)
        generation_store.publish_generation(candidate, self.store, stage, execute=True)
        return candidate

    def mutations(self):
        return [
            command
            for command in self.manager.commands
            if command[:2] == ["systemctl", "--user"]
            and command[2] in {"start", "stop", "cancel", "daemon-reload"}
        ]

    def test_scoped_update_keeps_other_inactive_services_stopped(self):
        self.assertEqual(self.apply()["status"], "applied")
        lifecycle.stop_stack("example", services=["image-service"], execute=True)
        self.manager.commands.clear()
        report = self.apply(self.candidate(), services=["worker"])
        self.assertEqual(report["status"], "applied", report)
        self.assertNotIn(
            ["systemctl", "--user", "start", "khazlai-example.image-service.service"],
            self.mutations(),
        )
        self.assertEqual(
            self.manager.units["khazlai-example.image-service.service"]["ActiveState"],
            "inactive",
        )

    def test_scoped_noop_does_not_resume_other_services(self):
        self.apply()
        lifecycle.stop_stack("example", services=["image-service"], execute=True)
        self.manager.commands.clear()
        report = self.apply(services=["worker"])
        self.assertEqual(report["status"], "applied", report)
        self.assertEqual(self.mutations(), [])
        self.assertFalse(report["writes_files"])

    def test_resume_same_generation_preserves_previous(self):
        self.apply()
        candidate = self.candidate()
        self.apply(candidate)
        previous = os.readlink(self.root / ".previous")
        lifecycle.stop_stack("example", services=["worker"], execute=True)
        report = self.apply(candidate, services=["worker"])
        self.assertEqual(report["status"], "applied", report)
        self.assertEqual(os.readlink(self.root / ".previous"), previous)

    def test_session_definition_drift_blocks_all_operations(self):
        self.apply()
        definition = self.root / ".current" / "khazlai-example.worker.service"
        definition.write_text("unmanaged replacement\n")
        for call in (
            lambda: self.apply(),
            lambda: lifecycle.stop_stack("example", execute=True),
            lambda: lifecycle.stack_status("example"),
            lambda: lifecycle.preflight(self.setup, self.store),
        ):
            with self.subTest(call=call):
                self.manager.commands.clear()
                report = call()
                self.assertEqual(report["status"], "failed", report)
                self.assertEqual(self.mutations(), [])

    def test_failed_recovery_retains_journal_and_reports_it(self):
        self.apply()
        candidate = self.candidate()
        original_verify = lifecycle.verify_store
        attempts = []

        def manager(argv, **kwargs):
            if argv[:3] == ["systemctl", "--user", "start"]:
                attempts.append(argv)
                raise host.HostError("injected start failure")
            return self.manager(argv, **kwargs)

        def verify(setup, store, **kwargs):
            if (
                attempts
                and svc(setup, "worker")["settings"]["models"]["chat"]["context_size"]
                == 4096
            ):
                return {"status": "failed"}
            return original_verify(setup, store, **kwargs)

        with (
            mock.patch.object(host, "capture", manager),
            mock.patch.object(lifecycle, "verify_store", verify),
        ):
            report = self.apply(candidate)
        self.assertEqual(report["status"], "failed", report)
        self.assertTrue(report["recovery_required"])
        self.assertTrue((self.root / "pending.json").exists())
        self.assertEqual(len(attempts), 1)

    def test_malformed_generation_is_structured_failure(self):
        self.apply()
        (self.root / ".current" / "record.json").write_text("{")
        report = lifecycle.stack_status("example")
        self.assertEqual(report["status"], "failed")

    def test_device_selector_change_requires_new_stack(self):
        self.apply()
        candidate = copy.deepcopy(self.setup)
        device = next(d for d in candidate["devices"] if d["backend"] != "cpu")
        device["selector"] = "1" if device["selector"] != "1" else "2"
        stage = str(self.base / "device-stage")
        generation_stage.stage_generation(candidate, self.store, stage, execute=True)
        generation_store.publish_generation(candidate, self.store, stage, execute=True)
        self.manager.commands.clear()
        report = self.apply(candidate)
        self.assertEqual(report["status"], "blocked", report)
        self.assertEqual(self.mutations(), [])

    def test_failed_first_apply_stops_already_started_services(self):
        started = []

        def manager(argv, **kwargs):
            if argv[:3] == ["systemctl", "--user", "start"]:
                if started:
                    raise host.HostError("injected second start failure")
                started.append(argv[3])
            return self.manager(argv, **kwargs)

        with mock.patch.object(host, "capture", manager):
            report = self.apply()
        self.assertEqual(report["status"], "failed", report)
        self.assertFalse(report["recovery_required"], report)
        self.assertFalse(
            any(u["ActiveState"] == "active" for u in self.manager.units.values())
        )
        self.assertFalse((self.root / "pending.json").exists())

    def test_pending_unknown_service_cannot_be_cleared(self):
        self.apply()
        current = os.readlink(self.root / ".current").split("/")[-1]
        pending = {
            "kind": "khazlai_pending",
            "schema_version": 1,
            "old": current,
            "old_previous": None,
            "new": current,
            "touched": ["foreign"],
            "prior_active": [],
            "new_links": [],
        }
        path = self.root / "pending.json"
        path.write_text(json.dumps(pending))
        path.chmod(0o600)
        self.manager.commands.clear()
        report = lifecycle.recover_stack("example", execute=True)
        self.assertEqual(report["status"], "failed", report)
        self.assertTrue(path.exists())
        self.assertEqual(self.mutations(), [])

    def test_candidate_preflight_recognizes_current_generation(self):
        self.apply()
        report = lifecycle.preflight(self.candidate(), self.store)
        self.assertEqual(report["status"], "preflight_passed", report)

    def test_foreign_target_is_not_shadowed(self):
        self.manager.units["khazlai-example.target"] = {
            **self.manager._props("unused"),
            "LoadState": "loaded",
            "FragmentPath": "/etc/systemd/user/khazlai-example.target",
        }
        report = self.apply()
        self.assertEqual(report["status"], "failed", report)
        self.assertEqual(self.mutations(), [])

    def test_foreign_scratch_directory_is_not_adopted(self):
        scratch = self.runtime / "khazlai-example.worker"
        scratch.mkdir(mode=0o700)
        sentinel = scratch / "unmanaged"
        sentinel.write_text("preserve")
        report = self.apply()
        self.assertEqual(report["status"], "failed", report)
        self.assertEqual(sentinel.read_text(), "preserve")
        self.assertEqual(self.mutations(), [])

    def test_gateway_start_requires_scope_for_inactive_dependencies(self):
        self.apply()
        lifecycle.stop_stack("example", services=["worker", "gateway"], execute=True)
        self.manager.commands.clear()
        report = self.apply(services=["gateway"])
        self.assertEqual(report["status"], "blocked", report)
        self.assertIn("worker", report["outside_scope"])
        self.assertEqual(self.mutations(), [])

    def test_gateway_foreign_container_is_never_stopped(self):
        self.apply()
        foreign = {"id": "cd" * 32, "conmon": 999}
        self.manager.containers["khazlai-example.gateway"] = foreign.copy()
        self.manager.commands.clear()
        report = lifecycle.stop_stack("example", services=["gateway"], execute=True)
        self.assertEqual(report["status"], "failed", report)
        self.assertEqual(self.mutations(), [])
        self.assertEqual(self.manager.containers["khazlai-example.gateway"], foreign)

    def test_gateway_safety_override_is_required_before_start(self):
        reload_manager = self.manager._reload

        def unsafe_reload():
            reload_manager()
            gateway = self.manager.units["khazlai-example.gateway.service"]
            gateway["ExecStopPost"] = "unsafe removal by name"

        with mock.patch.object(self.manager, "_reload", unsafe_reload):
            report = self.apply()
        self.assertEqual(report["status"], "failed", report)
        self.assertTrue(report["recovery_required"])
        self.assertFalse(any(command[2] == "start" for command in self.mutations()))

    def test_repeated_busy_lock_does_not_leak_descriptors(self):
        self.apply()
        before = set(os.listdir("/proc/self/fd"))
        with lifecycle.locked_session("example"):
            held = set(os.listdir("/proc/self/fd"))
            for _ in range(3):
                self.assertEqual(self.apply()["status"], "blocked")
                self.assertEqual(set(os.listdir("/proc/self/fd")), held)
        self.assertEqual(set(os.listdir("/proc/self/fd")), before)

    def test_session_replacement_blocks_mutation(self):
        original = lifecycle._host_gates

        def replace(*args):
            original(*args)
            self.root.rename(self.root.with_name("displaced"))
            self.root.mkdir(mode=0o700)
            (self.root / "foreign").write_text("preserve")

        with mock.patch.object(lifecycle, "_host_gates", replace):
            report = self.apply()
        self.assertEqual(report["status"], "failed", report)
        self.assertEqual(self.mutations(), [])
        self.assertEqual((self.root / "foreign").read_text(), "preserve")

    def test_interrupted_first_registration_is_recoverable(self):
        real_symlink = os.symlink
        fired = []

        def interrupt(target, link, **kwargs):
            result = real_symlink(target, link, **kwargs)
            if link.endswith(".container") and not fired:
                fired.append(link)
                raise KeyboardInterrupt
            return result

        with mock.patch.object(os, "symlink", interrupt):
            report = self.apply()
        self.assertEqual(report["status"], "interrupted", report)
        self.assertTrue(report["recovery_required"])
        recovered = lifecycle.recover_stack("example", execute=True)
        self.assertEqual(recovered["status"], "recovered", recovered)
        self.assertFalse((self.root / "pending.json").exists())

    def test_interrupted_temporary_selection_is_recoverable(self):
        real_symlink = os.symlink
        fired = []

        def interrupt(target, link, **kwargs):
            result = real_symlink(target, link, **kwargs)
            if link == ".current-new" and not fired:
                fired.append(link)
                raise KeyboardInterrupt
            return result

        with mock.patch.object(os, "symlink", interrupt):
            report = self.apply()
        self.assertEqual(report["status"], "interrupted", report)
        recovered = lifecycle.recover_stack("example", execute=True)
        self.assertEqual(recovered["status"], "recovered", recovered)
        self.assertFalse((self.root / ".current-new").is_symlink())
        self.assertFalse((self.root / "pending.json").exists())

    def test_update_failure_boundaries_restore_running_selection(self):
        for phase in (
            "links",
            "stop",
            "current",
            "reload",
            "start",
            "previous",
            "clear",
        ):
            with (
                self.subTest(phase=phase),
                tempfile.TemporaryDirectory() as temporary,
                ExitStack() as patches,
            ):
                setup, store, _, runtime = fx = fixture(temporary)
                manager = FakeManager(runtime)
                for patcher in patched(fx, manager):
                    patches.enter_context(patcher)
                first = lifecycle.apply_stack(setup, store, execute=True)
                self.assertEqual(first["status"], "applied", first)
                candidate = copy.deepcopy(setup)
                svc(candidate, "worker")["settings"]["models"]["chat"][
                    "context_size"
                ] = 8192
                stage = str(Path(temporary) / "updated")
                generation_stage.stage_generation(candidate, store, stage, execute=True)
                generation_store.publish_generation(
                    candidate, store, stage, execute=True
                )
                fired = []
                real_manager = manager
                real_switch = lifecycle.session.switch_selection
                real_links = lifecycle.session.create_links
                real_clear = lifecycle.session.clear_pending

                def fail_once(name, phase=phase, fired=fired):
                    if phase == name and not fired:
                        fired.append(name)
                        raise OSError(f"injected {name}")

                def manager_call(argv, _real=real_manager, _fail=fail_once, **kwargs):
                    result = _real(argv, **kwargs)
                    if argv[:2] == ["systemctl", "--user"]:
                        _fail("reload" if argv[2] == "daemon-reload" else argv[2])
                    return result

                def switch(
                    root_fd,
                    link,
                    generation,
                    _real=real_switch,
                    _fail=fail_once,
                ):
                    result = _real(root_fd, link, generation)
                    _fail(link.lstrip("."))
                    return result

                def links(*args, _real=real_links, _fail=fail_once):
                    result = _real(*args)
                    _fail("links")
                    return result

                def clear(*args, _real=real_clear, _fail=fail_once):
                    _fail("clear")
                    return _real(*args)

                with (
                    mock.patch.object(host, "capture", manager_call),
                    mock.patch.object(lifecycle.session, "switch_selection", switch),
                    mock.patch.object(lifecycle.session, "create_links", links),
                    mock.patch.object(lifecycle.session, "clear_pending", clear),
                ):
                    report = lifecycle.apply_stack(candidate, store, execute=True)
                self.assertTrue(fired)
                self.assertEqual(report["status"], "failed", report)
                if report["recovery_required"]:
                    recovered = lifecycle.recover_stack("example", execute=True)
                    self.assertEqual(recovered["status"], "recovered", recovered)
                root = runtime / "khazlai" / "example"
                self.assertEqual(
                    os.readlink(root / ".current"),
                    "generations/" + first["generation_id"],
                )
                self.assertFalse((root / "pending.json").exists())
                self.assertTrue(
                    all(
                        unit["ActiveState"] == "active"
                        for name, unit in manager.units.items()
                        if name.endswith(".service")
                    )
                )

    def test_recover_rechecks_raw_quadlet_conflicts(self):
        real_manager = self.manager

        def interrupt(argv, **kwargs):
            if argv[:3] == ["systemctl", "--user", "daemon-reload"]:
                raise KeyboardInterrupt
            return real_manager(argv, **kwargs)

        with mock.patch.object(host, "capture", interrupt):
            report = self.apply()
        self.assertEqual(report["status"], "interrupted", report)
        self.assertTrue((self.root / "pending.json").exists())
        (self.runtime / "containers" / "systemd" / "container.d").mkdir(parents=True)
        self.manager.commands.clear()
        report = lifecycle.recover_stack("example", execute=True)
        self.assertEqual(report["status"], "failed", report)
        self.assertTrue((self.root / "pending.json").exists())
        self.assertEqual(self.mutations(), [])

    def test_recovery_cancels_and_restarts_activating_gateway(self):
        self.apply()
        gen = os.readlink(self.root / ".current").split("/")[-1]
        gateway = self.manager.units["khazlai-example.gateway.service"]
        container = self.manager.containers["khazlai-example.gateway"]
        self.assertEqual(container["conmon"], int(gateway["MainPID"]))
        gateway["ActiveState"] = "activating"
        gateway["SubState"] = "start"
        gateway["Job"] = "777"
        pending = {
            "kind": "khazlai_pending",
            "schema_version": 1,
            "old": gen,
            "old_previous": None,
            "new": gen,
            "touched": ["gateway"],
            "prior_active": ["gateway"],
            "new_links": [],
        }
        pending_path = self.root / "pending.json"
        pending_path.write_text(json.dumps(pending))
        pending_path.chmod(0o600)
        self.manager.commands.clear()
        report = lifecycle.recover_stack("example", execute=True)
        self.assertEqual(report["status"], "recovered", report)
        mutations = self.mutations()
        self.assertIn(["systemctl", "--user", "cancel", "777"], mutations)
        self.assertIn(
            [
                "systemctl",
                "--user",
                "stop",
                "khazlai-example.gateway.service",
            ],
            mutations,
        )
        self.assertIn(
            [
                "systemctl",
                "--user",
                "start",
                "khazlai-example.gateway.service",
            ],
            mutations,
        )
        self.assertFalse(pending_path.exists())
        self.assertEqual(gateway["ActiveState"], "active")


CONTROL_BODIES = {
    "50-CPUWeight.conf": "# systemd runtime control\n[Service]\nCPUWeight=100\n",
    "50-IOWeight.conf": "# systemd runtime control\n[Service]\nIOWeight=100\n",
}


CONTROL_BODIES = {
    "50-CPUWeight.conf": "# systemd runtime control\n[Service]\nCPUWeight=100\n",
    "50-IOWeight.conf": "# systemd runtime control\n[Service]\nIOWeight=100\n",
}


class RuntimeControlDropinTests(unittest.TestCase):
    UNIT = "khazlai-example.gateway.service"

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.fx = fixture(temporary.name)
        self.setup, self.store, _, self.runtime = self.fx
        self.manager = FakeManager(self.runtime)
        patches = ExitStack()
        self.addCleanup(patches.close)
        for patcher in patched(self.fx, self.manager):
            patches.enter_context(patcher)
        self.assertEqual(
            lifecycle.apply_stack(self.setup, self.store, execute=True)["status"],
            "applied",
        )

    def _control_dir(self, unit=None):
        unit = unit or self.UNIT
        return self.runtime / "systemd" / "user.control" / (unit + ".d")

    def _attach(self, contents, mode=0o644, unit=None):
        unit = unit or self.UNIT
        directory = self._control_dir(unit)
        directory.mkdir(parents=True, exist_ok=True)
        paths = []
        for name, data in contents.items():
            path = directory / name
            if data is None:  # sentinel: symlink to a file with the same body
                target = self.runtime / "systemd" / (name + ".real")
                target.write_text(CONTROL_BODIES[name])
                os.symlink(target, path)
            else:
                path.write_text(data)
                path.chmod(mode)
            paths.append(str(path))
        row = self.manager.units[unit]
        row["DropInPaths"] = " ".join(
            p for p in (row.get("DropInPaths") or "").split() if "user.control" not in p
        )
        row["DropInPaths"] = " ".join(
            p for p in (row["DropInPaths"] + " " + " ".join(paths)).split() if p
        )
        return directory

    def _detach(self, unit=None):
        row = self.manager.units[unit or self.UNIT]
        row["DropInPaths"] = " ".join(
            p for p in row["DropInPaths"].split() if "user.control" not in p
        )
        directory = self._control_dir(unit)
        if directory.is_symlink():
            directory.unlink()
        elif directory.is_dir():
            for path in directory.iterdir():
                path.unlink()
            directory.rmdir()

    def _assert_rejected(self):
        self.manager.commands.clear()
        self.assertEqual(lifecycle.stack_status("example")["status"], "failed")
        self.assertEqual(
            lifecycle.stop_stack("example", execute=True)["status"], "failed"
        )
        self.assertFalse(
            any(
                command[:2] == ["systemctl", "--user"]
                and command[2] in {"start", "stop", "cancel", "daemon-reload"}
                for command in self.manager.commands
            )
        )

    def test_default_control_dropins_keep_gateway_owned(self):
        self._attach(CONTROL_BODIES)
        self.assertEqual(lifecycle.stack_status("example")["status"], "observed")
        self.assertEqual(
            lifecycle.preflight(self.setup, self.store)["status"],
            "preflight_passed",
        )
        self.assertEqual(
            lifecycle.stop_stack("example", execute=True)["status"], "stopped"
        )

    def test_nondefault_or_tampered_control_files_fail(self):
        cases = [
            "# systemd runtime control\n[Service]\nCPUWeight=200\n",
            "# c\n[Service]\nCPUWeight=100\nExecStop=/bin/false\n",
            "# c\n[Service]\nCPUWeight=100\n[Install]\nWantedBy=x\n",
            "# c\n[Service]\n",
            "# c\n[Service]\nCPUWeight=100\nCPUWeight=100\n",
        ]
        for body in cases:
            with self.subTest(body=body):
                self._attach(
                    {
                        "50-CPUWeight.conf": body,
                        "50-IOWeight.conf": CONTROL_BODIES["50-IOWeight.conf"],
                    }
                )
                self._assert_rejected()
                self._detach()

    def test_control_file_metadata_and_location_rejections(self):
        # wrong mode
        self._attach(CONTROL_BODIES, mode=0o666)
        self._assert_rejected()
        self._detach()
        # file is a symlink
        self._attach(
            {
                "50-CPUWeight.conf": None,
                "50-IOWeight.conf": CONTROL_BODIES["50-IOWeight.conf"],
            }
        )
        self._assert_rejected()
        self._detach()
        # parent directory is a symlink
        real_dir = self.runtime / "systemd" / "elsewhere"
        real_dir.mkdir(parents=True)
        for name, data in CONTROL_BODIES.items():
            target = real_dir / name
            target.write_text(data)
            target.chmod(0o644)
        control_root = self.runtime / "systemd" / "user.control"
        control_root.mkdir(exist_ok=True)
        directory = self._control_dir()
        os.symlink(real_dir, directory)
        row = self.manager.units[self.UNIT]
        row["DropInPaths"] = " ".join(
            (row.get("DropInPaths") or "").split()
            + [str(directory / name) for name in CONTROL_BODIES]
        )
        self._assert_rejected()
        self._detach()
        # correct files under a different unit's directory
        other = self._control_dir("khazlai-example.other.service")
        other.mkdir(parents=True)
        foreign = []
        for name, data in CONTROL_BODIES.items():
            target = other / name
            target.write_text(data)
            target.chmod(0o644)
            foreign.append(str(target))
        row = self.manager.units[self.UNIT]
        row["DropInPaths"] = " ".join((row.get("DropInPaths") or "").split() + foreign)
        self._assert_rejected()
        self._detach()
        # unknown control file name
        self._attach({"50-MemoryHigh.conf": "[Service]\nMemoryHigh=1G\n"})
        self._assert_rejected()
        self._detach()


class RendererVersionRetentionTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.fx = fixture(temporary.name)
        self.setup, self.store, _, self.runtime = self.fx
        self.manager = FakeManager(self.runtime)
        patches = ExitStack()
        self.addCleanup(patches.close)
        for patcher in patched(self.fx, self.manager):
            patches.enter_context(patcher)
        self.root = self.runtime / "khazlai" / "example"

    def _record_path(self, generation_id):
        return self.root / "generations" / generation_id / "record.json"

    def _record(self, generation_id):
        return json.loads(self._record_path(generation_id).read_text())

    def _native_pids(self):
        return {
            name: self.manager.units[name]["MainPID"]
            for name in (
                "khazlai-example.worker.service",
                "khazlai-example.image-service.service",
            )
        }

    def _legacy_apply(self):
        def legacy_record_bytes(bundle, **kwargs):
            document = {
                "kind": "khazlai-session-generation",
                "schema_version": 1,
                "generation_id": bundle["generation_id"],
                "store_root": bundle["store_root"],
                "resolved_setup": bundle["resolved_setup"],
                "service_revisions": {
                    entry["id"]: entry["revision"] for entry in bundle["services"]
                },
            }
            return (
                json.dumps(
                    document,
                    sort_keys=True,
                    indent=2,
                    ensure_ascii=False,
                    allow_nan=False,
                )
                + "\n"
            ).encode("utf-8")

        stage = str(self.runtime.parent / "legacy-stage")
        with (
            mock.patch.dict(generation.RENDERER_VERSIONS, {"bifrost": 2}),
            mock.patch.object(lifecycle.session, "record_bytes", legacy_record_bytes),
        ):
            generation_stage.stage_generation(
                self.setup, self.store, stage, execute=True
            )
            generation_store.publish_generation(
                self.setup, self.store, stage, execute=True
            )
            report = lifecycle.apply_stack(self.setup, self.store, execute=True)
        self.assertEqual(report["status"], "applied", report)
        return report["generation_id"]

    def test_legacy_v1_record_survives_renderer_upgrade(self):
        generation_id = self._legacy_apply()
        record = self._record(generation_id)
        self.assertEqual(record["schema_version"], 1)
        self.assertNotIn("renderer_versions", record)
        record_bytes_before = self._record_path(generation_id).read_bytes()
        self.assertEqual(lifecycle.stack_status("example")["status"], "observed")
        self.manager.commands.clear()
        preview = lifecycle.stop_stack("example")
        self.assertEqual(preview["status"], "planned", preview)
        self.assertFalse(
            any(
                command[:2] == ["systemctl", "--user"]
                and command[2] in {"start", "stop", "cancel", "daemon-reload"}
                for command in self.manager.commands
            )
        )
        self.assertEqual(
            self._record_path(generation_id).read_bytes(), record_bytes_before
        )

    def test_apply_v3_gateway_only_and_rollback_restores_v1(self):
        old_gen = self._legacy_apply()
        old_gateway_path = (
            self._record_path(old_gen).parent / "khazlai-example.gateway.container"
        )
        old_unit_bytes = old_gateway_path.read_bytes()
        old_record_bytes = self._record_path(old_gen).read_bytes()
        natives = self._native_pids()

        stage = str(self.runtime.parent / "candidate-stage")
        generation_stage.stage_generation(self.setup, self.store, stage, execute=True)
        generation_store.publish_generation(self.setup, self.store, stage, execute=True)

        preview = lifecycle.apply_stack(
            self.setup, self.store, services=["worker"], execute=False
        )
        self.assertEqual(preview["status"], "blocked", preview)
        self.assertEqual(preview["outside_scope"], ["gateway"])

        self.manager.commands.clear()
        gw_preview = lifecycle.apply_stack(
            self.setup, self.store, services=["gateway"], execute=False
        )
        self.assertEqual(gw_preview["changed_services"], ["gateway"])
        self.assertFalse(
            any(
                c[:2] == ["systemctl", "--user"]
                and c[2] in {"start", "stop", "cancel", "daemon-reload"}
                for c in self.manager.commands
            )
        )

        report = lifecycle.apply_stack(
            self.setup, self.store, services=["gateway"], execute=True
        )
        self.assertEqual(report["status"], "applied", report)
        self.assertNotEqual(report["generation_id"], old_gen)
        v3_gen = report["generation_id"]
        # only the gateway unit was stopped/restarted
        writes = [
            c
            for c in self.manager.commands
            if c[:2] == ["systemctl", "--user"]
            and c[2] in {"start", "stop", "cancel", "daemon-reload"}
        ]
        self.assertEqual(
            writes,
            [
                ["systemctl", "--user", "stop", "khazlai-example.gateway.service"],
                ["systemctl", "--user", "daemon-reload"],
                ["systemctl", "--user", "start", "khazlai-example.gateway.service"],
            ],
        )
        self.assertEqual(self._native_pids(), natives)
        record = self._record(v3_gen)
        self.assertEqual(record["schema_version"], 2)
        self.assertEqual(
            record["renderer_versions"],
            {"bifrost": 4, "generation": 1, "llama_cpp": 1, "stable_diffusion_cpp": 1},
        )

        self.manager.commands.clear()
        back_preview = lifecycle.rollback_stack("example")
        self.assertEqual(back_preview["status"], "planned", back_preview)
        self.assertEqual(back_preview["generation_id"], old_gen)
        self.assertEqual(back_preview["changed_services"], ["gateway"])
        self.assertFalse(
            any(
                c[:2] == ["systemctl", "--user"]
                and c[2] in {"start", "stop", "cancel", "daemon-reload"}
                for c in self.manager.commands
            )
        )

        back = lifecycle.rollback_stack("example", execute=True)
        self.assertEqual(back["status"], "rolled_back", back)
        self.assertEqual(back["generation_id"], old_gen)
        writes = [
            c
            for c in self.manager.commands
            if c[:2] == ["systemctl", "--user"]
            and c[2] in {"start", "stop", "cancel", "daemon-reload"}
        ]
        self.assertEqual(
            writes,
            [
                ["systemctl", "--user", "stop", "khazlai-example.gateway.service"],
                ["systemctl", "--user", "daemon-reload"],
                ["systemctl", "--user", "start", "khazlai-example.gateway.service"],
            ],
        )
        self.assertEqual(self._native_pids(), natives)
        self.assertEqual(old_gateway_path.read_bytes(), old_unit_bytes)
        self.assertEqual(self._record_path(old_gen).read_bytes(), old_record_bytes)
        self.assertEqual(os.readlink(self.root / ".previous").split("/")[-1], v3_gen)
        # legacy session is usable for reads and owned stop after upgrade
        with lifecycle.locked_session("example"):
            pass
        self.assertEqual(
            lifecycle.stack_logs("example", "gateway")["status"], "logs_read"
        )
        self.assertEqual(
            lifecycle.stop_stack("example", execute=True)["status"], "stopped"
        )

    def test_rollback_preview_and_execute_return_to_v3(self):
        old_gen = self._legacy_apply()
        stage = str(self.runtime.parent / "candidate-stage")
        generation_stage.stage_generation(self.setup, self.store, stage, execute=True)
        generation_store.publish_generation(self.setup, self.store, stage, execute=True)
        report = lifecycle.apply_stack(
            self.setup, self.store, services=["gateway"], execute=True
        )
        self.assertEqual(report["status"], "applied", report)
        v3_gen = report["generation_id"]
        natives = self._native_pids()
        # now rollback to v1, then forward-rollback to v3
        self.assertEqual(
            lifecycle.rollback_stack("example", execute=True)["status"],
            "rolled_back",
        )
        self.assertEqual(os.readlink(self.root / ".current").split("/")[-1], old_gen)
        preview = lifecycle.rollback_stack("example")
        self.assertEqual(preview["status"], "planned", preview)
        self.assertEqual(preview["generation_id"], v3_gen)
        forward = lifecycle.rollback_stack("example", execute=True)
        self.assertEqual(forward["status"], "rolled_back", forward)
        self.assertEqual(forward["generation_id"], v3_gen)
        self.assertEqual(self._native_pids(), natives)
        self.assertEqual(
            lifecycle.stop_stack("example", execute=True)["status"], "stopped"
        )

    def test_record_version_tampering_fails_closed(self):
        generation_id = self._legacy_apply()
        path = self._record_path(generation_id)
        original = path.read_bytes()
        record = json.loads(original)
        legacy_map = {
            "generation": 1,
            "llama_cpp": 1,
            "stable_diffusion_cpp": 1,
            "bifrost": 2,
        }
        cases = [
            {**record, "schema_version": 2},
            {**record, "schema_version": 2, "renderer_versions": None},
            {
                **record,
                "schema_version": 2,
                "renderer_versions": {**legacy_map, "extra": 1},
            },
            {
                **record,
                "schema_version": 2,
                "renderer_versions": {**legacy_map, "bifrost": 999},
            },
            {
                **record,
                "schema_version": 2,
                "renderer_versions": {**legacy_map, "generation": True},
            },
            {**record, "schema_version": True},
            {**record, "schema_version": 3},
            {**record, "schema_version": "2"},
        ]
        for tampered in cases:
            with self.subTest(
                schema=tampered.get("schema_version"),
                rv=tampered.get("renderer_versions"),
            ):
                tampered_bytes = json.dumps(tampered).encode()
                path.write_bytes(tampered_bytes)
                self.manager.commands.clear()
                self.assertEqual(lifecycle.stack_status("example")["status"], "failed")
                self.assertEqual(
                    lifecycle.stop_stack("example", execute=True)["status"],
                    "failed",
                )
                self.assertFalse(
                    any(
                        command[:2] == ["systemctl", "--user"]
                        and command[2] in {"start", "stop", "cancel", "daemon-reload"}
                        for command in self.manager.commands
                    )
                )
                self.assertEqual(path.read_bytes(), tampered_bytes)
        path.write_bytes(original)
        self.assertEqual(lifecycle.stack_status("example")["status"], "observed")

    def test_tampered_previous_record_blocks_rollback(self):
        self._legacy_apply()
        stage = str(self.runtime.parent / "candidate-stage")
        generation_stage.stage_generation(self.setup, self.store, stage, execute=True)
        generation_store.publish_generation(self.setup, self.store, stage, execute=True)
        report = lifecycle.apply_stack(
            self.setup, self.store, services=["gateway"], execute=True
        )
        self.assertEqual(report["status"], "applied", report)
        previous = os.readlink(self.root / ".previous").split("/")[-1]
        path = self._record_path(previous)
        tampered = json.loads(path.read_text())
        legacy_map = {
            "generation": 1,
            "llama_cpp": 1,
            "stable_diffusion_cpp": 1,
            "bifrost": 999,
        }
        tampered["renderer_versions"] = legacy_map
        path.write_text(json.dumps(tampered))
        self.manager.commands.clear()
        result = lifecycle.rollback_stack("example", execute=True)
        self.assertEqual(result["status"], "failed", result)
        self.assertFalse(
            any(
                command[:2] == ["systemctl", "--user"]
                and command[2] in {"start", "stop", "cancel", "daemon-reload"}
                for command in self.manager.commands
            )
        )
        self.assertEqual(
            os.readlink(self.root / ".current").split("/")[-1],
            report["generation_id"],
        )

    def test_failed_v3_apply_recovers_to_legacy_v1(self):
        old_gen = self._legacy_apply()
        old_gateway_bytes = (
            self._record_path(old_gen).parent / "khazlai-example.gateway.container"
        ).read_bytes()
        stage = str(self.runtime.parent / "candidate-stage")
        generation_stage.stage_generation(self.setup, self.store, stage, execute=True)
        generation_store.publish_generation(self.setup, self.store, stage, execute=True)

        real_manager = self.manager
        fired = []

        def fail_once(argv, **kwargs):
            if not fired and argv == [
                "systemctl",
                "--user",
                "start",
                "khazlai-example.gateway.service",
            ]:
                fired.append(True)
                return 1, "gateway start failed"
            return real_manager(argv, **kwargs)

        original_verify = lifecycle.verify_store
        store_fired = []

        def fail_store(setup, store, **kwargs):
            if not store_fired and len(fired) == 1:
                store_fired.append(True)
                return {"status": "failed"}
            return original_verify(setup, store, **kwargs)

        with (
            mock.patch.object(host, "capture", fail_once),
            mock.patch.object(lifecycle, "verify_store", fail_store),
        ):
            report = lifecycle.apply_stack(self.setup, self.store, execute=True)
        self.assertEqual(report["status"], "failed", report)
        self.assertTrue((self.root / "pending.json").exists())

        preview = lifecycle.recover_stack("example")
        self.assertEqual(preview["status"], "planned", preview)
        report = lifecycle.recover_stack("example", execute=True)
        self.assertEqual(report["status"], "recovered", report)
        self.assertFalse((self.root / "pending.json").exists())
        self.assertEqual(os.readlink(self.root / ".current").split("/")[-1], old_gen)
        self.assertEqual(
            (
                self._record_path(old_gen).parent / "khazlai-example.gateway.container"
            ).read_bytes(),
            old_gateway_bytes,
        )
        gateway = self.manager.units["khazlai-example.gateway.service"]
        self.assertEqual(gateway["ActiveState"], "active")
        self.assertEqual(lifecycle.stack_status("example")["status"], "observed")

    def test_record_bytes_rejects_malformed_renderer_map(self):
        from test_generation import pure_generate as gen_pure
        from test_generation import setup_profile as gen_profile

        from khazlai_ctl import session_io

        bundle = gen_pure(gen_profile())
        legacy = {
            "generation": 1,
            "llama_cpp": 1,
            "stable_diffusion_cpp": 1,
            "bifrost": 2,
        }
        bad_maps = [
            {},  # empty
            None,  # null
            {**legacy, "extra": 1},  # extra key
            {**legacy, "bifrost": True},  # bool version
            {"generation": 1, "llama_cpp": 1},  # missing components
        ]
        for schema in (1, 2):
            for bad in bad_maps:
                tampered = {**bundle, "renderer_versions": bad}
                with (
                    self.subTest(schema=schema, bad=bad),
                    self.assertRaises(lifecycle.archive.ArchiveError),
                ):
                    session_io.record_bytes(tampered, schema_version=schema)
        # a v3 bundle cannot be serialized as a v1 record
        with self.assertRaises(lifecycle.archive.ArchiveError):
            session_io.record_bytes(bundle, schema_version=1)
