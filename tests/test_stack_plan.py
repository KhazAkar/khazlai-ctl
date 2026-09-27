import copy
import json
import re
import sys
import tempfile
import tomllib
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from khazlai_ctl import stack_plan


def stack_profile():
    return {
        "schema_version": 1,
        "kind": "local_ai_stack",
        "name": "example",
        "mode": "standalone",
        "target": {
            "os": "fedora",
            "container_runtime": "podman",
            "service_scope": "user",
            "rocm_version": "7.1.1",
        },
        "devices": [{"id": "gpu-a", "backend": "hip", "selector": "0"}],
        "models": [
            {
                "id": "chat",
                "api_name": "chat-model",
                "kind": "chat",
                "files": [
                    {
                        "name": "weights",
                        "path": "/srv/example/models/chat.gguf",
                        "sha256": "a" * 64,
                    }
                ],
            },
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
            },
            {
                "id": "image",
                "api_name": "image-model",
                "kind": "image",
                "files": [
                    {
                        "name": "diffusion",
                        "path": "/srv/example/models/diffusion.gguf",
                        "sha256": "c" * 64,
                    },
                    {
                        "name": "vae",
                        "path": "/srv/example/models/vae.safetensors",
                        "sha256": "d" * 64,
                    },
                    {
                        "name": "text_encoder",
                        "path": "/srv/example/models/encoder.gguf",
                        "sha256": "e" * 64,
                    },
                ],
            },
        ],
        "services": [
            {
                "id": "worker",
                "component": "llama_cpp",
                "listen": {"host": "127.0.0.1", "port": 19001},
                "device": "gpu-a",
                "models": ["chat"],
                "depends_on": [],
                "environment_files": [],
                "config": "/srv/example/config/worker.ini",
                "payload": {
                    "executable": "/srv/example/bin/llama-server",
                    "artifact_manifest": "/srv/example/pins/worker.toml",
                },
                "admission": {
                    "required": True,
                    "listen": {"host": "127.0.0.1", "port": 19002},
                },
            },
            {
                "id": "utility",
                "component": "localai",
                "listen": {"host": "127.0.0.1", "port": 19003},
                "device": "cpu",
                "models": ["speech"],
                "depends_on": [],
                "environment_files": [],
                "config": "/srv/example/config/utility",
                "payload": {
                    "image": "registry.example.invalid/localai@sha256:" + "1" * 64
                },
                "admission": {"required": False},
            },
            {
                "id": "image-service",
                "component": "stable_diffusion_cpp",
                "listen": {"host": "127.0.0.1", "port": 19004},
                "device": "gpu-a",
                "models": ["image"],
                "depends_on": [],
                "environment_files": [],
                "config": "/srv/example/config/image.json",
                "payload": {
                    "executable": "/srv/example/bin/sd-server",
                    "artifact_manifest": "/srv/example/pins/image.toml",
                },
                "admission": {"required": False},
            },
            {
                "id": "gateway",
                "component": "bifrost",
                "listen": {"host": "127.0.0.1", "port": 19005},
                "device": "cpu",
                "models": [],
                "depends_on": [],
                "environment_files": ["/srv/example/secrets/gateway.env"],
                "config": "/srv/example/config/bifrost.json",
                "payload": {
                    "image": "registry.example.invalid/bifrost@sha256:" + "2" * 64
                },
                "admission": {"required": False},
            },
        ],
        "routes": [
            {
                "name": "assistant",
                "service": "worker",
                "model": "chat",
                "via": "gateway",
            },
            {
                "name": "transcribe",
                "service": "utility",
                "model": "speech",
                "via": "gateway",
            },
            {
                "name": "generate-image",
                "service": "image-service",
                "model": "image",
                "via": "gateway",
            },
        ],
    }


def build(profile):
    return stack_plan.build_stack_plan(profile)


def expect_invalid(profile):
    with tempfile.TemporaryDirectory() as tmp:
        sentinel = Path(tmp) / "profile.json"
        sentinel.write_text(json.dumps(profile))
        with (
            mock.patch.object(Path, "open") as opened,
            mock.patch.object(Path, "read_text") as read,
            mock.patch.object(Path, "stat") as stat_call,
            mock.patch.object(Path, "resolve") as resolve,
            mock.patch("subprocess.run") as spawned,
            mock.patch("subprocess.Popen") as popen,
            mock.patch("socket.socket") as socket_call,
            mock.patch("os.environ") as environ,
            unittest.TestCase().assertRaises((ValueError, TypeError)),
        ):
            stack_plan.build_stack_plan(profile)
        for probe in (opened, read, stat_call, resolve, spawned, popen):
            probe.assert_not_called()
        socket_call.assert_not_called()
        environ.__getitem__.assert_not_called()
        environ.get.assert_not_called()


def pure_plan(profile):
    with tempfile.TemporaryDirectory() as tmp:
        (Path(tmp) / "profile.json").write_text(json.dumps(profile))
        with (
            mock.patch.object(Path, "open") as opened,
            mock.patch.object(Path, "read_text") as read,
            mock.patch.object(Path, "stat") as stat_call,
            mock.patch.object(Path, "resolve") as resolve,
            mock.patch("subprocess.run") as spawned,
            mock.patch("subprocess.Popen") as popen,
            mock.patch("socket.socket") as socket_call,
            mock.patch("os.environ") as environ,
        ):
            report = stack_plan.build_stack_plan(profile)
        for probe in (opened, read, stat_call, resolve, spawned, popen):
            probe.assert_not_called()
        socket_call.assert_not_called()
        environ.__getitem__.assert_not_called()
        environ.get.assert_not_called()
        return report


def service(report, node_id):
    return next(node for node in report["services"] if node["id"] == node_id)


def route(report, name):
    return next(item for item in report["routes"] if item["name"] == name)


class ValidFixtureTests(unittest.TestCase):
    def test_fixture_shape_and_wiring(self):
        profile = stack_profile()
        frozen = copy.deepcopy(profile)
        report = pure_plan(profile)
        self.assertEqual(profile, frozen)
        self.assertEqual(report["status"], "unverified")
        self.assertFalse(report["executes"])
        self.assertFalse(report["promotes"])
        self.assertFalse(report["deployment_ready"])
        self.assertEqual(report["name"], "example")
        self.assertEqual(report["mode"], "standalone")
        self.assertEqual(report["target"], profile["target"])
        self.assertEqual(report["models"], profile["models"])
        for mutator, member in (
            (report["models"][0]["files"].append, {"x": 1}),
            (report["services"][0]["models"].append, "evil"),
            (report["services"][0]["payload"].update, {"x": 1}),
            (report["target"].update, {"evil": 1}),
        ):
            mutator(member)
        self.assertEqual(profile, frozen)
        self.assertNotIn(report["models"], (profile["models"],))
        ids = [node["id"] for node in report["services"]]
        self.assertEqual(ids, report["start_order"])
        self.assertIn("worker-admission", ids)
        self.assertEqual(report["stop_order"], list(reversed(report["start_order"])))
        worker = service(report, "worker")
        guard = service(report, "worker-admission")
        gateway = service(report, "gateway")
        self.assertEqual(guard["component"], "admission_guard")
        self.assertEqual(guard["manager"], "unimplemented")
        self.assertIsNone(guard["definition"])
        self.assertIsNone(guard["network"])
        self.assertIsNone(guard["payload"])
        self.assertIsNone(guard["config"])
        self.assertEqual(guard["models"], [])
        self.assertEqual(guard["environment_files"], [])
        self.assertFalse(guard["requires_admission"])
        self.assertEqual(guard["device"]["id"], "cpu")
        self.assertEqual(guard["dependencies"], ["worker"])
        self.assertEqual(guard["blocked_by"], ["admission_controller_not_implemented"])
        self.assertEqual(guard["endpoint"], "http://127.0.0.1:19002")
        self.assertEqual(guard["unit"], "khazlai-example.worker-admission.service")
        self.assertTrue(worker["requires_admission"])
        self.assertEqual(worker["dependencies"], [])
        self.assertEqual(worker["manager"], "native_systemd")
        self.assertIsNone(worker["network"])
        self.assertEqual(worker["definition"], worker["unit"])
        self.assertEqual(worker["unit"], "khazlai-example.worker.service")
        self.assertEqual(gateway["unit"], "khazlai-example.gateway.service")
        self.assertEqual(gateway["definition"], "khazlai-example.gateway.container")
        self.assertEqual(gateway["manager"], "podman_quadlet")
        self.assertEqual(gateway["network"], "host")
        self.assertEqual(
            sorted(gateway["dependencies"]),
            sorted(["worker-admission", "utility", "image-service"]),
        )
        self.assertEqual(service(report, "utility")["network"], "host")
        self.assertIsNone(service(report, "image-service")["network"])
        for node_id in ("utility", "image-service"):
            self.assertEqual(service(report, node_id)["dependencies"], [])
        for name, upstream, entry in (
            ("assistant", "http://127.0.0.1:19002", "http://127.0.0.1:19005"),
            ("transcribe", "http://127.0.0.1:19003", "http://127.0.0.1:19005"),
            (
                "generate-image",
                "http://127.0.0.1:19004",
                "http://127.0.0.1:19005",
            ),
        ):
            record = route(report, name)
            self.assertEqual(record["via"], "gateway")
            self.assertEqual(record["upstream_url"], upstream)
            self.assertEqual(record["entrypoint_url"], entry)
            self.assertEqual(record["gateway_unit"], "khazlai-example.gateway.service")
        self.assertEqual(
            route(report, "assistant")["upstream_node"], "worker-admission"
        )
        self.assertEqual(route(report, "assistant")["upstream_model"], "chat-model")
        self.assertEqual(route(report, "assistant")["provider"], "worker")
        self.assertEqual(
            [item["name"] for item in report["routes"]],
            ["assistant", "generate-image", "transcribe"],
        )
        self.assertLess(
            report["start_order"].index("worker"),
            report["start_order"].index("worker-admission"),
        )
        self.assertLess(
            report["start_order"].index("worker-admission"),
            report["start_order"].index("gateway"),
        )
        self.assertEqual(
            report["blockers"],
            [
                "service_rendering_and_apply_not_implemented",
                "prerequisite_and_payload_acquisition_not_implemented",
                "model_gpu_gateway_qualification_not_implemented",
                "activation_rollback_not_implemented",
                "admission_controller_not_implemented:worker",
            ],
        )
        self.assertEqual(len(report["preconditions"]), 5)
        steps = report["verification_steps"]
        self.assertEqual(steps[0]["operation"], "check_host_prerequisites")
        self.assertEqual(steps[0]["status"], "not_implemented")
        ops = [s["operation"] for s in steps]
        self.assertIn("verify_native_artifacts", ops)
        self.assertIn("verify_image_digest", ops)
        self.assertIn("inspect_configuration", ops)
        self.assertIn("resolve_environment_files", ops)
        asset = [s for s in steps if s["operation"] == "verify_model_asset"]
        self.assertEqual(len(asset), 5)
        native = [s for s in steps if s["operation"] == "verify_native_artifacts"]
        self.assertEqual({s["service"] for s in native}, {"worker", "image-service"})
        for step in native:
            self.assertEqual(step["status"], "pending")
            self.assertEqual(
                step["argv"][:3],
                ["khazlai", "verify-artifacts", "--manifest"],
            )
            self.assertEqual(step["argv"][3], step["manifest"])
        image_steps = [s for s in steps if s["operation"] == "verify_image_digest"]
        self.assertEqual({s["service"] for s in image_steps}, {"utility", "gateway"})
        self.assertTrue(
            all(
                s["status"]
                == (
                    "pending"
                    if s["operation"] == "verify_native_artifacts"
                    else "not_implemented"
                )
                for s in steps
            )
        )
        env = [s for s in steps if s["operation"] == "resolve_environment_files"]
        self.assertEqual(len(env), 1)
        self.assertEqual(env[0]["service"], "gateway")
        self.assertEqual(env[0]["paths"], ["/srv/example/secrets/gateway.env"])
        warnings = report["warnings"]
        codes = [w["code"] for w in warnings]
        self.assertIn("shared_gpu", codes)
        self.assertNotIn("network_exposure", codes)
        self.assertNotIn("direct_rerank", codes)
        shared = next(w for w in warnings if w["code"] == "shared_gpu")
        self.assertEqual(shared["device"], "gpu-a")
        self.assertEqual(shared["services"], ["image-service", "worker"])

    def test_order_independent_identical_report(self):
        profile = stack_profile()
        shuffled = copy.deepcopy(profile)
        shuffled["services"] = list(reversed(shuffled["services"]))
        shuffled["routes"] = list(reversed(shuffled["routes"]))
        self.assertEqual(pure_plan(profile), pure_plan(shuffled))

    def test_cpu_only_and_optional_components(self):
        profile = stack_profile()
        profile["services"] = [s for s in profile["services"] if s["id"] != "utility"]
        profile["routes"] = [r for r in profile["routes"] if r["name"] != "transcribe"]
        profile["models"] = [m for m in profile["models"] if m["id"] != "speech"]
        profile["devices"] = []
        for s in profile["services"]:
            s["device"] = "cpu"
        profile["services"][0]["admission"] = {"required": False}
        report = pure_plan(profile)
        self.assertEqual(report["status"], "unverified")
        self.assertNotIn("worker-admission", [n["id"] for n in report["services"]])
        warnings = [w["code"] for w in report["warnings"]]
        self.assertNotIn("shared_gpu", warnings)
        self.assertEqual(
            route(report, "assistant")["upstream_url"],
            "http://127.0.0.1:19001",
        )
        profile["services"].append(
            {
                "id": "cache",
                "component": "valkey",
                "listen": {"host": "127.0.0.1", "port": 19006},
                "device": "cpu",
                "models": [],
                "depends_on": [],
                "environment_files": [],
                "config": "/srv/example/config/valkey.conf",
                "payload": {
                    "image": "registry.example.invalid/valkey@sha256:" + "3" * 64
                },
                "admission": {"required": False},
            }
        )
        expect_invalid(profile)
        for s in profile["services"]:
            if s["id"] == "gateway":
                s["depends_on"] = ["cache"]
        report = pure_plan(profile)
        self.assertEqual(
            service(report, "cache")["endpoint"], "redis://127.0.0.1:19006"
        )
        self.assertIn("cache", service(report, "gateway")["dependencies"])
        self.assertLess(
            report["start_order"].index("cache"),
            report["start_order"].index("gateway"),
        )


class StrictValidationTests(unittest.TestCase):
    def run_case(self, mutator):
        profile = stack_profile()
        mutator(profile)
        expect_invalid(profile)

    def test_top_level_keys_and_scalars(self):
        self.run_case(lambda p: p.update(extra=1))
        self.run_case(lambda p: p.pop("name"))
        self.run_case(lambda p: p.update(schema_version=True))
        self.run_case(lambda p: p.update(schema_version=2))
        self.run_case(lambda p: p.update(kind="other"))
        self.run_case(lambda p: p.update(mode="full_localai"))
        self.run_case(lambda p: p.update(mode="docker"))
        self.run_case(lambda p: p.update(name="Bad_Name"))
        self.run_case(lambda p: p.update(name="a" * 33))
        self.run_case(lambda p: p.update(name="1abc"))
        self.run_case(lambda p: p.update(name=""))

    def test_target_rules(self):
        self.run_case(lambda p: p["target"].update(os="ubuntu"))
        self.run_case(lambda p: p["target"].update(container_runtime="docker"))
        self.run_case(lambda p: p["target"].update(service_scope="system"))
        self.run_case(lambda p: p["target"].update(extra=1))
        self.run_case(lambda p: p["target"].pop("os"))
        self.run_case(lambda p: p["target"].update(rocm_version="7.1.1.4"))
        self.run_case(lambda p: p["target"].update(rocm_version=""))
        self.run_case(lambda p: p["target"].update(rocm_version="x"))
        profile = stack_profile()
        profile["target"]["rocm_version"] = "7"
        self.assertEqual(pure_plan(profile)["status"], "unverified")

    def test_identifier_and_name_rules(self):
        self.run_case(
            lambda p: p["devices"].append(
                {"id": "CPU", "backend": "hip", "selector": "1"}
            )
        )
        self.run_case(
            lambda p: p["devices"].append(
                {"id": "cpu", "backend": "hip", "selector": "1"}
            )
        )
        self.run_case(
            lambda p: p["devices"].append(
                {"id": "gpu-a", "backend": "vulkan", "selector": "1"}
            )
        )
        self.run_case(
            lambda p: p["devices"].append(
                {"id": "gpu-b", "backend": "hip", "selector": "0"}
            )
        )
        self.run_case(lambda p: p["devices"][0].update(selector=""))
        self.run_case(lambda p: p["devices"][0].update(selector="0,1"))
        self.run_case(lambda p: p["devices"][0].update(selector="pci 0"))
        self.run_case(lambda p: p["devices"][0].update(backend="cuda"))
        self.run_case(lambda p: p["devices"][0].update(extra=1))
        self.run_case(lambda p: p["services"][0].update(id="Worker"))
        self.run_case(lambda p: p["services"].append(copy.deepcopy(p["services"][0])))
        self.run_case(lambda p: p["models"].append(copy.deepcopy(p["models"][0])))
        self.run_case(lambda p: p["routes"][0].update(name="bad name"))
        self.run_case(lambda p: p["routes"].append(copy.deepcopy(p["routes"][0])))
        self.run_case(lambda p: p["models"][0].update(api_name="bad name"))
        self.run_case(lambda p: p["models"][0].update(api_name=""))

    def test_path_rules(self):
        def set_file(profile, value):
            profile["models"][0]["files"][0]["path"] = value

        for bad in (
            "relative/path",
            "/srv/../escape",
            "/srv/./x",
            "/srv/",
            "/",
            "//srv/x",
            "~/models/x",
            "/srv/$HOME/x",
            "/srv/%i/x",
            "/srv/x\ty",
            "/srv/x\ny",
            "/srv/x\x7fy",
        ):
            self.run_case(lambda p, v=bad: set_file(p, v))
        profile = stack_profile()
        profile["models"][0]["files"][0]["path"] = "/srv/x dir/file-é.gguf"
        self.assertEqual(pure_plan(profile)["status"], "unverified")

    def test_model_and_asset_rules(self):
        self.run_case(lambda p: p.update(models=[]))
        self.run_case(lambda p: p["models"][0].update(kind="unknown"))
        self.run_case(lambda p: p["models"][0].update(extra=1))
        self.run_case(lambda p: p["models"][0].pop("files"))
        self.run_case(lambda p: p["models"][0].update(files=[]))
        self.run_case(
            lambda p: p["models"][0]["files"].append(
                copy.deepcopy(p["models"][0]["files"][0])
            )
        )
        self.run_case(lambda p: p["models"][0]["files"][0].update(sha256="A" * 64))
        self.run_case(lambda p: p["models"][0]["files"][0].update(sha256="a" * 63))
        self.run_case(lambda p: p["models"][0]["files"][0].update(name=""))
        self.run_case(lambda p: p["models"][0]["files"][0].update(name="bad name"))
        self.run_case(lambda p: p["models"][0]["files"][0].update(extra=1))
        self.run_case(lambda p: p["models"][0].pop("kind"))

        def drop_image_asset(profile):
            profile["models"][2]["files"] = [
                f for f in profile["models"][2]["files"] if f["name"] != "vae"
            ]

        self.run_case(drop_image_asset)

        def vision_missing_projector(profile):
            profile["models"][0]["kind"] = "vision"

        self.run_case(vision_missing_projector)

        def vision_ok(profile):
            profile["models"][0]["kind"] = "vision"
            profile["models"][0]["files"].append(
                {
                    "name": "projector",
                    "path": "/srv/example/models/proj.gguf",
                    "sha256": "f" * 64,
                }
            )

        profile = stack_profile()
        vision_ok(profile)
        self.assertEqual(pure_plan(profile)["status"], "unverified")

        def conflicting_share(profile):
            profile["models"][1]["files"][0]["path"] = profile["models"][0]["files"][0][
                "path"
            ]

        self.run_case(conflicting_share)

        def shared_pin(profile):
            for model_index in (0, 2):
                profile["models"][model_index]["files"].append(
                    {
                        "name": "shared",
                        "path": "/srv/example/models/shared.safetensors",
                        "sha256": "9" * 64,
                    }
                )

        profile = stack_profile()
        shared_pin(profile)
        report = pure_plan(profile)
        assets = [
            s
            for s in report["verification_steps"]
            if s["operation"] == "verify_model_asset"
            and s["path"] == "/srv/example/models/shared.safetensors"
        ]
        self.assertEqual(len(assets), 1)
        self.assertEqual(assets[0]["models"], ["chat", "image"])

    def test_service_and_payload_rules(self):
        self.run_case(lambda p: p.update(services=[]))
        self.run_case(lambda p: p["services"][0].update(extra=1))
        self.run_case(lambda p: p["services"][0].pop("config"))
        self.run_case(lambda p: p["services"][0].update(component="nope"))
        self.run_case(
            lambda p: [
                s.update(component="localai")
                for s in p["services"]
                if s["component"] == "llama_cpp"
            ]
        )
        self.run_case(
            lambda p: [
                s.update(component="localai")
                for s in p["services"]
                if s["component"] == "stable_diffusion_cpp"
            ]
        )
        self.run_case(
            lambda p: p["services"].append(
                copy.deepcopy(
                    next(s for s in p["services"] if s["component"] == "bifrost")
                )
            )
        )
        self.run_case(lambda p: p["services"][0].update(models=[]))
        self.run_case(lambda p: p["services"][3].update(models=["chat"]))
        self.run_case(lambda p: p["services"][0].update(models=["unknown"]))
        self.run_case(lambda p: p["services"][0].update(models=["chat", "chat"]))
        self.run_case(lambda p: p["services"][0].update(depends_on=["unknown"]))
        self.run_case(lambda p: p["services"][0].update(depends_on=["worker"]))
        self.run_case(lambda p: p["services"][0].update(device="gpu-x"))

        def unused_model(profile):
            profile["routes"] = [r for r in profile["routes"] if r["model"] != "chat"]

        self.run_case(unused_model)

        def unrouted_assignment(profile):
            profile["routes"] = [
                r for r in profile["routes"] if r["name"] != "generate-image"
            ]

        self.run_case(unrouted_assignment)

        def dup_api_within_service(profile):
            profile["models"].append(
                {
                    "id": "chat2",
                    "api_name": "chat-model",
                    "kind": "chat",
                    "files": [
                        {
                            "name": "weights",
                            "path": "/srv/example/models/c2.gguf",
                            "sha256": "0" * 64,
                        }
                    ],
                }
            )
            profile["services"][0]["models"].append("chat2")
            profile["routes"].append(
                {
                    "name": "alias-chat2",
                    "service": "worker",
                    "model": "chat2",
                    "via": "gateway",
                }
            )

        self.run_case(dup_api_within_service)

        self.run_case(
            lambda p: p["models"].append(
                {
                    "id": "orphan",
                    "api_name": "orphan-model",
                    "kind": "chat",
                    "files": [
                        {
                            "name": "weights",
                            "path": "/srv/example/models/orphan.gguf",
                            "sha256": "7" * 64,
                        }
                    ],
                }
            )
        )

        def api_shared_across_services(profile):
            profile["models"].append(
                {
                    "id": "chat2",
                    "api_name": "chat-model",
                    "kind": "embedding",
                    "files": [
                        {
                            "name": "weights",
                            "path": "/srv/example/models/c2.gguf",
                            "sha256": "0" * 64,
                        }
                    ],
                }
            )
            profile["services"][1]["models"] = ["speech", "chat2"]
            profile["routes"].append(
                {
                    "name": "alias2",
                    "service": "utility",
                    "model": "chat2",
                    "via": "gateway",
                }
            )

        profile = stack_profile()
        api_shared_across_services(profile)
        self.assertEqual(pure_plan(profile)["status"], "unverified")

    def test_payload_rules(self):
        self.run_case(lambda p: p["services"][0].update(payload={"image": "x"}))
        self.run_case(lambda p: p["services"][0]["payload"].update(extra=1))
        self.run_case(lambda p: p["services"][0]["payload"].pop("executable"))
        self.run_case(lambda p: p["services"][1]["payload"].pop("image"))
        self.run_case(
            lambda p: p["services"][1]["payload"].update(image="localai:latest")
        )
        self.run_case(
            lambda p: p["services"][1]["payload"].update(
                image="docker.io/library/localai:tag"
            )
        )
        self.run_case(
            lambda p: p["services"][1]["payload"].update(
                image="registry.io/localai@sha256:" + "A" * 64
            )
        )
        self.run_case(
            lambda p: p["services"][1]["payload"].update(
                image="registry.io/localai@sha256:" + "1" * 63
            )
        )
        self.run_case(
            lambda p: p["services"][1]["payload"].update(
                image="localhost/localai@sha1:" + "1" * 40
            )
        )
        self.run_case(
            lambda p: p["services"][1]["payload"].update(
                image="reg:99999/localai@sha256:" + "1" * 64
            )
        )
        self.run_case(
            lambda p: p["services"][1]["payload"].update(
                image="reg.io/UPPER/localai@sha256:" + "1" * 64
            )
        )
        self.run_case(
            lambda p: p["services"][1]["payload"].update(
                image="reg.io//localai@sha256:" + "1" * 64
            )
        )
        self.run_case(
            lambda p: p["services"][1]["payload"].update(
                image="reg.io:/localai@sha256:" + "1" * 64
            )
        )
        self.run_case(
            lambda p: p["services"][1]["payload"].update(
                image="reg.io:５０００/localai@sha256:" + "1" * 64
            )
        )
        self.run_case(
            lambda p: p["services"][1]["payload"].update(
                image="reg.io:5000:9/localai@sha256:" + "1" * 64
            )
        )
        self.run_case(
            lambda p: p["services"][1]["payload"].update(
                image="reg.io:0/localai@sha256:" + "1" * 64
            )
        )
        self.run_case(
            lambda p: p["services"][1]["payload"].update(
                image="reg.io:65536/localai@sha256:" + "1" * 64
            )
        )
        for port in (1, 65535):
            profile = stack_profile()
            profile["services"][1]["payload"]["image"] = (
                f"reg.io:{port}/localai@sha256:" + "1" * 64
            )
            self.assertEqual(pure_plan(profile)["status"], "unverified")
        self.run_case(
            lambda p: p["services"][1]["payload"].update(
                image="https://reg.io/localai@sha256:" + "1" * 64
            )
        )
        self.run_case(
            lambda p: p["services"][1]["payload"].update(
                image="reg.io/a@b@sha256:" + "1" * 64
            )
        )
        self.run_case(
            lambda p: p["services"][1]["payload"].update(
                image="[fd00::1]/x@sha256:" + "1" * 64
            )
        )
        for good in (
            "reg.io:8443/ns/localai@sha256:" + "1" * 64,
            "localhost:5000/localai@sha256:" + "1" * 64,
            "192.168.1.9/ns/deep/x@sha256:" + "1" * 64,
        ):
            profile = stack_profile()
            profile["services"][1]["payload"]["image"] = good
            self.assertEqual(pure_plan(profile)["status"], "unverified", good)

    def test_environment_and_secret_rules(self):
        self.run_case(
            lambda p: p["services"][3].update(environment_files=["relative.env"])
        )
        self.run_case(
            lambda p: p["services"][3]["environment_files"].append(
                p["services"][3]["environment_files"][0]
            )
        )
        self.run_case(lambda p: p["services"][3].update(environment={"API_KEY": "x"}))
        self.run_case(lambda p: p["services"][3].update(api_key="x"))
        self.run_case(lambda p: p["services"][3].update(token="x"))
        self.run_case(lambda p: p["services"][3].update(password="x"))
        self.run_case(lambda p: p["services"][3].update(env={}))

    def test_listener_and_collision_rules(self):
        def set_listen(index, host, port):
            def apply(profile):
                profile["services"][index]["listen"] = {
                    "host": host,
                    "port": port,
                }

            return apply

        self.run_case(set_listen(0, "localhost", 19001))
        self.run_case(set_listen(0, "127.0.0.1", 0))
        self.run_case(set_listen(0, "127.0.0.1", 65536))
        self.run_case(set_listen(0, "127.0.0.1", True))
        self.run_case(set_listen(0, "127.0.0.1", "19001"))
        self.run_case(set_listen(0, "fe80::1%eth0", 19001))
        self.run_case(set_listen(0, "::ffff:127.0.0.1", 19001))
        self.run_case(set_listen(0, "127.0.0.1", 19003))
        self.run_case(set_listen(0, "0.0.0.0", 19003))
        self.run_case(set_listen(0, "::", 19003))
        self.run_case(set_listen(1, "::", 19004))

        profile = stack_profile()
        profile["services"][0]["listen"] = {
            "host": "::1",
            "port": 19001,
        }
        report = pure_plan(profile)
        self.assertEqual(service(report, "worker")["endpoint"], "http://[::1]:19001")
        self.assertEqual(service(report, "worker")["listen"]["host"], "::1")

        profile = stack_profile()
        profile["services"][0]["listen"] = {
            "host": "::",
            "port": 19001,
        }
        report = pure_plan(profile)
        self.assertEqual(service(report, "worker")["endpoint"], "http://[::1]:19001")
        warning = [w for w in report["warnings"] if w["code"] == "network_exposure"]
        self.assertTrue(any("worker" in w["services"] for w in warning))

        profile = stack_profile()
        profile["services"][1]["listen"] = {
            "host": "192.168.1.5",
            "port": 19001,
        }
        self.assertEqual(pure_plan(profile)["status"], "unverified")

        profile = stack_profile()
        profile["services"][0]["listen"]["host"] = "::ffff:0a00:0001"
        expect_invalid(profile)

        profile = stack_profile()
        profile["services"][1]["listen"] = {
            "host": "0:0:0:0:0:0:0:1",
            "port": 19001,
        }
        profile["services"][0]["listen"] = {"host": "::1", "port": 19001}
        expect_invalid(profile)

    def test_environment_files_keep_order(self):
        profile = stack_profile()
        profile["services"][3]["environment_files"] = [
            "/srv/example/secrets/z-first.env",
            "/srv/example/secrets/a-second.env",
        ]
        report = pure_plan(profile)
        gateway = service(report, "gateway")
        self.assertEqual(
            gateway["environment_files"],
            [
                "/srv/example/secrets/z-first.env",
                "/srv/example/secrets/a-second.env",
            ],
        )
        step = next(
            s
            for s in report["verification_steps"]
            if s["operation"] == "resolve_environment_files"
        )
        self.assertEqual(step["paths"], gateway["environment_files"])

    def test_unit_names_are_unambiguous(self):
        left = stack_profile()
        left["name"] = "a-b"
        left["services"][0]["id"] = "c"
        for record in left["routes"]:
            if record["service"] == "worker":
                record["service"] = "c"
        left["services"][0]["listen"]["port"] = 19101
        left["services"][0]["admission"]["listen"]["port"] = 19102
        right = stack_profile()
        right["name"] = "a"
        right["services"][0]["id"] = "b-c"
        for record in right["routes"]:
            if record["service"] == "worker":
                record["service"] = "b-c"
        first = pure_plan(left)
        second = pure_plan(right)
        self.assertEqual(service(first, "c")["unit"], "khazlai-a-b.c.service")
        self.assertEqual(service(second, "b-c")["unit"], "khazlai-a.b-c.service")
        self.assertEqual(
            service(first, "c-admission")["unit"],
            "khazlai-a-b.c-admission.service",
        )
        self.assertEqual(
            service(second, "b-c-admission")["unit"],
            "khazlai-a.b-c-admission.service",
        )

    def test_multiple_inference_workers(self):
        profile = stack_profile()
        profile["devices"].append({"id": "gpu-b", "backend": "hip", "selector": "1"})
        for node_id, device, port in (
            ("worker-b", "gpu-b", 19007),
            ("worker-c", "cpu", 19008),
        ):
            profile["services"].append(
                {
                    "id": node_id,
                    "component": "llama_cpp",
                    "listen": {"host": "127.0.0.1", "port": port},
                    "device": device,
                    "models": ["chat"],
                    "depends_on": [],
                    "environment_files": [],
                    "config": f"/srv/example/config/{node_id}.ini",
                    "payload": {
                        "executable": f"/srv/example/bin/{node_id}",
                        "artifact_manifest": f"/srv/example/pins/{node_id}.toml",
                    },
                    "admission": {"required": False},
                }
            )
            profile["routes"].append(
                {
                    "name": f"assistant-{node_id}",
                    "service": node_id,
                    "model": "chat",
                    "via": "gateway",
                }
            )
        report = pure_plan(profile)
        self.assertEqual(report["status"], "unverified")
        for node_id in ("worker", "worker-b", "worker-c"):
            self.assertIn(node_id, [e["id"] for e in report["services"]])
        units = [entry["unit"] for entry in report["services"]]
        self.assertEqual(len(units), len(set(units)))
        gateway_deps = service(report, "gateway")["dependencies"]
        self.assertIn("worker-b", gateway_deps)
        self.assertIn("worker-c", gateway_deps)
        self.assertEqual(
            route(report, "assistant-worker-b")["upstream_url"],
            "http://127.0.0.1:19007",
        )
        assets = [
            s
            for s in report["verification_steps"]
            if s["operation"] == "verify_model_asset"
            and s["path"] == "/srv/example/models/chat.gguf"
        ]
        self.assertEqual(len(assets), 1)
        shared = [w for w in report["warnings"] if w["code"] == "shared_gpu"]
        self.assertEqual(
            sorted(shared[0]["services"]),
            ["image-service", "worker"],
        )

    def test_route_derived_cycle_fails(self):
        profile = stack_profile()
        profile["services"][0]["depends_on"] = ["gateway"]
        expect_invalid(profile)

    def test_adr_example_parses_and_validates(self):
        doc = (
            Path(__file__).resolve().parents[1]
            / "lode"
            / "decisions"
            / "008-whole-stack-deployment-plan.md"
        ).read_text()
        fence = re.search(r"```toml\n(.*?)```", doc, re.DOTALL)
        if fence is None:
            self.fail("ADR 008 is missing the toml example fence")
        text = fence.group(1)
        profile = tomllib.loads(text)
        expect_invalid(profile)
        pinned = tomllib.loads(text.replace("<sha256>", "0" * 64))
        report = pure_plan(pinned)
        self.assertEqual(report["status"], "unverified")
        self.assertIn(
            "worker-admission",
            [entry["id"] for entry in report["services"]],
        )
        self.assertEqual(len(report["routes"]), 3)

    def test_wrong_member_types_controlled(self):
        profile = stack_profile()
        profile["services"][0]["admission"] = "always"
        expect_invalid(profile)
        profile = stack_profile()
        profile["services"][0]["models"] = "chat"
        expect_invalid(profile)
        profile = stack_profile()
        profile["services"][0]["depends_on"] = "gateway"
        expect_invalid(profile)
        profile = stack_profile()
        profile["services"][0]["environment_files"] = "/srv/x.env"
        expect_invalid(profile)
        profile = stack_profile()
        profile["services"][0]["listen"] = "127.0.0.1:19001"
        expect_invalid(profile)
        profile = stack_profile()
        profile["services"][0]["admission"] = {"required": None}
        expect_invalid(profile)

    def test_admission_rules(self):
        self.run_case(lambda p: p["services"][0].update(admission={"required": True}))
        self.run_case(lambda p: p["services"][0].update(admission={"required": "yes"}))
        self.run_case(lambda p: p["services"][0]["admission"].update(extra=1))
        self.run_case(
            lambda p: p["services"][1].update(
                admission={
                    "required": True,
                    "listen": {"host": "127.0.0.1", "port": 19007},
                }
            )
        )

        def guard_collision(profile):
            profile["services"].append(
                {
                    "id": "worker-admission",
                    "component": "localai",
                    "listen": {"host": "127.0.0.1", "port": 19008},
                    "device": "cpu",
                    "models": ["speech"],
                    "depends_on": [],
                    "environment_files": [],
                    "config": "/srv/example/config/x",
                    "payload": {
                        "image": "registry.example.invalid/x@sha256:" + "4" * 64
                    },
                    "admission": {"required": False},
                }
            )
            profile["services"] = [
                s for s in profile["services"] if s["id"] != "utility"
            ]
            profile["routes"] = [
                r for r in profile["routes"] if r["name"] != "transcribe"
            ]
            profile["routes"].append(
                {
                    "name": "transcribe",
                    "service": "worker-admission",
                    "model": "speech",
                    "via": "gateway",
                }
            )

        self.run_case(guard_collision)

    def test_dependency_cycles_and_routes(self):
        def explicit_cycle(profile):
            profile["services"][0]["depends_on"] = ["gateway"]
            profile["services"][3]["depends_on"] = ["worker"]

        self.run_case(explicit_cycle)
        self.run_case(lambda p: p["routes"][0].update(via="direct"))
        self.run_case(lambda p: p["routes"][0].update(model="unknown"))
        self.run_case(lambda p: p["routes"][0].update(service="unknown"))
        self.run_case(lambda p: p["routes"][0].update(service="gateway"))
        self.run_case(lambda p: p["routes"][0].update(model="speech"))
        self.run_case(lambda p: p.update(routes=[]))
        self.run_case(lambda p: p["routes"][0].update(extra=1))
        self.run_case(lambda p: p["routes"][0].pop("via"))

        def rerank_direct(profile):
            profile["models"].append(
                {
                    "id": "rank",
                    "api_name": "rank-model",
                    "kind": "rerank",
                    "files": [
                        {
                            "name": "weights",
                            "path": "/srv/example/models/rank.gguf",
                            "sha256": "8" * 64,
                        }
                    ],
                }
            )
            profile["services"][0]["models"].append("rank")
            profile["routes"].append(
                {
                    "name": "ranking",
                    "service": "worker",
                    "model": "rank",
                    "via": "direct",
                }
            )

        profile = stack_profile()
        rerank_direct(profile)
        report = pure_plan(profile)
        record = route(report, "ranking")
        self.assertEqual(record["via"], "direct")
        self.assertIsNone(record["gateway_unit"])
        self.assertEqual(record["entrypoint_url"], "http://127.0.0.1:19002")
        self.assertEqual(record["upstream_url"], "http://127.0.0.1:19002")
        warning = [w for w in report["warnings"] if w["code"] == "direct_rerank"]
        self.assertEqual(warning[0]["route"], "ranking")
        self.assertEqual(
            service(report, "gateway")["dependencies"],
            ["image-service", "utility", "worker-admission"],
        )

        def rerank_gateway(profile):
            rerank_direct(profile)
            profile["routes"][-1]["via"] = "gateway"

        self.run_case(rerank_gateway)

        def route_cycle(profile):
            profile["services"][3]["depends_on"] = ["utility"]
            profile["services"][1]["depends_on"] = ["gateway"]

        self.run_case(route_cycle)


if __name__ == "__main__":
    unittest.main()
