import copy
import hashlib
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from test_generation import setup_profile, svc

from khazlai_ctl import (
    generation_stage,
    generation_store,
    host,
    lifecycle,
)


class FakeManager:
    def __init__(self, runtime):
        self.runtime = Path(runtime)
        self.units = {}
        self.containers = {}
        self.images = set()
        self.journal = {}
        self.commands = []
        self.stalled = set()
        self.next_job = 100
        self.next_pid = 4000

    def _podman(self, argv):
        if argv[:5] == [
            "podman",
            "--remote=false",
            "image",
            "inspect",
            "--format",
        ]:
            fmt = argv[-2]
            ref = argv[-1]
            if ref not in self.images:
                return 1, "no such image"
            if fmt == "{{json .Id}}":
                return 0, json.dumps(ref)
            return 0, json.dumps([ref])
        if argv[:4] == ["podman", "--remote=false", "container", "exists"]:
            return (
                0
                if argv[4] in self.containers
                or any(m["id"] == argv[4] for m in self.containers.values())
                else 1
            ), ""
        if argv[:4] == ["podman", "--remote=false", "container", "rm"]:
            for name, meta in list(self.containers.items()):
                if meta["id"] == argv[-1]:
                    del self.containers[name]
            return 0, ""
        if argv[:4] == [
            "podman",
            "--remote=false",
            "container",
            "inspect",
        ]:
            meta = self.containers.get(argv[-1])
            if meta is None:
                return 1, "no such container"
            return 0, meta["id"] + " " + str(meta["conmon"]) + "\n"
        return 1, "unsupported podman"

    def _props(self, name):
        return self.units.get(
            name,
            {
                "LoadState": "not-found",
                "ActiveState": "inactive",
                "SubState": "dead",
                "FragmentPath": "",
                "SourcePath": "",
                "DropInPaths": "",
                "Job": "0",
                "MainPID": "0",
            },
        )

    def _reload(self):
        sd = self.runtime / "systemd" / "user"
        cd = self.runtime / "containers" / "systemd"
        live_sources = set()
        if sd.is_dir():
            for link in sd.iterdir():
                if link.name.endswith((".service", ".target")):
                    live_sources.add(link.name)
                    existing = self.units.get(link.name, {})
                    existing.update(
                        {
                            "LoadState": "loaded",
                            "FragmentPath": str(link),
                            "SourcePath": "",
                            "DropInPaths": "",
                        }
                    )
                    existing.setdefault("ActiveState", "inactive")
                    existing.setdefault("SubState", "dead")
                    existing.setdefault("Job", "0")
                    existing.setdefault("MainPID", "0")
                    existing.setdefault("ExecStop", "")
                    existing.setdefault("ExecStopPost", "")
                    existing.setdefault("KillMode", "control-group")
                    self.units[link.name] = existing
        if cd.is_dir():
            for link in cd.iterdir():
                if link.name.endswith(".container"):
                    unit = link.name[: -len(".container")] + ".service"
                    live_sources.add(unit)
                    generated = self.runtime / "systemd" / "generator" / unit
                    generated.parent.mkdir(parents=True, exist_ok=True)
                    generated.write_text("# generated\n")
                    existing = self.units.get(unit, {})
                    existing.update(
                        {
                            "LoadState": "loaded",
                            "FragmentPath": str(generated),
                            "SourcePath": str(link),
                            "DropInPaths": "",
                        }
                    )
                    existing.setdefault("ActiveState", "inactive")
                    existing.setdefault("SubState", "dead")
                    existing.setdefault("Job", "0")
                    existing.setdefault("MainPID", "0")
                    safety = sd / f"{unit}.d" / "zz-khazlai.conf"
                    existing["DropInPaths"] = str(safety) if safety.is_symlink() else ""
                    existing["ExecStop"] = (
                        "" if safety.is_symlink() else "unsafe name removal"
                    )
                    existing["ExecStopPost"] = existing["ExecStop"]
                    existing["KillMode"] = (
                        "control-group" if safety.is_symlink() else "mixed"
                    )
                    self.units[unit] = existing
        for name, unit in list(self.units.items()):
            if (
                unit.get("FragmentPath")
                and str(self.runtime) in unit["FragmentPath"]
                and name not in live_sources
                and unit.get("ActiveState") != "active"
            ):
                del self.units[name]

    def _start(self, name):
        unit = self.units.get(name)
        if not unit or unit.get("LoadState") != "loaded":
            return 5, "Unit not found"
        job = str(self.next_job)
        self.next_job += 1
        unit["Job"] = job
        if name in self.stalled:
            return 0, ""
        unit["ActiveState"] = "active"
        unit["SubState"] = "running"
        pid = self.next_pid
        self.next_pid += 1
        unit["MainPID"] = str(pid)
        unit["Job"] = "0"
        if str(unit.get("SourcePath", "")).endswith(".container"):
            self.containers[name[: -len(".service")]] = {
                "id": f"{pid:064x}",
                "conmon": pid,
            }
        return 0, ""

    def _stop(self, name):
        unit = self.units.get(name)
        if not unit:
            return 5, "Unit not found"
        unit["ActiveState"] = "inactive"
        unit["SubState"] = "dead"
        unit["MainPID"] = "0"
        if str(unit.get("SourcePath", "")).endswith(".container"):
            self.containers.pop(name[: -len(".service")], None)
        return 0, ""

    def __call__(self, argv, *, timeout=30.0, output_limit=65536, env=None):
        self.commands.append(list(argv))
        if argv[:3] == ["systemctl", "--user", "show"]:
            prop_arg = next(a for a in argv if a.startswith("--property="))
            fields = prop_arg.split("=", 1)[1].split(",")
            if len(argv) == 4:
                props = {
                    "Version": "fake-1",
                    "UnitPath": str(self.runtime / "systemd" / "user"),
                }
            else:
                props = self._props(argv[-1])
            return 0, "".join(f"{k}={props.get(k, '')}\n" for k in fields)
        if argv[:3] == ["systemctl", "--user", "daemon-reload"]:
            self._reload()
            return 0, ""
        if argv[:3] == ["systemctl", "--user", "cancel"]:
            job = argv[3]
            for unit in self.units.values():
                if unit.get("Job") == job:
                    unit["Job"] = "0"
                    unit["ActiveState"] = "inactive"
                    unit["SubState"] = "dead"
            return 0, ""
        if argv[:3] == ["systemctl", "--user", "start"]:
            return self._start(argv[3])
        if argv[:3] == ["systemctl", "--user", "stop"]:
            return self._stop(argv[3])
        if argv[:2] == ["journalctl", "--user"]:
            unit = argv[argv.index("-u") + 1]
            return 0, self.journal.get(unit, "")
        if argv[0].endswith("quadlet"):
            source = Path((env or {})["QUADLET_UNIT_DIRS"])
            return 0, "\n".join(
                path.with_suffix(".service").name for path in source.glob("*.container")
            )
        if argv[:2] == ["systemd-analyze", "verify"]:
            return 0, ""
        return self._podman(argv)


def fixture(tmp):
    runtime = Path(tmp) / "run"
    runtime.mkdir(mode=0o700)
    setup = setup_profile()
    models_dir = Path(tmp) / "models"
    models_dir.mkdir()
    secrets = Path(tmp) / "secrets"
    secrets.mkdir()
    env_file = secrets / "gateway.env"
    env_file.write_text("TOKEN=x\n")
    env_file.chmod(0o600)
    for model in setup["models"]:
        for entry in model["files"]:
            rel = Path(entry["path"]).name
            target = models_dir / rel
            target.write_bytes(f"weights:{entry['path']}".encode())
            entry["path"] = str(target)
            entry["sha256"] = hashlib.sha256(target.read_bytes()).hexdigest()
    svc(setup, "gateway")["environment_files"] = [str(env_file)]
    binaries = Path(tmp) / "bin"
    binaries.mkdir()
    for service in setup["services"]:
        if service["component"] == "bifrost":
            continue
        executable = binaries / service["id"]
        executable.write_bytes(b"fixture executable")
        executable.chmod(0o700)
        service["payload"]["executable"] = str(executable)
        manifest = binaries / (service["id"] + ".artifacts.json")
        manifest.write_bytes(b"{}")
        service["payload"]["artifact_manifest"] = str(manifest)
        service["payload"]["artifact_manifest_sha256"] = hashlib.sha256(
            b"{}"
        ).hexdigest()
    store = str(Path(tmp) / "store")
    stage = str(Path(tmp) / "stage")
    generation_stage.stage_generation(setup, store, stage, execute=True)
    generation_store.publish_generation(setup, store, stage, execute=True)
    return setup, store, stage, runtime


def patched(fx, manager):
    setup, _store, _stage, runtime = fx
    image = svc(setup, "gateway")["payload"]["image"]
    manager.images.add(image)
    return [
        mock.patch.object(host, "runtime_directory", lambda: str(runtime)),
        mock.patch.object(host, "os_release_id", lambda: "fedora"),
        mock.patch.object(
            host,
            "quadlet_generator",
            lambda: "/usr/libexec/podman/quadlet",
        ),
        mock.patch.object(host, "device_accessible", lambda device: (True, "ok")),
        mock.patch.object(host, "listener_free", lambda h, p: True),
        mock.patch.object(host, "capture", manager),
        mock.patch.object(
            lifecycle.pf.generation_native,
            "verify_native_services",
            lambda *a, **k: [
                {"service": s, "status": "verified"}
                for s in ("worker", "image-service")
            ],
        ),
        mock.patch.object(
            lifecycle.pf,
            "_quadlet_roots",
            lambda *a: [str(runtime / "containers" / "systemd")],
        ),
    ]


class LifecycleTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.fx = fixture(self.tmp.name)
        self.setup, self.store, self.stage, self.runtime = self.fx
        self.manager = FakeManager(self.runtime)

    def _run(self, fn, *args, **kwargs):
        for patcher in patched(self.fx, self.manager):
            patcher.start()
            self.addCleanup(patcher.stop)
        return fn(*args, **kwargs)

    def test_preflight_passed(self):
        report = self._run(lifecycle.preflight, self.setup, self.store)
        self.assertEqual(report["status"], "preflight_passed")
        self.assertFalse(report["writes_files"])
        self.assertFalse(report["runtime_verified"])
        self.assertEqual(report["activation_scope"], "user_session")

    def test_apply_preview_then_execute(self):
        report = self._run(lifecycle.apply_stack, self.setup, self.store)
        self.assertEqual(report["status"], "planned")
        self.assertFalse(report["writes_files"])
        self.assertFalse(Path(self.runtime, "khazlai", "example").exists())
        report = self._run(lifecycle.apply_stack, self.setup, self.store, execute=True)
        self.assertEqual(report["status"], "applied")
        self.assertTrue(report["writes_files"])
        self.assertTrue(report["selection_changed"])
        root = Path(self.runtime) / "khazlai" / "example"
        self.assertTrue((root / ".current").is_symlink())
        self.assertEqual(
            os.readlink(root / ".current"),
            f"generations/{report['generation_id']}",
        )
        systemd = Path(self.runtime) / "systemd" / "user"
        self.assertTrue((systemd / "khazlai-example.worker.service").is_symlink())
        self.assertTrue((systemd / "khazlai-example.target").is_symlink())
        container = (
            Path(self.runtime)
            / "containers"
            / "systemd"
            / "khazlai-example.gateway.container"
        )
        self.assertTrue(container.is_symlink())
        for row in report["units"]:
            self.assertEqual(row["active_state"], "active")
            self.assertTrue(row["owned"])
        self.assertFalse(Path(root / "pending.json").exists())

    def test_repeat_apply_is_exact_noop(self):
        self._run(lifecycle.apply_stack, self.setup, self.store, execute=True)
        prev_link = Path(self.runtime) / "khazlai" / "example" / ".previous"
        prev = os.readlink(prev_link) if prev_link.is_symlink() else None

        def mutating():
            return [
                c
                for c in self.manager.commands
                if (
                    c[0] == "systemctl"
                    and c[2] in ("start", "stop", "daemon-reload", "cancel")
                )
                or (c[0] == "podman" and c[3] not in ("exists",) and "inspect" not in c)
            ]

        before = mutating()
        report = self._run(lifecycle.apply_stack, self.setup, self.store, execute=True)
        self.assertEqual(report["status"], "applied")
        self.assertFalse(report["writes_files"])
        self.assertFalse(report["selection_changed"])
        self.assertEqual(report["changed_services"], [])
        self.assertEqual(before, mutating())
        after = os.readlink(prev_link) if prev_link.is_symlink() else None
        self.assertEqual(after, prev)

    def test_status_and_logs(self):
        self._run(lifecycle.apply_stack, self.setup, self.store, execute=True)
        report = self._run(lifecycle.stack_status, "example")
        self.assertEqual(report["status"], "observed")
        self.assertEqual(len(report["units"]), 3)
        self.assertTrue(all(row["owned"] for row in report["units"]))
        self.manager.journal["khazlai-example.worker.service"] = "line1\nline2\n"
        report = self._run(lifecycle.stack_logs, "example", "worker", lines=10)
        self.assertEqual(report["status"], "logs_read")
        self.assertEqual(report["log"], ["line1", "line2"])

    def test_update_changed_scope_and_reuse(self):
        self._run(lifecycle.apply_stack, self.setup, self.store, execute=True)
        tuned = copy.deepcopy(self.setup)
        svc(tuned, "worker")["settings"]["models"]["chat"]["context_size"] = 8192
        stage = str(Path(self.tmp.name) / "stage2")
        generation_stage.stage_generation(tuned, self.store, stage, execute=True)
        generation_store.publish_generation(tuned, self.store, stage, execute=True)
        report = self._run(lifecycle.apply_stack, tuned, self.store, execute=True)
        self.assertEqual(report["status"], "applied")
        self.assertEqual(report["changed_services"], ["worker"])
        stopped = [
            c[3]
            for c in self.manager.commands
            if c[:3] == ["systemctl", "--user", "stop"]
        ]
        self.assertEqual(stopped, ["khazlai-example.worker.service"])
        self.assertEqual(
            self.manager.units["khazlai-example.gateway.service"]["ActiveState"],
            "active",
        )
        report = self._run(lifecycle.stack_status, "example")
        self.assertIsNotNone(report["previous_generation_id"])

    def test_rollback_restores_previous(self):
        self._run(lifecycle.apply_stack, self.setup, self.store, execute=True)
        first_gen = os.readlink(Path(self.runtime) / "khazlai" / "example" / ".current")
        tuned = copy.deepcopy(self.setup)
        svc(tuned, "worker")["settings"]["models"]["chat"]["context_size"] = 8192
        stage2 = str(Path(self.tmp.name) / "stage2")
        generation_stage.stage_generation(tuned, self.store, stage2, execute=True)
        generation_store.publish_generation(tuned, self.store, stage2, execute=True)
        self._run(lifecycle.apply_stack, tuned, self.store, execute=True)
        report = self._run(lifecycle.rollback_stack, "example", execute=True)
        self.assertEqual(report["status"], "rolled_back")
        self.assertEqual(
            os.readlink(Path(self.runtime) / "khazlai" / "example" / ".current"),
            first_gen,
        )

    def test_rollback_without_previous_blocked(self):
        self._run(lifecycle.apply_stack, self.setup, self.store, execute=True)
        report = self._run(lifecycle.rollback_stack, "example", execute=True)
        self.assertEqual(report["status"], "blocked")

    def test_scope_guard(self):
        self._run(lifecycle.apply_stack, self.setup, self.store, execute=True)
        tuned = copy.deepcopy(self.setup)
        svc(tuned, "worker")["settings"]["models"]["chat"]["context_size"] = 8192
        svc(tuned, "gateway")["listen"]["port"] = 19006
        stage2 = str(Path(self.tmp.name) / "stage2")
        generation_stage.stage_generation(tuned, self.store, stage2, execute=True)
        generation_store.publish_generation(tuned, self.store, stage2, execute=True)
        report = self._run(lifecycle.apply_stack, tuned, self.store, execute=True)
        self.assertEqual(report["status"], "blocked")
        report = self._run(
            lifecycle.apply_stack,
            tuned,
            self.store,
            services=["gateway"],
            execute=True,
        )
        self.assertEqual(report["status"], "blocked")

    def test_unknown_and_empty_scope_invalid(self):
        with self.assertRaises(ValueError):
            lifecycle._validate_services(["nope"], {"services": [{"id": "worker"}]})
        with self.assertRaises(ValueError):
            lifecycle._validate_services([], {"services": [{"id": "worker"}]})
        with self.assertRaises(ValueError):
            lifecycle._validate_services(
                ["worker", "worker"],
                {"services": [{"id": "worker"}]},
            )

    def test_pending_blocks_new_apply(self):
        self._run(lifecycle.apply_stack, self.setup, self.store, execute=True)
        root = Path(self.runtime) / "khazlai" / "example"
        pending = {
            "kind": "khazlai_pending",
            "schema_version": 1,
            "old": None,
            "old_previous": None,
            "new": os.readlink(root / ".current").split("/")[-1],
            "touched": ["worker"],
            "prior_active": [],
            "new_links": ["khazlai-example.worker.service"],
        }
        (root / "pending.json").write_text(json.dumps(pending))
        (root / "pending.json").chmod(0o600)
        report = self._run(lifecycle.apply_stack, self.setup, self.store, execute=True)
        self.assertEqual(report["status"], "blocked")
        self.assertTrue(report["recovery_required"])
        report = self._run(lifecycle.stop_stack, "example", execute=True)
        self.assertEqual(report["status"], "blocked")
        report = self._run(lifecycle.stack_status, "example")
        self.assertTrue(report["recovery_required"])

    def test_lock_busy(self):
        self._run(lifecycle.apply_stack, self.setup, self.store, execute=True)
        import fcntl

        lock = os.open(
            Path(self.runtime) / "khazlai" / "example" / ".lock",
            os.O_RDONLY,
        )
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            report = self._run(
                lifecycle.apply_stack,
                self.setup,
                self.store,
                execute=True,
            )
            self.assertEqual(report["status"], "blocked")
            report = self._run(lifecycle.stop_stack, "example", execute=True)
            self.assertEqual(report["status"], "blocked")
        finally:
            os.close(lock)

    def test_foreign_unit_refused(self):
        self.manager.units["khazlai-example.worker.service"] = {
            "LoadState": "loaded",
            "ActiveState": "active",
            "SubState": "running",
            "FragmentPath": "/etc/systemd/user/foreign.service",
            "SourcePath": "",
            "DropInPaths": "",
            "Job": "0",
            "MainPID": "0",
        }
        report = self._run(lifecycle.apply_stack, self.setup, self.store)
        self.assertEqual(report["status"], "failed")

    def test_foreign_container_refused(self):
        self.manager.containers["khazlai-example.gateway"] = {
            "id": "cd" * 32,
            "conmon": 999,
        }
        report = self._run(lifecycle.apply_stack, self.setup, self.store)
        self.assertEqual(report["status"], "failed")

    def test_model_drift_fails(self):
        self._run(lifecycle.apply_stack, self.setup, self.store, execute=True)
        model = Path(self.setup["models"][0]["files"][0]["path"])
        model.write_bytes(b"tampered")
        report = self._run(lifecycle.apply_stack, self.setup, self.store)
        self.assertEqual(report["status"], "failed")

    def test_stop_only_owned(self):
        self._run(lifecycle.apply_stack, self.setup, self.store, execute=True)
        report = self._run(
            lifecycle.stop_stack,
            "example",
            services=["worker"],
            execute=True,
        )
        self.assertEqual(report["status"], "stopped")
        self.assertEqual(
            self.manager.units["khazlai-example.worker.service"]["ActiveState"],
            "inactive",
        )
        self.assertEqual(
            self.manager.units["khazlai-example.gateway.service"]["ActiveState"],
            "active",
        )
        model = Path(self.setup["models"][0]["files"][0]["path"])
        model.unlink()
        report = self._run(
            lifecycle.stop_stack,
            "example",
            services=["image-service"],
            execute=True,
        )
        self.assertEqual(report["status"], "stopped")

    def test_locked_session_blocks_exclusive(self):
        self._run(lifecycle.apply_stack, self.setup, self.store, execute=True)
        with lifecycle.locked_session("example"):
            report = self._run(
                lifecycle.apply_stack,
                self.setup,
                self.store,
                execute=True,
            )
            self.assertEqual(report["status"], "blocked")
            report = self._run(lifecycle.stop_stack, "example", execute=True)
            self.assertEqual(report["status"], "blocked")

    def test_no_session_state(self):
        report = self._run(lifecycle.stack_status, "example")
        self.assertEqual(report["status"], "failed")
        report = self._run(lifecycle.stop_stack, "example", execute=True)
        self.assertEqual(report["status"], "failed")
        report = self._run(lifecycle.recover_stack, "example", execute=True)
        self.assertEqual(report["status"], "failed")

    def test_foreign_link_refused_on_first_apply(self):
        systemd = Path(self.runtime) / "systemd" / "user"
        systemd.mkdir(parents=True)
        (systemd / "khazlai-example.worker.service").write_text("# foreign\n")
        report = self._run(lifecycle.apply_stack, self.setup, self.store)
        self.assertEqual(report["status"], "failed")


class LifecycleRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.fx = fixture(self.tmp.name)
        self.setup, self.store, self.stage, self.runtime = self.fx
        self.manager = FakeManager(self.runtime)

    def _run(self, fn, *args, **kwargs):
        for patcher in patched(self.fx, self.manager):
            patcher.start()
            self.addCleanup(patcher.stop)
        return fn(*args, **kwargs)

    def test_interrupt_retains_pending_and_recovers(self):

        real_manager = self.manager

        def flaky(argv, **kw):
            if argv[:3] == ["systemctl", "--user", "daemon-reload"]:
                raise KeyboardInterrupt
            return real_manager(argv, **kw)

        for patcher in patched(self.fx, self.manager):
            patcher.start()
            self.addCleanup(patcher.stop)
        with mock.patch.object(host, "capture", flaky):
            report = lifecycle.apply_stack(self.setup, self.store, execute=True)
        self.assertEqual(report["status"], "interrupted")
        self.assertTrue(report["recovery_required"])
        root = Path(self.runtime) / "khazlai" / "example"
        self.assertTrue((root / "pending.json").exists())
        report = self._run(lifecycle.recover_stack, "example")
        self.assertEqual(report["status"], "planned")
        report = self._run(lifecycle.recover_stack, "example", execute=True)
        self.assertEqual(report["status"], "recovered")
        self.assertFalse(report["recovery_required"])
        self.assertFalse((root / "pending.json").exists())
        self.assertFalse((root / ".current").exists())
        links = [
            path
            for path in (Path(self.runtime) / "systemd" / "user").iterdir()
            if path.is_symlink() or path.is_file()
        ]
        self.assertEqual(links, [])

    def test_recover_blocked_without_pending(self):
        self._run(lifecycle.apply_stack, self.setup, self.store, execute=True)
        report = self._run(lifecycle.recover_stack, "example", execute=True)
        self.assertEqual(report["status"], "blocked")

    def test_failed_apply_restores(self):
        def flaky(argv, **kw):
            if argv[:3] == ["systemctl", "--user", "start"]:
                raise host.HostError("start failed")
            return self.manager(argv, **kw)

        for patcher in patched(self.fx, self.manager):
            patcher.start()
            self.addCleanup(patcher.stop)
        with mock.patch.object(host, "capture", flaky):
            report = lifecycle.apply_stack(self.setup, self.store, execute=True)
        self.assertEqual(report["status"], "failed")
        self.assertFalse(report["recovery_required"])
        root = Path(self.runtime) / "khazlai" / "example"
        self.assertFalse((root / "pending.json").exists())
        self.assertFalse((root / ".current").exists())

    def test_status_shape(self):
        self._run(lifecycle.apply_stack, self.setup, self.store, execute=True)
        report = self._run(lifecycle.stack_status, "example")
        self.assertEqual(report["status"], "observed")
        for row in report["units"]:
            self.assertEqual(
                set(row),
                {
                    "id",
                    "unit",
                    "load_state",
                    "active_state",
                    "sub_state",
                    "owned",
                },
            )
            self.assertTrue(row["owned"])


class RecoveryContractTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.fx = fixture(self.tmp.name)
        self.setup, self.store, self.stage, self.runtime = self.fx
        self.manager = FakeManager(self.runtime)
        self._baseline = set(os.listdir("/proc/self/fd"))

    def _run(self, fn, *args, **kwargs):
        for patcher in patched(self.fx, self.manager):
            patcher.start()
            self.addCleanup(patcher.stop)
        return fn(*args, **kwargs)

    def _apply(self, setup=None):
        return self._run(
            lifecycle.apply_stack,
            setup or self.setup,
            self.store,
            execute=True,
        )

    def test_stalled_job_cancelled_on_recovery(self):
        self._apply()
        root = Path(self.runtime) / "khazlai" / "example"
        worker = self.manager.units["khazlai-example.worker.service"]
        worker["Job"] = "777"
        pending = {
            "kind": "khazlai_pending",
            "schema_version": 1,
            "old": os.readlink(root / ".current").split("/")[-1],
            "old_previous": None,
            "new": os.readlink(root / ".current").split("/")[-1],
            "touched": ["worker"],
            "prior_active": ["worker"],
            "new_links": [],
        }
        (root / "pending.json").write_text(json.dumps(pending))
        (root / "pending.json").chmod(0o600)
        report = self._run(lifecycle.recover_stack, "example", execute=True)
        self.assertEqual(report["status"], "recovered")
        cancels = [
            c
            for c in self.manager.commands
            if c[:3] == ["systemctl", "--user", "cancel"]
        ]
        self.assertEqual(cancels, [["systemctl", "--user", "cancel", "777"]])
        self.assertFalse((root / "pending.json").exists())

    def test_failed_update_restarts_old_touched(self):
        self._apply()
        tuned = copy.deepcopy(self.setup)
        svc(tuned, "worker")["settings"]["models"]["chat"]["context_size"] = 8192
        stage2 = str(Path(self.tmp.name) / "stage2")
        generation_stage.stage_generation(tuned, self.store, stage2, execute=True)
        generation_store.publish_generation(tuned, self.store, stage2, execute=True)
        import khazlai_ctl.lifecycle as lc

        fired = []

        def flaky(argv, **kw):
            if (
                argv[:3] == ["systemctl", "--user", "start"]
                and argv[3].endswith("worker.service")
                and not fired
            ):
                fired.append(argv)
                raise host.HostError("worker start failed")
            return self.manager(argv, **kw)

        for patcher in patched(self.fx, self.manager):
            patcher.start()
            self.addCleanup(patcher.stop)
        with mock.patch.object(host, "capture", flaky):
            report = lc.apply_stack(tuned, self.store, execute=True)
        self.assertEqual(report["status"], "failed")
        self.assertFalse(report["recovery_required"])
        root = Path(self.runtime) / "khazlai" / "example"
        self.assertFalse((root / "pending.json").exists())
        self.assertEqual(
            self.manager.units["khazlai-example.worker.service"]["ActiveState"],
            "active",
        )
        self.assertEqual(
            self.manager.units["khazlai-example.gateway.service"]["ActiveState"],
            "active",
        )

    def test_env_file_zero_content_reads(self):
        Path(self.setup["services"][2]["environment_files"][0])
        opened = []
        real_open = os.open

        def spy(name, flags, *a, **k):
            if os.path.basename(str(name)) == "gateway.env":
                opened.append(name)
            return real_open(name, flags, *a, **k)

        for patcher in patched(self.fx, self.manager):
            patcher.start()
            self.addCleanup(patcher.stop)
        with mock.patch("os.open", spy):
            report = lifecycle.preflight(self.setup, self.store)
        self.assertEqual(report["status"], "preflight_passed")
        self.assertEqual(opened, [])

    def test_pending_blocks_locked_session(self):
        self._apply()
        root = Path(self.runtime) / "khazlai" / "example"
        pending = {
            "kind": "khazlai_pending",
            "schema_version": 1,
            "old": None,
            "old_previous": None,
            "new": os.readlink(root / ".current").split("/")[-1],
            "touched": ["worker"],
            "prior_active": [],
            "new_links": ["khazlai-example.worker.service"],
        }
        (root / "pending.json").write_text(json.dumps(pending))
        (root / "pending.json").chmod(0o600)
        from khazlai_ctl import generation_archive as archive

        with self.assertRaises(archive.ArchiveError), self._run_ctx():
            pass

    def _run_ctx(self):
        return lifecycle.locked_session("example")

    def test_no_fd_leak_apply_and_failure(self):
        def fds():
            return set(os.listdir("/proc/self/fd"))

        self._run(lifecycle.apply_stack, self.setup, self.store)
        self.assertEqual(fds(), self._baseline)
        self._apply()
        self.assertEqual(fds(), self._baseline)

        def flaky(argv, **kw):
            if argv[:3] == ["systemctl", "--user", "start"]:
                raise host.HostError("boom")
            return self.manager(argv, **kw)

        with mock.patch.object(host, "capture", flaky):
            lifecycle.apply_stack(self.setup, self.store, execute=True)
        self.assertEqual(fds(), self._baseline)


if __name__ == "__main__":
    unittest.main()
