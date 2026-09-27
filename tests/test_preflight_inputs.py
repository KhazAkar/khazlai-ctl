import copy
import hashlib
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from test_generation import setup_profile, svc

from khazlai_ctl import generation
from khazlai_ctl import generation_archive as archive
from khazlai_ctl import preflight as pf


def _sha(data):
    return hashlib.sha256(data).hexdigest()


def _open_spy(recorded):
    real_open = os.open

    def spy(name, flags, *a, **k):
        dir_fd = k.get("dir_fd")
        if dir_fd is not None:
            parent = os.readlink(f"/proc/self/fd/{dir_fd}")
            recorded.append(f"{parent}/{name}")
        else:
            recorded.append(str(name))
        return real_open(name, flags, *a, **k)

    return spy


def fixture(tmp):
    root = Path(tmp)
    setup = setup_profile()
    models_dir = root / "models"
    models_dir.mkdir()
    secrets = root / "secrets"
    secrets.mkdir()
    bins = root / "bin"
    bins.mkdir()
    env_file = secrets / "gateway.env"
    env_file.write_text("TOKEN=x\n")
    env_file.chmod(0o600)
    for model in setup["models"]:
        for entry in model["files"]:
            target = models_dir / Path(entry["path"]).name
            data = f"weights:{entry['path']}".encode()
            target.write_bytes(data)
            entry["path"] = str(target)
            entry["sha256"] = _sha(data)
    svc(setup, "gateway")["environment_files"] = [str(env_file)]
    for service in setup["services"]:
        if service["component"] in ("llama_cpp", "stable_diffusion_cpp"):
            exe = bins / f"{service['id']}.exe"
            exe.write_bytes(b"#!/bin/true\n")
            exe.chmod(0o755)
            manifest = bins / f"{service['id']}.manifest"
            manifest.write_text("{}")
            service["payload"]["executable"] = str(exe)
            service["payload"]["artifact_manifest"] = str(manifest)
            service["payload"]["artifact_manifest_sha256"] = _sha(manifest.read_bytes())
            service["settings"]["library_path"] = [str(bins)]
    store_root = str(root / "store")
    runtime = str(root / "run")
    return setup, store_root, runtime, root


def _bundle(setup, store_root):
    bundle = generation.generate_stack(setup, store_root)
    assert bundle["status"] == "generated_unverified"
    return bundle


def _verify_ok(*a, **k):
    return [
        {"service": sid, "status": "verified"} for sid in ("worker", "image-service")
    ]


class CheckInputsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.setup, self.store, self.runtime, self.root = fixture(self.tmp.name)
        self.bundle = _bundle(self.setup, self.store)
        svc(self.setup, "gateway")["payload"]["image"]
        self.patchers = [
            mock.patch.object(
                pf.generation_native, "verify_native_services", _verify_ok
            ),
            mock.patch.object(pf.host, "image_digests", lambda ref, env: [ref]),
        ]
        for p in self.patchers:
            p.start()
            self.addCleanup(p.stop)

    def _check(self, setup=None):
        return pf.check_inputs(
            setup and _bundle(setup, self.store) or self.bundle,
            self.store,
            self.runtime,
            {},
        )

    def test_happy_path(self):
        self.assertIsNone(self._check())

    def test_model_sha_mismatch(self):
        path = Path(self.setup["models"][0]["files"][0]["path"])
        path.write_bytes(b"tampered")
        with self.assertRaises(archive.ArchiveError):
            self._check()

    def test_model_hardlink_to_env_rejected_before_read(self):
        env_path = self.setup["services"][2]["environment_files"][0]
        env_data = Path(env_path).read_bytes()
        model = self.setup["models"][0]["files"][0]
        Path(model["path"]).unlink()
        os.link(env_path, model["path"])
        model["sha256"] = _sha(env_data)
        bundle = _bundle(self.setup, self.store)
        opened = []
        real_open = os.open

        def spy(name, flags, *a, **k):
            opened.append(str(name))
            return real_open(name, flags, *a, **k)

        with mock.patch("os.open", spy), self.assertRaises(archive.ArchiveError):
            pf.check_inputs(bundle, self.store, self.runtime, {})
        self.assertNotIn(model["path"], opened)

    def test_model_same_path_as_env_rejected(self):
        env_path = self.setup["services"][2]["environment_files"][0]
        env_data = Path(env_path).read_bytes()
        self.setup["models"][0]["files"][0]["path"] = env_path
        self.setup["models"][0]["files"][0]["sha256"] = _sha(env_data)
        with self.assertRaises(archive.ArchiveError):
            pf.check_inputs(
                _bundle(self.setup, self.store),
                self.store,
                self.runtime,
                {},
            )

    def test_conflicting_pins_same_path(self):
        bundle = copy.deepcopy(self.bundle)
        first = bundle["resolved_setup"]["models"][0]["files"][0]
        bundle["resolved_setup"]["models"][1]["files"].append(
            {"name": first["name"], "path": first["path"], "sha256": "0" * 64}
        )
        with self.assertRaises(archive.ArchiveError):
            pf._model_files(bundle)

    def test_env_never_opened_for_content(self):
        opened = []
        env_path = self.setup["services"][2]["environment_files"][0]
        with mock.patch("os.open", _open_spy(opened)):
            self._check()
        self.assertNotIn(env_path, opened)

    def test_env_wrong_mode_or_missing(self):
        env_path = Path(self.setup["services"][2]["environment_files"][0])
        env_path.chmod(0o644)
        with self.assertRaises(archive.ArchiveError):
            self._check()
        env_path.chmod(0o600)
        env_path.unlink()
        with self.assertRaises(archive.ArchiveError):
            self._check()

    def test_native_executable_must_be_executable(self):
        svc = next(s for s in self.setup["services"] if s["id"] == "worker")
        Path(svc["payload"]["executable"]).chmod(0o644)
        with self.assertRaises(archive.ArchiveError):
            self._check()

    def test_native_failure_surfaces(self):
        with (
            mock.patch.object(
                pf.generation_native,
                "verify_native_services",
                lambda *a, **k: [
                    {"service": "worker", "status": "failed", "errors": ["pin"]}
                ],
            ),
            self.assertRaises(archive.ArchiveError),
        ):
            self._check()

    def test_image_not_cached(self):
        with (
            mock.patch.object(
                pf.host, "image_digests", lambda ref, env: ["other@sha256:x"]
            ),
            self.assertRaises(archive.ArchiveError),
        ):
            self._check()

    def test_late_mutation_detected(self):
        real_stream = pf._stream_model

        def mutating(path, sha, proofs):
            result = real_stream(path, sha, proofs)
            with open(path, "ab") as fp:
                fp.write(b"more")
            return result

        with (
            mock.patch.object(pf, "_stream_model", mutating),
            self.assertRaises(archive.ArchiveError),
        ):
            self._check()

    def test_input_overlap_with_runtime(self):
        inside = Path(self.runtime) / "khazlai" / "m.gguf"
        inside.parent.mkdir(parents=True)
        inside.write_bytes(b"x")
        self.setup["models"][0]["files"][0]["path"] = str(inside)
        self.setup["models"][0]["files"][0]["sha256"] = _sha(b"x")
        with self.assertRaises(archive.ArchiveError):
            pf.check_inputs(
                _bundle(self.setup, self.store),
                self.store,
                self.runtime,
                {},
            )

    def test_native_verifier_mutation_detected(self):
        worker = next(s for s in self.setup["services"] if s["id"] == "worker")
        exe = Path(worker["payload"]["executable"])

        def hostile(*a, **k):
            with open(exe, "ab") as fp:
                fp.write(b"extra")
            return _verify_ok(*a, **k)

        with (
            mock.patch.object(pf.generation_native, "verify_native_services", hostile),
            self.assertRaises(archive.ArchiveError),
        ):
            self._check()


class QuadletConflictTests(unittest.TestCase):
    NAME = "khazlai-example.gateway.container"

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.runtime = str(self.root / "run")
        self.home = str(self.root / "home")
        for d in (
            self.root / "run" / "containers" / "systemd",
            self.root / "home" / ".config" / "containers" / "systemd",
        ):
            d.mkdir(parents=True)
        self.etc_user = self.root / "etc" / "containers" / "systemd" / "users"
        self.etc_user.mkdir(parents=True)
        self.roots = [
            f"{self.runtime}/containers/systemd",
            f"{self.home}/.config/containers/systemd",
            str(self.etc_user / str(os.geteuid())),
            str(self.etc_user),
        ]
        self.patch = mock.patch.object(
            pf, "_quadlet_roots", lambda runtime, home: self.roots
        )
        self.patch.start()
        self.addCleanup(self.patch.stop)

    def _check(self):
        return pf.check_quadlet_conflicts(self.runtime, self.home, self.NAME)

    def test_no_material_ok(self):
        self.assertIsNone(self._check())

    def test_foreign_raw_quadlet(self):
        (self.etc_user / self.NAME).write_text("[Container]\n")
        with self.assertRaises(archive.ArchiveError):
            self._check()

    def test_foreign_exact_name_in_home(self):
        (Path(self.home) / ".config" / "containers" / "systemd" / self.NAME).write_text(
            "[Container]\n"
        )
        with self.assertRaises(archive.ArchiveError):
            self._check()

    def test_generic_container_d(self):
        (self.etc_user / "container.d").mkdir()
        with self.assertRaises(archive.ArchiveError):
            self._check()

    def test_exact_container_name_d(self):
        (self.etc_user / f"{self.NAME}.d").mkdir()
        with self.assertRaises(archive.ArchiveError):
            self._check()

    def test_dash_prefix_dir(self):
        (self.etc_user / "khazlai-.container.d").mkdir()
        with self.assertRaises(archive.ArchiveError):
            self._check()
        (self.etc_user / "khazlai-.container.d").rmdir()
        deep = "khazlai-fw16-rehearsal.gateway.container"
        for i, ch in enumerate("khazlai-fw16-rehearsal.gateway"):
            if ch == "-":
                d = self.etc_user / (
                    "khazlai-fw16-rehearsal.gateway"[: i + 1] + ".container.d"
                )
                d.mkdir()
                with self.assertRaises(archive.ArchiveError):
                    pf.check_quadlet_conflicts(self.runtime, self.home, deep)
                d.rmdir()

    def test_unrelated_prefix_ok(self):
        (self.etc_user / "other-.container.d").mkdir()
        (self.etc_user / "other.container").write_text("x")
        self.assertIsNone(self._check())

    def test_own_managed_link_exempt(self):
        managed = Path(self.runtime) / "containers" / "systemd" / self.NAME
        target = self.root / "generations" / self.NAME
        target.parent.mkdir(parents=True)
        target.write_text("[Container]\n")
        managed.symlink_to(target)
        self.assertIsNone(self._check())

    def test_foreign_same_target_symlink_refused(self):
        foreign = self.etc_user / self.NAME
        target = self.root / "generations" / self.NAME
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("[Container]\n")
        foreign.symlink_to(target)
        with self.assertRaises(archive.ArchiveError):
            self._check()

    def test_symlink_dir_cycle_bounded(self):
        cycle = self.etc_user / "deep" / "deeper"
        cycle.mkdir(parents=True)
        (self.etc_user / "deep" / "loop").symlink_to(
            self.etc_user, target_is_directory=True
        )
        self.assertIsNone(self._check())

    def test_symlinked_dir_foreign_material_flagged(self):
        elsewhere = self.root / "elsewhere"
        elsewhere.mkdir()
        (elsewhere / self.NAME).write_text("[Container]\n")
        (self.etc_user / "linked").symlink_to(elsewhere, target_is_directory=True)
        with self.assertRaises(archive.ArchiveError):
            self._check()

    def test_other_uid_dirs_skipped(self):
        other = self.etc_user / "9999"
        other.mkdir()
        (other / self.NAME).write_text("[Container]\n")
        with mock.patch.object(pf, "QUADLET_USERS_ROOT", str(self.etc_user)):
            self.assertIsNone(self._check())
        own = self.etc_user / str(os.geteuid())
        own.mkdir()
        (own / self.NAME).write_text("[Container]\n")
        with (
            mock.patch.object(pf, "QUADLET_USERS_ROOT", str(self.etc_user)),
            self.assertRaises(archive.ArchiveError),
        ):
            self._check()

    def test_budget_exceeded(self):
        d = self.etc_user / "many"
        d.mkdir()
        for i in range(50):
            (d / f"f{i}").write_text("x")
        with (
            mock.patch.object(pf, "MAX_QUADLET_ENTRIES", 10),
            self.assertRaises(archive.ArchiveError),
        ):
            self._check()

    def test_unreadable_root_blocks(self):
        d = self.etc_user / "denied"
        d.mkdir()
        d.chmod(0o000)
        try:
            with self.assertRaises(archive.ArchiveError):
                self._check()
        finally:
            d.chmod(0o700)


if __name__ == "__main__":
    unittest.main()
