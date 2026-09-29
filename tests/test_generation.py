import copy
import hashlib
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from test_stack_changes import mdl, svc
from test_stack_plan import stack_profile

from khazlai_ctl import generation


def setup_profile():
    profile = stack_profile()
    profile["kind"] = "local_ai_setup"
    profile["services"] = [s for s in profile["services"] if s["id"] != "utility"]
    profile["models"] = [m for m in profile["models"] if m["id"] != "speech"]
    profile["routes"] = [r for r in profile["routes"] if r["name"] != "transcribe"]
    svc(profile, "worker")["admission"] = {"required": False}
    mdl(profile, "image")["api_name"] = "sd-cpp-local"
    for service in profile["services"]:
        service.pop("config")
        if "artifact_manifest" in service["payload"]:
            service["payload"]["artifact_manifest_sha256"] = "f" * 64
        if service["id"] == "worker":
            service["settings"] = {
                "models_max": 1,
                "autoload": False,
                "library_path": [],
                "models": {
                    "chat": {
                        "context_size": 4096,
                        "gpu_layers": 0,
                        "parallel": 1,
                        "threads": 2,
                    }
                },
            }
        elif service["id"] == "image-service":
            service["settings"] = {
                "pipeline": "flux2",
                "offload_to_cpu": True,
                "diffusion_flash_attention": True,
                "vae_tiling": True,
                "library_path": [],
            }
        else:
            service["settings"] = {}
    return profile


STORE = "/srv/khazlai-store"


def expect_invalid(setup, store=STORE, renderer_versions=None):
    with unittest.TestCase().assertRaises((ValueError, TypeError)):
        generation.generate_stack(setup, store, renderer_versions=renderer_versions)


def pure_generate(setup, store=STORE, renderer_versions=None):
    with (
        mock.patch("builtins.open") as opened,
        mock.patch.object(Path, "open") as path_open,
        mock.patch.object(Path, "read_text") as read,
        mock.patch.object(Path, "stat") as stat_call,
        mock.patch.object(Path, "resolve") as resolve,
        mock.patch("subprocess.run") as spawned,
        mock.patch("subprocess.Popen") as popen,
        mock.patch("socket.socket") as socket_call,
        mock.patch("os.environ") as environ,
    ):
        report = generation.generate_stack(
            setup, store, renderer_versions=renderer_versions
        )
    for probe in (opened, path_open, read, stat_call, resolve, spawned, popen):
        probe.assert_not_called()
    socket_call.assert_not_called()
    environ.__getitem__.assert_not_called()
    environ.get.assert_not_called()
    return report


def node(report, service_id):
    return next(s for s in report["services"] if s["id"] == service_id)


def file_at(report, path):
    return next(f for f in report["files"] if f["path"] == path)


LEGACY_GATEWAY = {
    "generation_id": "7b04d180850e7ad30f0b65f66a997d7408a676ff0724a82e06f475422d7d9c70",
    "gateway_revision": "0b6e3ad687b6ef0271a36d2f015e3eac24fc05be68d6b12d5eab06d02a253093",
    "unit_sha256": "cc8d443f25a57288218a231b7db385ee9281b1e73fd3ddddab964b199b5662ea",
    "config_sha256": "95bb447a483888480f2175782e2f0826b2734ba2af1b242163392dbecd131d4d",
}


class GeneratedBundleTests(unittest.TestCase):
    def test_full_bundle_structure(self):
        setup = setup_profile()
        report = pure_generate(setup)
        self.assertEqual(report["operation"], "generate_stack")
        self.assertEqual(report["status"], "generated_unverified")
        self.assertFalse(report["executes"])
        self.assertFalse(report["writes_files"])
        self.assertFalse(report["promotes"])
        self.assertFalse(report["runtime_verified"])
        self.assertFalse(report["deployment_ready"])
        for blocker in (
            "session_apply_unqualified_on_live_host",
            "host_and_payload_verification_required",
            "model_gpu_gateway_qualification_not_implemented",
            "persistent_activation_not_implemented",
        ):
            self.assertIn(blocker, report["blockers"])
        self.assertTrue(report["generation_id"])
        self.assertEqual(len(report["files"]), 6)
        self.assertEqual(
            [f["path"] for f in report["files"]],
            sorted(f["path"] for f in report["files"]),
        )
        for entry in report["files"]:
            self.assertEqual(entry["mode"], "0644")
            self.assertEqual(
                entry["sha256"],
                hashlib.sha256(entry["content"].encode("utf-8")).hexdigest(),
            )
        self.assertNotIn("/__khazlai_generated__", str(report))
        for service in report["services"]:
            self.assertEqual(len(service["revision"]), 64)
        target = next(f for f in report["files"] if f["path"].endswith(".target"))
        self.assertIn(
            f"/stacks/example/{report['generation_id']}/",
            target["path"],
        )
        self.assertIn("WantedBy=default.target", target["content"])
        self.assertIn("khazlai-example.worker.service", target["content"])
        self.assertIn("khazlai-example.gateway.service", target["content"])

    def test_llama_unit_and_preset(self):
        report = pure_generate(setup_profile())
        worker = node(report, "worker")
        unit = file_at(report, worker["definition"])["content"]
        self.assertIn("Type=exec", unit)
        self.assertIn("ExecStart=:/usr/bin/env", unit)
        self.assertIn('"-i"', unit)
        self.assertIn("PATH=/usr/bin:/bin", unit)
        self.assertIn("HOME=%t/khazlai-example.worker", unit)
        self.assertIn("LLAMA_CACHE=%t/khazlai-example.worker/cache", unit)
        self.assertIn("LD_LIBRARY_PATH=", unit)
        self.assertIn("ROCR_VISIBLE_DEVICES=0", unit)
        self.assertIn("HIP_VISIBLE_DEVICES=0", unit)
        self.assertIn("InaccessiblePaths=-/etc/llama.cpp", unit)
        self.assertIn("NoNewPrivileges=yes", unit)
        self.assertIn("PrivateUsers=yes", unit)
        self.assertIn("Restart=on-failure", unit)
        self.assertNotIn("PrivateDevices=yes", unit)
        self.assertNotIn("[Install]", unit)
        self.assertNotIn("Wants=", unit)
        ini_path = worker["config"]
        self.assertTrue(ini_path.endswith("/models.ini"))
        ini = file_at(report, ini_path)["content"]
        self.assertEqual(
            ini,
            "[chat-model]\n"
            "model = /srv/example/models/chat.gguf\n"
            "ctx-size = 4096\n"
            "n-gpu-layers = 0\n"
            "parallel = 1\n"
            "threads = 2\n",
        )
        self.assertEqual(
            worker["argv"],
            [
                "/srv/example/bin/llama-server",
                "--host",
                "127.0.0.1",
                "--port",
                "19001",
                "--models-preset",
                ini_path,
                "--models-max",
                "1",
                "--no-models-autoload",
                "--models-dir",
                "",
                "--offline",
            ],
        )

    def test_sd_unit_argv_only(self):
        report = pure_generate(setup_profile())
        image = node(report, "image-service")
        self.assertEqual(image["component"], "stable_diffusion_cpp")
        self.assertEqual(
            image["argv"],
            [
                "/srv/example/bin/sd-server",
                "--listen-ip",
                "127.0.0.1",
                "--listen-port",
                "19004",
                "--diffusion-model",
                "/srv/example/models/diffusion.gguf",
                "--vae",
                "/srv/example/models/vae.safetensors",
                "--llm",
                "/srv/example/models/encoder.gguf",
                "--offload-to-cpu",
                "--diffusion-fa",
                "--vae-tiling",
            ],
        )
        unit = file_at(report, image["definition"])["content"]
        self.assertEqual(image["config"], image["definition"])
        self.assertNotIn("--host", unit)
        self.assertNotIn("--config", unit)
        self.assertNotIn("PrivateDevices", unit)
        self.assertNotIn("LLAMA_CACHE", unit)
        self.assertNotIn("InaccessiblePaths", unit)

    def test_bifrost_container_and_config(self):
        report = pure_generate(setup_profile())
        gateway = node(report, "gateway")
        self.assertEqual(gateway["argv"], [])
        definition = gateway["definition"]
        self.assertTrue(definition.endswith(".container"))
        unit = file_at(report, definition)["content"]
        self.assertIn("[Container]", unit)
        self.assertIn(
            "Image=registry.example.invalid/bifrost@sha256:" + "2" * 64,
            unit,
        )
        self.assertIn("ContainerName=khazlai-example.gateway", unit)
        self.assertIn("Network=host", unit)
        self.assertIn("Pull=never", unit)
        self.assertIn("ReadOnly=true", unit)
        self.assertIn("UserNS=keep-id", unit)
        self.assertIn("PodmanArgs=--image-volume=ignore", unit)
        self.assertIn('Environment="APP_DIR=/app/data"', unit)
        self.assertIn('Environment="APP_HOST=127.0.0.1"', unit)
        self.assertIn('Environment="APP_PORT=19005"', unit)
        self.assertIn('Environment="LOG_LEVEL=warn"', unit)
        self.assertIn('EnvironmentFile="/srv/example/secrets/gateway.env"', unit)
        self.assertIn('Mount="type=bind,source=', unit)
        self.assertIn(
            ',destination=/app/data/config.json,readonly,relabel=shared"', unit
        )
        self.assertIn("Wants=khazlai-example.image-service.service", unit)
        self.assertIn("After=", unit)
        config = json.loads(file_at(report, gateway["config"])["content"])
        self.assertEqual(config["client"], {"enable_logging": False})
        self.assertEqual(config["config_store"], {"enabled": False})
        self.assertEqual(config["logs_store"], {"enabled": False})
        providers = config["providers"]
        self.assertEqual(
            sorted(providers),
            ["khazlai-image-service", "khazlai-worker"],
        )
        worker_provider = providers["khazlai-worker"]
        self.assertEqual(
            worker_provider["keys"],
            [
                {
                    "name": "local",
                    "value": "dummy",
                    "models": ["chat-model"],
                    "weight": 1.0,
                }
            ],
        )
        self.assertEqual(
            worker_provider["network_config"],
            {"base_url": "http://127.0.0.1:19001"},
        )
        self.assertEqual(
            worker_provider["custom_provider_config"],
            {
                "base_provider_type": "openai",
                "is_key_less": True,
                "allowed_requests": {
                    "list_models": True,
                    "chat_completion": True,
                    "chat_completion_stream": True,
                },
            },
        )
        image_provider = providers["khazlai-image-service"]
        self.assertEqual(
            image_provider["custom_provider_config"]["allowed_requests"],
            {"list_models": True, "image_generation": True},
        )
        routes = report["routes"]
        assistant = next(r for r in routes if r["name"] == "assistant")
        self.assertEqual(assistant["provider"], "khazlai-worker")
        self.assertEqual(assistant["request_model"], "khazlai-worker/chat-model")
        self.assertEqual(assistant["endpoint"], "http://127.0.0.1:19005")
        image_route = next(r for r in routes if r["name"] == "generate-image")
        self.assertEqual(
            image_route["request_model"],
            "khazlai-image-service/sd-cpp-local",
        )

    def test_deterministic_ordering_and_immutability(self):
        setup = setup_profile()
        permuted = copy.deepcopy(setup)
        permuted["services"] = list(reversed(permuted["services"]))
        permuted["models"] = list(reversed(permuted["models"]))
        permuted["routes"] = list(reversed(permuted["routes"]))
        for model in permuted["models"]:
            model["files"] = list(reversed(model["files"]))
        first = pure_generate(setup)
        second = pure_generate(permuted)
        self.assertEqual(first, second)
        frozen = copy.deepcopy(setup)
        first["files"][0]["content"] = "mutated"
        first["resolved_setup"]["services"][0]["id"] = "mutated"
        self.assertEqual(setup, frozen)
        report = pure_generate(setup)
        self.assertEqual(report["status"], "generated_unverified")

    def test_bifrost_empty_settings_keeps_legacy_bytes(self):
        legacy = {
            "generation": 1,
            "llama_cpp": 1,
            "stable_diffusion_cpp": 1,
            "bifrost": 2,
        }
        report = pure_generate(setup_profile(), renderer_versions=legacy)
        gateway = node(report, "gateway")

        self.assertEqual(report["generation_id"], LEGACY_GATEWAY["generation_id"])
        self.assertEqual(gateway["revision"], LEGACY_GATEWAY["gateway_revision"])
        self.assertEqual(
            hashlib.sha256(
                file_at(report, gateway["definition"])["content"].encode()
            ).hexdigest(),
            LEGACY_GATEWAY["unit_sha256"],
        )
        self.assertEqual(
            hashlib.sha256(
                file_at(report, gateway["config"])["content"].encode()
            ).hexdigest(),
            LEGACY_GATEWAY["config_sha256"],
        )

    def test_bifrost_file_only_startup(self):
        base = setup_profile()
        svc(base, "gateway")["settings"] = {"file_only_startup": True}
        report = pure_generate(base)
        gateway = node(report, "gateway")
        unit = file_at(report, gateway["definition"])["content"]
        self.assertIn('Environment="BIFROST_SKIP_WRITE_CHECK=1"', unit)
        self.assertIn("StartLimitIntervalSec=60", unit)
        self.assertIn("StartLimitBurst=3", unit)
        self.assertIn("ReadOnly=true", unit)
        self.assertIn(
            ",destination=/app/data/config.json,readonly,relabel=shared",
            unit,
        )
        config = json.loads(file_at(report, gateway["config"])["content"])
        self.assertEqual(config["config_store"], {"enabled": False})
        self.assertEqual(config["logs_store"], {"enabled": False})
        legacy = pure_generate(setup_profile())
        for sid in ("worker", "image-service"):
            self.assertEqual(
                node(legacy, sid)["revision"], node(report, sid)["revision"]
            )
        self.assertNotEqual(node(legacy, "gateway")["revision"], gateway["revision"])

    def test_bifrost_file_only_startup_validation(self):
        for bad in (0, 1, "true"):
            setup = setup_profile()
            svc(setup, "gateway")["settings"] = {"file_only_startup": bad}
            expect_invalid(setup)
        setup = setup_profile()
        svc(setup, "gateway")["settings"] = {"unknown": True}
        expect_invalid(setup)

    def test_stable_revisions(self):
        setup = setup_profile()
        base = pure_generate(setup)
        tuned = copy.deepcopy(setup)
        svc(tuned, "worker")["settings"]["models"]["chat"]["context_size"] = 8192
        changed = pure_generate(tuned)
        self.assertNotEqual(
            node(base, "worker")["revision"],
            node(changed, "worker")["revision"],
        )
        self.assertNotEqual(base["generation_id"], changed["generation_id"])
        for sid in ("image-service", "gateway"):
            self.assertEqual(
                node(base, sid)["revision"],
                node(changed, sid)["revision"],
            )
            self.assertEqual(node(base, sid)["config"], node(changed, sid)["config"])
        pinned = copy.deepcopy(setup)
        mdl(pinned, "chat")["files"][0]["sha256"] = "f" * 64
        repinned = pure_generate(pinned)
        self.assertNotEqual(
            node(base, "worker")["revision"],
            node(repinned, "worker")["revision"],
        )
        self.assertEqual(
            node(base, "gateway")["revision"],
            node(repinned, "gateway")["revision"],
        )
        moved = copy.deepcopy(setup)
        svc(moved, "worker")["listen"]["port"] = 19101
        rehosted = pure_generate(moved)
        self.assertNotEqual(
            node(base, "worker")["revision"],
            node(rehosted, "worker")["revision"],
        )
        self.assertNotEqual(
            node(base, "gateway")["revision"],
            node(rehosted, "gateway")["revision"],
        )
        self.assertEqual(
            node(base, "image-service")["revision"],
            node(rehosted, "image-service")["revision"],
        )
        renamed = copy.deepcopy(setup)
        next(r for r in renamed["routes"] if r["name"] == "assistant")["name"] = (
            "assistant-renamed"
        )
        renamed_report = pure_generate(renamed)
        self.assertNotEqual(base["generation_id"], renamed_report["generation_id"])
        for sid in ("worker", "image-service", "gateway"):
            self.assertEqual(
                node(base, sid)["revision"],
                node(renamed_report, sid)["revision"],
            )
        envshuffled = copy.deepcopy(setup)
        svc(envshuffled, "gateway")["environment_files"] = [
            "/srv/example/secrets/a.env",
            "/srv/example/secrets/b.env",
        ]
        swapped = copy.deepcopy(envshuffled)
        svc(swapped, "gateway")["environment_files"] = [
            "/srv/example/secrets/b.env",
            "/srv/example/secrets/a.env",
        ]
        self.assertNotEqual(
            node(pure_generate(envshuffled), "gateway")["revision"],
            node(pure_generate(swapped), "gateway")["revision"],
        )
        new_root = pure_generate(setup, "/srv/other-store")
        self.assertNotEqual(
            node(base, "worker")["revision"],
            node(new_root, "worker")["revision"],
        )
        self.assertTrue(
            node(new_root, "worker")["config"].startswith("/srv/other-store/")
        )

    def test_added_worker_keeps_existing_revisions(self):
        setup = setup_profile()
        base = pure_generate(setup)
        expanded = copy.deepcopy(setup)
        expanded["services"].append(
            {
                "id": "worker-b",
                "component": "llama_cpp",
                "listen": {"host": "127.0.0.1", "port": 19007},
                "device": "cpu",
                "models": ["chat"],
                "depends_on": [],
                "environment_files": [],
                "payload": {
                    "executable": "/srv/example/bin/worker-b",
                    "artifact_manifest": "/srv/example/pins/worker-b.toml",
                    "artifact_manifest_sha256": "f" * 64,
                },
                "admission": {"required": False},
                "settings": {
                    "models_max": 1,
                    "autoload": False,
                    "library_path": [],
                    "models": {
                        "chat": {
                            "context_size": 4096,
                            "gpu_layers": 0,
                            "parallel": 1,
                            "threads": 2,
                        }
                    },
                },
            }
        )
        expanded["routes"].append(
            {
                "name": "assistant-b",
                "service": "worker-b",
                "model": "chat",
                "via": "gateway",
            }
        )
        grown = pure_generate(expanded)
        worker_b = node(grown, "worker-b")
        self.assertIn('"--device"', json.dumps(worker_b["argv"]))
        self.assertIn("none", worker_b["argv"])
        unit = file_at(grown, worker_b["definition"])["content"]
        self.assertIn("PrivateDevices=yes", unit)
        for sid in ("worker", "image-service"):
            self.assertEqual(
                node(base, sid)["revision"],
                node(grown, sid)["revision"],
            )
            self.assertEqual(
                node(base, sid)["definition"],
                node(grown, sid)["definition"],
            )

    def test_resolved_profile_reports_generated_config(self):
        report = pure_generate(setup_profile())
        profile = report["resolved_profile"]
        self.assertEqual(profile["kind"], "local_ai_stack")
        worker = next(s for s in profile["services"] if s["id"] == "worker")
        self.assertTrue(worker["config"].endswith("/models.ini"))
        gateway = next(s for s in profile["services"] if s["id"] == "gateway")
        self.assertTrue(gateway["config"].endswith("/config.json"))
        image = next(s for s in profile["services"] if s["id"] == "image-service")
        self.assertTrue(image["config"].endswith(".service"))
        for service in profile["services"]:
            self.assertNotIn("settings", service)


class BlockedAndValidationTests(unittest.TestCase):
    def assert_blocked(self, setup, fragment=None):
        report = pure_generate(setup)
        self.assertEqual(report["status"], "blocked")
        self.assertEqual(report["files"], [])
        self.assertEqual(report["services"], [])
        self.assertIsNone(report["generation_id"])
        self.assertIsNone(report["resolved_profile"])
        self.assertEqual(report["routes"], [])
        if fragment:
            self.assertTrue(
                any(fragment in b for b in report["blockers"]),
                report["blockers"],
            )
        return report

    def test_old_profile_kind_rejected(self):
        expect_invalid(stack_profile())

    def test_unsupported_combinations_block_whole_bundle(self):
        cases = []

        guarded = setup_profile()
        svc(guarded, "worker")["admission"] = {
            "required": True,
            "listen": {"host": "127.0.0.1", "port": 19002},
        }
        cases.append((guarded, "worker"))

        localai = setup_profile()
        localai["models"].append(
            {
                "id": "speech",
                "api_name": "speech-model",
                "kind": "stt",
                "files": [
                    {
                        "name": "weights",
                        "path": "/srv/example/models/speech.bin",
                        "sha256": "b" * 64,
                    }
                ],
            }
        )
        localai["services"].append(
            {
                "id": "utility",
                "component": "localai",
                "listen": {"host": "127.0.0.1", "port": 19003},
                "device": "cpu",
                "models": ["speech"],
                "depends_on": [],
                "environment_files": [],
                "payload": {
                    "image": "registry.example.invalid/localai@sha256:" + "1" * 64
                },
                "admission": {"required": False},
                "settings": {},
            }
        )
        localai["routes"].append(
            {
                "name": "transcribe",
                "service": "utility",
                "model": "speech",
                "via": "gateway",
            }
        )
        cases.append((localai, "utility"))

        valkey = setup_profile()
        valkey["services"].append(
            {
                "id": "cache",
                "component": "valkey",
                "listen": {"host": "127.0.0.1", "port": 19006},
                "device": "cpu",
                "models": [],
                "depends_on": [],
                "environment_files": [],
                "payload": {
                    "image": "registry.example.invalid/valkey@sha256:" + "3" * 64
                },
                "admission": {"required": False},
                "settings": {},
            }
        )
        svc(valkey, "gateway")["depends_on"] = ["cache"]
        cases.append((valkey, "cache"))

        envfed = setup_profile()
        svc(envfed, "worker")["environment_files"] = ["/srv/example/secrets/worker.env"]
        cases.append((envfed, "worker"))

        cpu_sd = setup_profile()
        svc(cpu_sd, "image-service")["device"] = "cpu"
        svc(cpu_sd, "image-service")["listen"]["port"] = 19009
        cases.append((cpu_sd, "image-service"))

        bad_selector = setup_profile()
        bad_selector["devices"][0]["backend"] = "vulkan"
        bad_selector["devices"][0]["selector"] = "pci:1"
        cases.append((bad_selector, None))

        default_api = setup_profile()
        mdl(default_api, "chat")["api_name"] = "default"
        cases.append((default_api, None))

        extra_asset = setup_profile()
        mdl(extra_asset, "chat")["files"].append(
            {
                "name": "draft",
                "path": "/srv/example/models/draft.gguf",
                "sha256": "9" * 64,
            }
        )
        cases.append((extra_asset, None))

        exposed = setup_profile()
        svc(exposed, "worker")["listen"]["host"] = "192.168.1.5"
        cases.append((exposed, "worker"))

        wrong_api = setup_profile()
        mdl(wrong_api, "image")["api_name"] = "image-model"
        cases.append((wrong_api, "image-service"))

        for setup, fragment in cases:
            with self.subTest(fragment=fragment):
                self.assert_blocked(setup, fragment)

    def test_reserved_store_paths_block(self):
        setup = setup_profile()
        mdl(setup, "chat")["files"][0]["path"] = (
            "/srv/khazlai-store/services/old/chat.gguf"
        )
        self.assert_blocked(setup)
        setup = setup_profile()
        svc(setup, "worker")["payload"]["executable"] = (
            "/srv/khazlai-store/stacks/x/bin"
        )
        self.assert_blocked(setup)

    def test_settings_shape_rejections(self):
        for mutate in (
            lambda s: svc(s, "worker")["settings"].update(extra=1),
            lambda s: svc(s, "worker")["settings"].pop("models_max"),
            lambda s: svc(s, "worker")["settings"].update(models_max=True),
            lambda s: svc(s, "worker")["settings"].update(models_max=0),
            lambda s: svc(s, "worker")["settings"].update(models_max=2),
            lambda s: svc(s, "worker")["settings"].update(autoload="yes"),
            lambda s: svc(s, "worker")["settings"]["models"].pop("chat"),
            lambda s: svc(s, "worker")["settings"]["models"].update(unknown={}),
            lambda s: svc(s, "worker")["settings"]["models"]["chat"].update(
                context_size=True
            ),
            lambda s: svc(s, "worker")["settings"]["models"]["chat"].update(
                gpu_layers=-1
            ),
            lambda s: svc(s, "worker")["settings"]["models"]["chat"].pop("threads"),
            lambda s: svc(s, "worker")["settings"]["models"]["chat"].update(
                sampler="x"
            ),
            lambda s: svc(s, "image-service")["settings"].update(pipeline="sdxl"),
            lambda s: svc(s, "image-service")["settings"].update(vae_tiling="yes"),
            lambda s: svc(s, "gateway")["settings"].update(key="v"),
        ):
            with self.subTest(mutate=mutate):
                setup = setup_profile()
                mutate(setup)
                expect_invalid(setup)

    def test_cpu_worker_requires_zero_gpu_layers(self):
        setup = setup_profile()
        svc(setup, "worker")["device"] = "cpu"
        svc(setup, "worker")["settings"]["models"]["chat"]["gpu_layers"] = 5
        expect_invalid(setup)
        setup = setup_profile()
        svc(setup, "worker")["device"] = "cpu"
        svc(setup, "worker")["settings"]["models"]["chat"]["gpu_layers"] = 0
        report = pure_generate(setup)
        self.assertEqual(report["status"], "generated_unverified")
        worker = node(report, "worker")
        self.assertIn("--device", worker["argv"])
        unit = file_at(report, worker["definition"])["content"]
        self.assertIn("PrivateDevices=yes", unit)
        self.assertNotIn("ROCR_VISIBLE_DEVICES", unit)

    def test_ini_and_path_safety(self):
        for bad in (
            "/srv/x\\y.gguf",
            '/srv/x"y.gguf',
            "/srv/x;y.gguf",
            "/srv/x#y.gguf",
            "/srv/x=y.gguf",
        ):
            setup = setup_profile()
            mdl(setup, "chat")["files"][0]["path"] = bad
            with self.subTest(path=bad):
                expect_invalid(setup)
        setup = setup_profile()
        mdl(setup, "chat")["files"][0]["path"] = "/srv/x dir/model file.gguf"
        self.assertEqual(pure_generate(setup)["status"], "generated_unverified")
        setup = setup_profile()
        svc(setup, "worker")["settings"]["library_path"] = [
            "/srv/libs:a",
        ]
        expect_invalid(setup)
        setup = setup_profile()
        svc(setup, "worker")["settings"]["library_path"] = [
            "/srv/libs",
            "/srv/libs",
        ]
        expect_invalid(setup)
        expect_invalid(setup_profile(), "/srv/bad,root")
        expect_invalid(setup_profile(), "/srv/bad'root")
        expect_invalid(setup_profile(), "relative")
        spaced = pure_generate(setup_profile(), "/srv/my store")
        self.assertEqual(spaced["status"], "generated_unverified")

    def test_bifrost_envfile_encoding_rejected(self):
        setup = setup_profile()
        svc(setup, "gateway")["environment_files"] = ["/srv/example/secrets/ba'd.env"]
        self.assert_blocked(setup, "gateway")
        setup = setup_profile()
        svc(setup, "gateway")["environment_files"] = [
            "/srv/example/secrets/with space.env"
        ]
        report = pure_generate(setup)
        self.assertEqual(report["status"], "generated_unverified")

    def test_cross_reference_validation_still_applies(self):
        setup = setup_profile()
        setup["routes"].append(
            {
                "name": "ghost",
                "service": "ghost",
                "model": "chat",
                "via": "gateway",
            }
        )
        expect_invalid(setup)
        setup = setup_profile()
        svc(setup, "worker")["depends_on"] = ["gateway"]
        svc(setup, "gateway")["depends_on"] = ["worker"]
        expect_invalid(setup)
        setup = setup_profile()
        svc(setup, "image-service")["listen"]["port"] = 19001
        expect_invalid(setup)


class OfflineToolValidationTests(unittest.TestCase):
    def _materialize(self, report, root):
        for entry in report["files"]:
            target = root / Path(entry["path"]).name
            target.write_text(entry["content"])

    def test_native_units_pass_systemd_verify(self):
        tool = shutil.which("systemd-analyze")
        if tool is None:
            self.skipTest("systemd-analyze not available")
        report = pure_generate(setup_profile())
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._materialize(report, root)
            for target in sorted(root.iterdir()):
                if not target.name.endswith((".service", ".target")):
                    continue
                result = subprocess.run(
                    [tool, "verify", str(target)],
                    capture_output=True,
                    timeout=30,
                    check=False,
                    env={"PATH": "/usr/bin:/bin", "HOME": str(root)},
                )
                stderr = result.stderr.decode(errors="replace")
                self.assertEqual(result.returncode, 0, stderr)
                self.assertNotIn("Unknown key", stderr)
                self.assertNotIn("Failed to parse", stderr)

    def test_quadlet_quoting_preserves_spaced_values(self):
        quadlet = Path("/usr/libexec/podman/quadlet")
        if not quadlet.exists():
            self.skipTest("quadlet generator not installed")
        setup = setup_profile()
        svc(setup, "gateway")["environment_files"] = [
            "/srv/secret dir/a.env",
            "/srv/secret dir/b.env",
        ]
        mdl(setup, "chat")["files"][0]["path"] = "/srv/model dir/chat.gguf"
        report = pure_generate(setup, "/srv/my store")
        self.assertEqual(report["status"], "generated_unverified")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._materialize(report, root)
            result = subprocess.run(
                [str(quadlet), "-dryrun", "-user"],
                capture_output=True,
                timeout=30,
                check=False,
                env={
                    "PATH": "/usr/bin:/bin",
                    "HOME": str(root),
                    "QUADLET_UNIT_DIRS": str(root),
                },
            )
            output = result.stdout.decode(errors="replace")
            self.assertEqual(result.returncode, 0, output)
            self.assertIn("khazlai-example.gateway.service", output)
            exec_lines = [
                line
                for line in output.splitlines()
                if line.startswith("ExecStart=") and "podman" in line
            ]
            self.assertEqual(len(exec_lines), 1)
            for env_file in (
                "/srv/secret dir/a.env",
                "/srv/secret dir/b.env",
            ):
                escaped = env_file.replace(" ", "\\x20")
                self.assertIn(
                    '--env-file "' + escaped + '"',
                    exec_lines[0],
                    exec_lines[0],
                )
                self.assertNotIn(
                    "--env-file " + env_file.split(" ")[0] + " --env-file",
                    exec_lines[0],
                )
            self.assertIn(
                "type=bind,source=/srv/my\\x20store/services",
                exec_lines[0],
            )
            self.assertIn(
                'destination=/app/data/config.json,readonly,relabel=shared"',
                exec_lines[0],
            )
            self.assertIn("--replace ", exec_lines[0])
            self.assertIn(
                "--replace=false registry.example.invalid/",
                exec_lines[0],
            )
            self.assertIn(" --remote=false ", " " + exec_lines[0] + " ")
            for line in output.splitlines():
                if line.startswith("Exec") and "podman " in line:
                    self.assertIn("--remote=false", line, line)
            self.assertIn(
                "UnsetEnvironment=CONTAINER_HOST CONTAINER_CONNECTION",
                output,
            )
            self.assertNotIn("--cidfile", output)


class AdrExampleTests(unittest.TestCase):
    def test_adr011_toml_example_generates(self):
        import tomllib

        doc = (
            Path(__file__).resolve().parents[1]
            / "lode/decisions/011-generated-configuration-contract.md"
        ).read_text()
        fence = doc.index("```toml") + 7
        setup = tomllib.loads(doc[fence : doc.index("```", fence)])
        report = pure_generate(setup)
        self.assertEqual(report["status"], "generated_unverified")
        self.assertEqual(len(report["services"]), 3)


class ManifestPinTests(unittest.TestCase):
    def test_invalid_manifest_pins_rejected(self):
        for bad in ("F" * 64, "g" * 64, "f" * 63, True, 123):
            setup = setup_profile()
            svc(setup, "worker")["payload"]["artifact_manifest_sha256"] = bad
            with self.subTest(pin=bad):
                expect_invalid(setup)
        setup = setup_profile()
        del svc(setup, "worker")["payload"]["artifact_manifest_sha256"]
        expect_invalid(setup)

    def test_pin_change_changes_own_revision_only(self):
        setup = setup_profile()
        base = pure_generate(setup)
        pinned = copy.deepcopy(setup)
        svc(pinned, "worker")["payload"]["artifact_manifest_sha256"] = "e" * 64
        other = pure_generate(pinned)
        self.assertNotEqual(
            node(base, "worker")["revision"],
            node(other, "worker")["revision"],
        )
        self.assertNotEqual(base["generation_id"], other["generation_id"])
        for sid in ("gateway", "image-service"):
            self.assertEqual(
                node(base, sid)["revision"],
                node(other, sid)["revision"],
            )

    def test_exported_profile_matches_v1_contract(self):
        from khazlai_ctl.stack_schema import validate_stack_profile

        report = pure_generate(setup_profile())
        validate_stack_profile(report["resolved_profile"])
        for service in report["resolved_profile"]["services"]:
            self.assertNotIn("artifact_manifest_sha256", service["payload"])
        for service in report["resolved_setup"]["services"]:
            if service["component"] in ("llama_cpp", "stable_diffusion_cpp"):
                self.assertEqual(
                    service["payload"]["artifact_manifest_sha256"],
                    "f" * 64,
                )


class StabilityAndCheckTests(unittest.TestCase):
    def test_report_constants_not_shared(self):
        with (
            mock.patch.object(
                generation, "_BASE_KEYS", copy.deepcopy(generation._BASE_KEYS)
            ),
            mock.patch.object(
                generation,
                "ONGOING_BLOCKERS",
                list(generation.ONGOING_BLOCKERS),
            ),
        ):
            blocked_setup = setup_profile()
            svc(blocked_setup, "worker")["admission"] = {
                "required": True,
                "listen": {"host": "127.0.0.1", "port": 19002},
            }
            expected = copy.deepcopy(pure_generate(setup_profile()))
            expected_blocked = copy.deepcopy(pure_generate(blocked_setup))
            for setup in (setup_profile(), blocked_setup):
                report = pure_generate(setup)
                report["limitations"].clear()
                report["blockers"].clear()
            self.assertEqual(pure_generate(setup_profile()), expected)
            self.assertEqual(pure_generate(blocked_setup), expected_blocked)

    def test_redundant_explicit_dependency_stable(self):
        base = pure_generate(setup_profile())
        setup = setup_profile()
        svc(setup, "gateway")["depends_on"] = ["worker"]
        report = pure_generate(setup)
        self.assertEqual(
            node(base, "gateway")["revision"],
            node(report, "gateway")["revision"],
        )
        self.assertEqual(
            file_at(base, node(base, "gateway")["definition"]),
            file_at(report, node(report, "gateway")["definition"]),
        )
        self.assertEqual(base["generation_id"], report["generation_id"])

    def test_ipv6_normalization(self):
        setup = setup_profile()
        for service in setup["services"]:
            service["listen"]["host"] = "::1"
        expanded = copy.deepcopy(setup)
        for service in expanded["services"]:
            service["listen"]["host"] = "0:0:0:0:0:0:0:1"
        self.assertEqual(pure_generate(setup), pure_generate(expanded))

    def test_multi_model_multi_dependency_permutation(self):
        setup = setup_profile()
        setup["models"].append(
            {
                "id": "emb",
                "api_name": "emb-model",
                "kind": "embedding",
                "files": [
                    {
                        "name": "weights",
                        "path": "/srv/example/models/emb.gguf",
                        "sha256": "d" * 64,
                    }
                ],
            }
        )
        svc(setup, "worker")["models"].append("emb")
        svc(setup, "worker")["settings"]["models_max"] = 2
        svc(setup, "worker")["settings"]["models"]["emb"] = {
            "context_size": 2048,
            "gpu_layers": 0,
            "parallel": 1,
            "threads": 2,
        }
        setup["routes"].append(
            {
                "name": "embed",
                "service": "worker",
                "model": "emb",
                "via": "gateway",
            }
        )
        svc(setup, "worker")["depends_on"] = ["image-service"]
        svc(setup, "gateway")["depends_on"] = [
            "worker",
            "image-service",
        ]
        permuted = copy.deepcopy(setup)
        permuted["services"] = list(reversed(permuted["services"]))
        permuted["models"] = list(reversed(permuted["models"]))
        permuted["routes"] = list(reversed(permuted["routes"]))
        svc(permuted, "worker")["models"] = list(
            reversed(svc(permuted, "worker")["models"])
        )
        svc(permuted, "worker")["depends_on"] = list(
            reversed(svc(permuted, "worker")["depends_on"])
        )
        svc(permuted, "gateway")["depends_on"] = list(
            reversed(svc(permuted, "gateway")["depends_on"])
        )
        for model in permuted["models"]:
            model["files"] = list(reversed(model["files"]))
        self.assertEqual(pure_generate(setup), pure_generate(permuted))
        report = pure_generate(setup)
        ini = file_at(report, node(report, "worker")["config"])["content"]
        self.assertIn("[emb-model]", ini)
        self.assertIn("embeddings = true", ini)
        self.assertLess(ini.index("[chat-model]"), ini.index("[emb-model]"))
        unit = file_at(report, node(report, "worker")["definition"])["content"]
        self.assertIn("Wants=khazlai-example.image-service.service", unit)
        providers = json.loads(
            file_at(report, node(report, "gateway")["config"])["content"]
        )["providers"]
        self.assertEqual(
            providers["khazlai-worker"]["keys"][0]["models"],
            ["chat-model", "emb-model"],
        )
        self.assertEqual(
            providers["khazlai-worker"]["custom_provider_config"]["allowed_requests"],
            {
                "list_models": True,
                "chat_completion": True,
                "chat_completion_stream": True,
                "embedding": True,
            },
        )

    def test_vulkan_and_device_selectors(self):
        setup = setup_profile()
        setup["devices"].append(
            {
                "id": "gpu-v",
                "backend": "vulkan",
                "selector": "GPU-abc",
            }
        )
        svc(setup, "worker")["device"] = "gpu-v"
        report = pure_generate(setup)
        self.assertEqual(report["status"], "blocked")
        self.assertIn(
            "vulkan selector must be a decimal index: worker", report["blockers"]
        )
        setup["devices"][-1]["selector"] = "1"
        report = pure_generate(setup)
        self.assertEqual(report["status"], "generated_unverified")
        unit = file_at(report, node(report, "worker")["definition"])["content"]
        self.assertIn("GGML_VK_VISIBLE_DEVICES=1", unit)
        self.assertNotIn("HIP_VISIBLE_DEVICES", unit)
        self.assertNotIn("ROCR_VISIBLE_DEVICES", unit)
        image_unit = file_at(report, node(report, "image-service")["definition"])[
            "content"
        ]
        self.assertIn("ROCR_VISIBLE_DEVICES=0", image_unit)

    def test_library_path_and_payload_namespace(self):
        setup = setup_profile()
        svc(setup, "worker")["settings"]["library_path"] = [
            "/srv/khazlai-store/services/lib"
        ]
        report = pure_generate(setup)
        self.assertEqual(report["status"], "blocked")
        setup = setup_profile()
        svc(setup, "worker")["payload"]["executable"] = (
            "/srv/khazlai-store/payloads/llama-server"
        )
        report = pure_generate(setup)
        self.assertEqual(report["status"], "generated_unverified")

    def test_llama_asset_whitespace_and_store_boundary(self):
        setup = setup_profile()
        mdl(setup, "chat")["files"][0]["path"] = "/srv/example/models/chat.gguf "
        expect_invalid(setup)
        setup = setup_profile()
        mdl(setup, "chat")["files"][0]["path"] = "/srv/example/models/chat model.gguf"
        self.assertEqual(pure_generate(setup)["status"], "generated_unverified")
        expect_invalid(setup_profile(), "/srv/khazlai-store/")
        expect_invalid(setup_profile(), "/")

    def test_non_utf8_paths_fail_controlled(self):
        setup = setup_profile()
        mdl(setup, "chat")["files"][0]["path"] = "/srv/\udcff.gguf"
        with self.assertRaises((ValueError, UnicodeError)):
            generation.generate_stack(setup, STORE)

    def test_autoload_and_sd_flag_variants(self):
        setup = setup_profile()
        svc(setup, "worker")["settings"]["autoload"] = True
        svc(setup, "image-service")["settings"] = {
            "pipeline": "flux2",
            "offload_to_cpu": False,
            "diffusion_flash_attention": False,
            "vae_tiling": False,
            "library_path": [],
        }
        report = pure_generate(setup)
        worker = node(report, "worker")
        self.assertIn("--models-autoload", worker["argv"])
        self.assertNotIn("--no-models-autoload", worker["argv"])
        sd = node(report, "image-service")
        for flag in (
            "--offload-to-cpu",
            "--diffusion-fa",
            "--vae-tiling",
        ):
            self.assertNotIn(flag, sd["argv"])


class KindCoverageTests(unittest.TestCase):
    def test_vision_projector(self):
        setup = setup_profile()
        mdl(setup, "chat")["kind"] = "vision"
        mdl(setup, "chat")["files"].append(
            {
                "name": "projector",
                "path": "/srv/example/models/projector.gguf",
                "sha256": "9" * 64,
            }
        )
        report = pure_generate(setup)
        self.assertEqual(report["status"], "generated_unverified")
        ini = file_at(report, node(report, "worker")["config"])["content"]
        self.assertIn("mmproj = /srv/example/models/projector.gguf", ini)
        providers = json.loads(
            file_at(report, node(report, "gateway")["config"])["content"]
        )["providers"]
        allowed = providers["khazlai-worker"]["custom_provider_config"][
            "allowed_requests"
        ]
        self.assertTrue(allowed["chat_completion"])

    def test_embedding_branch(self):
        setup = setup_profile()
        mdl(setup, "chat")["kind"] = "embedding"
        report = pure_generate(setup)
        ini = file_at(report, node(report, "worker")["config"])["content"]
        self.assertIn("embeddings = true", ini)
        providers = json.loads(
            file_at(report, node(report, "gateway")["config"])["content"]
        )["providers"]
        allowed = providers["khazlai-worker"]["custom_provider_config"][
            "allowed_requests"
        ]
        self.assertEqual(allowed, {"list_models": True, "embedding": True})

    def test_direct_rerank(self):
        setup = setup_profile()
        mdl(setup, "chat")["kind"] = "rerank"
        for route in setup["routes"]:
            if route["name"] == "assistant":
                route["via"] = "direct"
        report = pure_generate(setup)
        self.assertEqual(report["status"], "generated_unverified")
        ini = file_at(report, node(report, "worker")["config"])["content"]
        self.assertIn("reranking = true", ini)
        self.assertIn("pooling = rank", ini)
        providers = json.loads(
            file_at(report, node(report, "gateway")["config"])["content"]
        )["providers"]
        self.assertNotIn("khazlai-worker", providers)
        self.assertIn("khazlai-image-service", providers)
        route = next(r for r in report["routes"] if r["name"] == "assistant")
        self.assertIsNone(route["provider"])
        self.assertEqual(route["request_model"], "chat-model")
        self.assertEqual(route["endpoint"], "http://127.0.0.1:19001")

    def test_mixed_worker_capabilities(self):
        setup = setup_profile()
        setup["models"].append(
            {
                "id": "rank",
                "api_name": "rank-model",
                "kind": "rerank",
                "files": [
                    {
                        "name": "weights",
                        "path": "/srv/example/models/rank.gguf",
                        "sha256": "c" * 64,
                    }
                ],
            }
        )
        svc(setup, "worker")["models"] = ["chat", "rank"]
        svc(setup, "worker")["settings"]["models_max"] = 2
        svc(setup, "worker")["settings"]["models"]["rank"] = {
            "context_size": 1024,
            "gpu_layers": 0,
            "parallel": 1,
            "threads": 1,
        }
        setup["routes"].append(
            {
                "name": "rerank",
                "service": "worker",
                "model": "rank",
                "via": "direct",
            }
        )
        report = pure_generate(setup)
        providers = json.loads(
            file_at(report, node(report, "gateway")["config"])["content"]
        )["providers"]
        self.assertEqual(
            providers["khazlai-worker"]["keys"][0]["models"],
            ["chat-model"],
        )
        ini = file_at(report, node(report, "worker")["config"])["content"]
        self.assertIn("reranking = true", ini)
        self.assertIn("[rank-model]", ini)

    def test_direct_only_worker_keeps_revisions(self):
        base = pure_generate(setup_profile())
        setup = setup_profile()
        setup["models"].append(
            {
                "id": "rank",
                "api_name": "rank-model",
                "kind": "rerank",
                "files": [
                    {
                        "name": "weights",
                        "path": "/srv/example/models/rank.gguf",
                        "sha256": "c" * 64,
                    }
                ],
            }
        )
        setup["services"].append(
            {
                "id": "ranker",
                "component": "llama_cpp",
                "listen": {"host": "127.0.0.1", "port": 19008},
                "device": "cpu",
                "models": ["rank"],
                "depends_on": [],
                "environment_files": [],
                "payload": {
                    "executable": "/srv/example/bin/ranker",
                    "artifact_manifest": "/srv/example/pins/ranker.toml",
                    "artifact_manifest_sha256": "f" * 64,
                },
                "admission": {"required": False},
                "settings": {
                    "models_max": 1,
                    "autoload": False,
                    "library_path": [],
                    "models": {
                        "rank": {
                            "context_size": 1024,
                            "gpu_layers": 0,
                            "parallel": 1,
                            "threads": 1,
                        }
                    },
                },
            }
        )
        setup["routes"].append(
            {
                "name": "rerank",
                "service": "ranker",
                "model": "rank",
                "via": "direct",
            }
        )
        report = pure_generate(setup)
        self.assertEqual(report["status"], "generated_unverified")
        for sid in ("worker", "image-service", "gateway"):
            self.assertEqual(
                node(base, sid)["revision"],
                node(report, sid)["revision"],
            )


class RendererVersionTests(unittest.TestCase):
    def _versions(self, bifrost=3, generation=1):
        return {
            "generation": generation,
            "llama_cpp": 1,
            "stable_diffusion_cpp": 1,
            "bifrost": bifrost,
        }

    def test_default_selects_latest_supported(self):
        report = pure_generate(setup_profile())
        self.assertEqual(
            report["renderer_versions"],
            self._versions(bifrost=5),
        )
        unit = file_at(report, node(report, "gateway")["definition"])["content"]
        self.assertIn('Environment="BIFROST_SKIP_WRITE_CHECK=1"', unit)
        self.assertIn("StartLimitIntervalSec=60", unit)

    def test_renderer_v2_keeps_legacy_gateway_flags_absent(self):
        legacy = {
            "generation": 1,
            "llama_cpp": 1,
            "stable_diffusion_cpp": 1,
            "bifrost": 2,
        }
        report = pure_generate(setup_profile(), renderer_versions=legacy)
        unit = file_at(report, node(report, "gateway")["definition"])["content"]
        self.assertNotIn("BIFROST_SKIP_WRITE_CHECK", unit)
        self.assertNotIn("StartLimitIntervalSec", unit)

    def test_only_gateway_revision_changes_between_v2_and_v3(self):
        v2 = pure_generate(setup_profile(), renderer_versions=self._versions(2))
        v3 = pure_generate(setup_profile(), renderer_versions=self._versions(3))
        for sid in ("worker", "image-service"):
            self.assertEqual(node(v2, sid)["revision"], node(v3, sid)["revision"])
        self.assertNotEqual(
            node(v2, "gateway")["revision"], node(v3, "gateway")["revision"]
        )
        self.assertNotEqual(v2["generation_id"], v3["generation_id"])

    def test_explicit_setting_overrides_version_default(self):
        for flag in (True, False):
            for ver in (2, 3):
                setup = setup_profile()
                svc(setup, "gateway")["settings"] = {"file_only_startup": flag}
                report = pure_generate(setup, renderer_versions=self._versions(ver))
                unit = file_at(report, node(report, "gateway")["definition"])["content"]
                self.assertEqual(
                    'Environment="BIFROST_SKIP_WRITE_CHECK=1"' in unit,
                    flag,
                    f"v{ver} flag={flag}",
                )

    def test_unsupported_or_malformed_versions_rejected(self):
        setup = setup_profile()
        cases = [
            {"generation": 1, "llama_cpp": 1, "stable_diffusion_cpp": 1, "bifrost": 1},
            {
                "generation": 1,
                "llama_cpp": 1,
                "stable_diffusion_cpp": 1,
                "bifrost": 999,
            },
            {"generation": 2, "llama_cpp": 1, "stable_diffusion_cpp": 1, "bifrost": 3},
            {"llama_cpp": 1, "stable_diffusion_cpp": 1, "bifrost": 3},
            {**self._versions(), "unused_extra": 1},
            {**self._versions(), "bifrost": "3"},
            {**self._versions(), "bifrost": True},
        ]
        for versions in cases:
            with self.subTest(versions=versions):
                expect_invalid(setup, renderer_versions=versions)
        # Non-dict explicit requests fail; None selects defaults.
        for bad in ("latest", 3, ["a"]):
            with (
                self.subTest(bad=bad),
                self.assertRaises((ValueError, TypeError)),
            ):
                pure_generate(setup, renderer_versions=bad)

    def test_returned_map_is_independent_copy(self):
        requested = self._versions(2)
        selected = generation.select_renderer_versions(
            {"llama_cpp", "stable_diffusion_cpp", "bifrost"}, requested
        )
        self.assertEqual(
            selected,
            {"generation": 1, "llama_cpp": 1, "stable_diffusion_cpp": 1, "bifrost": 2},
        )
        selected["bifrost"] = 99
        self.assertEqual(generation.RENDERER_VERSIONS["bifrost"], 5)
        self.assertEqual(requested["bifrost"], 2)


if __name__ == "__main__":
    unittest.main()
