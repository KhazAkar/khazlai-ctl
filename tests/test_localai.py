import hashlib
import json
import os
import subprocess
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest import mock

from test_generation import pure_generate, setup_profile
from test_lifecycle import FakeManager, fixture, patched
from test_stack_changes import mdl, svc

from khazlai_ctl import (
    generation,
    generation_stage,
    generation_store,
    host,
    lifecycle,
)


def utility_profile(with_settings=True):
    """Standalone trio plus a LocalAI utility service with all five kinds."""
    profile = setup_profile()
    for model_id, kind, files in (
        ("utility-chat", "chat", [("weights", "/models-src/chat/weights.gguf")]),
        ("utility-embed", "embedding", [("weights", "/models-src/embed/weights.gguf")]),
        ("utility-rerank", "rerank", [("weights", "/models-src/rerank/weights.gguf")]),
        (
            "utility-stt",
            "stt",
            [
                ("weights", "/models-src/stt/model.bin"),
                ("config", "/models-src/stt/config.json"),
                ("tokenizer", "/models-src/stt/tokenizer.json"),
                ("vocabulary", "/models-src/stt/vocabulary.json"),
                ("preprocessor", "/models-src/stt/preprocessor_config.json"),
            ],
        ),
        (
            "utility-tts",
            "tts",
            [
                ("weights", "/models-src/tts/voice.onnx"),
                ("config", "/models-src/tts/voice.onnx.json"),
            ],
        ),
    ):
        profile["models"].append(
            {
                "id": model_id,
                "api_name": model_id + "-api",
                "kind": kind,
                "files": [
                    {"name": name, "path": path, "sha256": "c" * 64}
                    for name, path in files
                ],
            }
        )
    settings = {}
    if with_settings:
        settings = {
            "threads": 4,
            "max_active_backends": 3,
            "scratch_size_mib": 64,
            "backend_paths": {
                "llama_cpp": "/opt/khazlai/backends/cpu-llama-cpp/run.sh",
                "faster_whisper": "/opt/khazlai/backends/faster-whisper/run.sh",
                "piper": "/opt/khazlai/backends/piper/run.sh",
            },
            "models": {
                "utility-chat": {
                    "context_size": 4096,
                    "cache_type_k": "f16",
                    "cache_type_v": "f16",
                    "flash_attention": False,
                    "use_tokenizer_template": True,
                    "speculation": {"type": "none"},
                    "sampling": {"temperature": 0.5, "top_p": 1.0, "top_k": 40},
                },
                "utility-embed": {"context_size": 8192},
                "utility-rerank": {"context_size": 2048},
                "utility-stt": {},
                "utility-tts": {},
            },
        }
    profile["services"].append(
        {
            "id": "utility",
            "component": "localai",
            "listen": {"host": "127.0.0.1", "port": 19010},
            "device": "cpu",
            "models": [
                "utility-chat",
                "utility-embed",
                "utility-rerank",
                "utility-stt",
                "utility-tts",
            ],
            "depends_on": [],
            "environment_files": [],
            "payload": {"image": "registry.example.invalid/localai@sha256:" + "1" * 64},
            "admission": {"required": False},
            "settings": settings,
        }
    )
    for model_id in ("utility-chat", "utility-embed", "utility-stt", "utility-tts"):
        profile["routes"].append(
            {
                "name": "utility-" + model_id.split("-", 1)[1],
                "service": "utility",
                "model": model_id,
                "via": "gateway",
            }
        )
    profile["routes"].append(
        {
            "name": "utility-rerank",
            "service": "utility",
            "model": "utility-rerank",
            "via": "direct",
        }
    )
    return profile


def report_for(profile, **kwargs):
    return pure_generate(profile, **kwargs)


def service_of(report, service_id):
    return next(s for s in report["services"] if s["id"] == service_id)


def content_of(report, path):
    return next(f["content"] for f in report["files"] if f["path"] == path)


class LocalaiSchemaTests(unittest.TestCase):
    def test_valid_settings_accepted(self):
        report = report_for(utility_profile())
        self.assertEqual(report["status"], "generated_unverified")
        self.assertEqual(service_of(report, "utility")["component"], "localai")

    def test_empty_settings_blocked_not_rejected(self):
        report = report_for(utility_profile(with_settings=False))
        self.assertEqual(report["status"], "blocked")
        self.assertTrue(
            any("incomplete localai settings" in b for b in report["blockers"]),
            report["blockers"],
        )

    def test_local_image_id_accepted(self):
        profile = utility_profile()
        svc(profile, "utility")["payload"]["image"] = "sha256:" + "a" * 64
        report = report_for(profile)
        self.assertEqual(report["status"], "generated_unverified")

    def test_image_forms_rejected(self):
        for bad in (
            "localai:latest",
            "sha256:" + "A" * 64,
            "sha256:abc",
            "sha256:" + "a" * 65,
            "registry.io/repo@sha256:" + "1" * 64 + "x",
            "localhost",
            "",
        ):
            profile = utility_profile()
            svc(profile, "utility")["payload"]["image"] = bad
            with (
                self.subTest(image=bad),
                self.assertRaises((ValueError, TypeError)),
            ):
                generation.generate_stack(profile, "/srv/store")

    def test_settings_key_and_type_rejections(self):
        base = utility_profile()["services"]
        service = next(s for s in base if s["id"] == "utility")
        good = service["settings"]
        cases = [
            {**good, "unknown": 1},
            {**good, "threads": True},
            {**good, "threads": 0},
            {**good, "threads": 4.5},
            {**good, "max_active_backends": 0},
            {**good, "max_active_backends": 99},
            {**good, "scratch_size_mib": "64"},
            {**good, "backend_paths": {"llama_cpp": "/opt/khazlai/backends/x/run.sh"}},
            {**good, "backend_paths": {**good["backend_paths"], "extra": "/x/run.sh"}},
            {
                **good,
                "backend_paths": {
                    **good["backend_paths"],
                    "piper": "/not/khazlai/piper/run.sh",
                },
            },
            {
                **good,
                "backend_paths": {
                    **good["backend_paths"],
                    "piper": "/opt/khazlai/backends/piper/run.sh,extra",
                },
            },
            {**good, "models": {**good["models"], "ghost": {}}},
            {**good, "models": {"utility-chat": good["models"]["utility-chat"]}},
            {
                **good,
                "models": {
                    **good["models"],
                    "utility-embed": {"context_size": True},
                },
            },
            {
                **good,
                "models": {
                    **good["models"],
                    "utility-stt": {"context_size": 512},
                },
            },
        ]
        for settings in cases:
            profile = utility_profile()
            svc(profile, "utility")["settings"] = settings
            with (
                self.subTest(settings=list(settings) or settings),
                self.assertRaises((ValueError, TypeError)),
            ):
                generation.generate_stack(profile, "/srv/store")

    def test_chat_knob_rejections(self):
        def chat(settings):
            profile = utility_profile()
            svc(profile, "utility")["settings"]["models"]["utility-chat"] = settings
            return profile

        good = utility_profile()
        knobs = svc(good, "utility")["settings"]["models"]["utility-chat"]
        cases = [
            {**knobs, "context_size": 0},
            {**knobs, "cache_type_k": "q6_k"},
            {**knobs, "flash_attention": "false"},
            {**knobs, "use_tokenizer_template": 1},
            {**knobs, "speculation": {"type": "tree"}},
            {
                **knobs,
                "speculation": {"type": "ngram_mod", "min": 8, "max": 4},
            },
            {
                **knobs,
                "speculation": {"type": "ngram_mod", "min": -1, "max": 4},
            },
            {**knobs, "sampling": {**knobs["sampling"], "temperature": float("nan")}},
            {**knobs, "sampling": {**knobs["sampling"], "temperature": 2.5}},
            {**knobs, "sampling": {**knobs["sampling"], "top_p": 0}},
            {**knobs, "sampling": {**knobs["sampling"], "top_p": 1.5}},
            {**knobs, "sampling": {**knobs["sampling"], "top_k": -1}},
            {**knobs, "sampling": {**knobs["sampling"], "top_k": True}},
            {**knobs, "sampling": {**knobs["sampling"], "extra": 1}},
            {**knobs, "extra_knob": True},
        ]
        for settings in cases:
            with (
                self.subTest(settings=settings),
                self.assertRaises((ValueError, TypeError)),
            ):
                generation.generate_stack(chat(settings), "/srv/store")


class LocalaiGenerationTests(unittest.TestCase):
    def setUp(self):
        self.report = report_for(utility_profile())
        self.utility = service_of(self.report, "utility")
        self.unit = content_of(self.report, self.utility["definition"])

    def test_renderer_version_and_revision(self):
        self.assertEqual(self.report["renderer_versions"]["localai"], 3)
        generation.generate_stack(utility_profile(), "/srv/store")
        recipe_entry = self.utility["revision"]
        self.assertTrue(len(recipe_entry) == 64)

    def test_models_yaml_exact_chat_shape(self):
        document = json.loads(content_of(self.report, self.utility["config"]))
        chat = next(i for i in document if i["name"] == "utility-chat-api")
        self.assertEqual(
            chat,
            {
                "name": "utility-chat-api",
                "backend": "llama-cpp",
                "parameters": {
                    "model": "utility-chat/weights.gguf",
                    "temperature": 0.5,
                    "top_p": 1.0,
                    "top_k": 40,
                },
                "threads": 4,
                "gpu_layers": 0,
                "f16": False,
                "known_usecases": ["chat"],
                "context_size": 4096,
                "cache_type_k": "f16",
                "cache_type_v": "f16",
                "flash_attention": "false",
                "template": {"use_tokenizer_template": True},
                "options": ["use_jinja:true"],
            },
        )

    def test_models_yaml_other_kinds(self):
        document = json.loads(content_of(self.report, self.utility["config"]))
        by_name = {i["name"]: i for i in document}
        embed = by_name["utility-embed-api"]
        self.assertEqual(embed["backend"], "llama-cpp")
        self.assertTrue(embed["embeddings"])
        self.assertEqual(embed["context_size"], 8192)
        self.assertEqual(embed["known_usecases"], ["embeddings"])
        rerank = by_name["utility-rerank-api"]
        self.assertTrue(rerank["reranking"])
        self.assertEqual(rerank["known_usecases"], ["rerank"])
        stt = by_name["utility-stt-api"]
        self.assertEqual(stt["backend"], "faster-whisper")
        self.assertEqual(stt["parameters"]["model"], "utility-stt")
        self.assertEqual(stt["known_usecases"], ["transcript"])
        tts = by_name["utility-tts-api"]
        self.assertEqual(tts["backend"], "piper")
        self.assertEqual(tts["parameters"]["model"], "utility-tts/voice.onnx")
        self.assertEqual(tts["known_usecases"], ["tts"])

    def test_ngram_speculation_options(self):
        profile = utility_profile()
        svc(profile, "utility")["settings"]["models"]["utility-chat"]["speculation"] = {
            "type": "ngram_mod",
            "min": 4,
            "max": 16,
        }
        report = report_for(profile)
        document = json.loads(
            content_of(report, service_of(report, "utility")["config"])
        )
        chat = next(i for i in document if i["name"] == "utility-chat-api")
        self.assertEqual(
            chat["options"],
            [
                "use_jinja:true",
                "spec_type:ngram-mod",
                "spec_ngram_mod_n_min:4",
                "spec_ngram_mod_n_max:16",
            ],
        )

    def test_unit_shape(self):
        unit = self.unit
        self.assertIn("StartLimitIntervalSec=60", unit)
        self.assertIn("StartLimitBurst=3", unit)
        self.assertIn("ContainerName=khazlai-example.utility", unit)
        self.assertIn("Pull=never", unit)
        self.assertIn("ReadOnly=true", unit)
        self.assertIn("ReadOnlyTmpfs=false", unit)
        self.assertIn("NoNewPrivileges=true", unit)
        self.assertIn("UserNS=keep-id", unit)
        self.assertIn("Entrypoint=/usr/bin/env", unit)
        self.assertIn("User=%U", unit)
        self.assertIn("Group=%G", unit)
        self.assertIn("Tmpfs=/tmp:rw,nodev,nosuid,noexec,size=64m,mode=1777", unit)
        self.assertFalse(
            any(
                line.startswith(("Environment=", "EnvironmentFile="))
                for line in unit.splitlines()
            )
        )
        self.assertIn("UnsetEnvironment=CONTAINER_HOST CONTAINER_CONNECTION", unit)

    def test_unit_argv_flags(self):
        unit = self.unit
        for fragment in (
            '"--address=127.0.0.1:19010"',
            '"--models-path=/models"',
            '"--backends-path=/opt/khazlai/backends"',
            '"--backends-system-path=/opt/khazlai/backends"',
            '"--localai-config-dir=/models"',
            '"--data-path=/tmp/data"',
            '"--threads=4"',
            '"--max-active-backends=3"',
            '"--autoload-galleries=false"',
            '"--galleries=[]"',
            '"--disable-web-ui"',
            '"--disable-runtime-settings"',
            '"--disable-gallery-endpoint"',
            '"--disable-mcp"',
            '"--disable-agents"',
            '"HF_HUB_OFFLINE=1"',
            '"LOCALAI_DISABLE_ASSISTANT=true"',
            '"LOCALAI_DISABLE_HARDWARE_DEFAULTS=true"',
        ):
            self.assertIn(fragment, unit, fragment)
        self.assertNotIn("--disable-local-ai-assistant", unit)
        self.assertIn(
            '"--external-grpc-backends='
            "faster-whisper:/opt/khazlai/backends/faster-whisper/run.sh,"
            "llama-cpp:/opt/khazlai/backends/cpu-llama-cpp/run.sh,"
            'piper:/opt/khazlai/backends/piper/run.sh"',
            unit,
        )

    def test_asset_placeholders_and_mounts(self):
        model_files = [
            f for f in self.report["files"] if f["path"].endswith("weights.gguf")
        ]
        placeholders = [f for f in model_files if f["content"] == ""]
        self.assertEqual(len(placeholders), 3, [f["path"] for f in model_files])
        for fragment in (
            'Mount="type=bind,source='
            + self.utility["definition"].rsplit("/", 1)[0]
            + '/models,destination=/models,readonly,relabel=shared"',
            "/models-src/chat/weights.gguf,destination=/models/utility-chat/weights.gguf,readonly,relabel=shared",
            "/models-src/stt/model.bin,destination=/models/utility-stt/model.bin,readonly,relabel=shared",
            "/models-src/stt/preprocessor_config.json,destination=/models/utility-stt/preprocessor_config.json,readonly,relabel=shared",
            "/models-src/tts/voice.onnx.json,destination=/models/utility-tts/voice.onnx.json,readonly,relabel=shared",
        ):
            self.assertIn(fragment, self.unit, fragment)

    def test_gateway_allowed_requests(self):
        gateway = service_of(self.report, "gateway")
        config = json.loads(content_of(self.report, gateway["config"]))
        provider = config["providers"]["khazlai-utility"]
        allowed = provider["custom_provider_config"]["allowed_requests"]
        self.assertTrue(allowed["speech"])
        self.assertTrue(allowed["transcription"])
        self.assertTrue(allowed["embedding"])
        self.assertTrue(allowed["chat_completion"])
        self.assertNotIn("rerank", json.dumps(provider))

    def test_asset_set_violations_blocked(self):
        profile = utility_profile()
        mdl(profile, "utility-stt")["files"] = [
            f
            for f in mdl(profile, "utility-stt")["files"]
            if f["name"] != "preprocessor"
        ]
        report = report_for(profile)
        self.assertEqual(report["status"], "blocked")
        self.assertTrue(any("localai model requires" in b for b in report["blockers"]))

        profile = utility_profile()
        mdl(profile, "utility-chat")["files"].append(
            {"name": "extra", "path": "/models-src/chat/x", "sha256": "c" * 64}
        )
        self.assertEqual(report_for(profile)["status"], "blocked")

    def test_mount_unsafe_asset_path_blocked(self):
        profile = utility_profile()
        mdl(profile, "utility-chat")["files"][0]["path"] = "/models/a,b.gguf"
        self.assertEqual(report_for(profile)["status"], "blocked")

    def test_env_files_blocked(self):
        profile = utility_profile()
        svc(profile, "utility")["environment_files"] = ["/etc/x.env"]
        report = report_for(profile)
        self.assertEqual(report["status"], "blocked")


LEGACY_UTILITY_V1 = {
    "revision": "87c031f98521bfa5f62528e27a7a4dd33048c5b6aa66dd39980f3cb8c493685a",
    "definition_sha256": "8e0c1719bc7ae942740bf843d16b7047f77ce3812424fd21052389626d9a8721",
}


class LocalaiRendererVersionTests(unittest.TestCase):
    def test_v1_retains_legacy_flag_and_revision(self):
        legacy_map = {
            "generation": 1,
            "bifrost": 3,
            "llama_cpp": 1,
            "stable_diffusion_cpp": 1,
            "localai": 1,
        }
        v1 = generation.generate_stack(
            utility_profile(), "/srv/store", renderer_versions=legacy_map
        )
        utility = service_of(v1, "utility")
        unit = content_of(v1, utility["definition"])
        self.assertIn('"--disable-webui"', unit)
        self.assertNotIn("--disable-web-ui", unit)
        self.assertNotIn("User=%U", unit)
        self.assertNotIn("Group=%G", unit)
        self.assertEqual(utility["revision"], LEGACY_UTILITY_V1["revision"])
        self.assertEqual(
            hashlib.sha256(unit.encode()).hexdigest(),
            LEGACY_UTILITY_V1["definition_sha256"],
        )
        # localai v2 changes only the utility revision (same bifrost map)
        v2 = generation.generate_stack(
            utility_profile(),
            "/srv/store",
            renderer_versions={**legacy_map, "localai": 2},
        )
        self.assertNotEqual(utility["revision"], service_of(v2, "utility")["revision"])
        for sid in ("worker", "image-service", "gateway"):
            self.assertEqual(
                service_of(v1, sid)["revision"],
                service_of(v2, sid)["revision"],
            )
        self.assertIn(
            '"--disable-web-ui"',
            content_of(v2, service_of(v2, "utility")["definition"]),
        )
        self.assertNotIn(
            '"--disable-webui"',
            content_of(v2, service_of(v2, "utility")["definition"]),
        )

    def test_v2_keeps_absolute_stt_and_frozen_bytes(self):
        legacy_map = {
            "generation": 1,
            "bifrost": 3,
            "llama_cpp": 1,
            "stable_diffusion_cpp": 1,
            "localai": 2,
        }
        v2 = generation.generate_stack(
            utility_profile(), "/srv/store", renderer_versions=legacy_map
        )
        utility = service_of(v2, "utility")
        unit = content_of(v2, utility["definition"])
        config = content_of(v2, utility["config"])
        self.assertIn("User=%U", unit)
        self.assertIn('"--disable-web-ui"', unit)
        self.assertIn('"/models/utility-stt"', config)
        self.assertEqual(
            utility["revision"],
            "d460a585f442f97b9b5eab27ed08f989617614343d13a87685a4ab59986e28fb",
        )
        self.assertEqual(
            hashlib.sha256(unit.encode()).hexdigest(),
            "3cdf9df09ddaeb3929b68f615de923dc2905b8188a830efec1c6281885511617",
        )
        self.assertEqual(
            hashlib.sha256(config.encode()).hexdigest(),
            "9b1214617b36dc1a0b619d39b3af09ab71235f0c6bf845a0ae0458a0176a2da1",
        )

    def test_v3_relative_stt_only_utility_changes(self):
        v2 = generation.generate_stack(
            utility_profile(),
            "/srv/store",
            renderer_versions={
                "generation": 1,
                "bifrost": 3,
                "llama_cpp": 1,
                "stable_diffusion_cpp": 1,
                "localai": 2,
            },
        )
        v3 = generation.generate_stack(
            utility_profile(),
            "/srv/store",
            renderer_versions={
                "generation": 1,
                "bifrost": 3,
                "llama_cpp": 1,
                "stable_diffusion_cpp": 1,
                "localai": 3,
            },
        )
        self.assertEqual(v3["renderer_versions"]["localai"], 3)
        self.assertNotEqual(
            service_of(v2, "utility")["revision"],
            service_of(v3, "utility")["revision"],
        )
        for sid in ("worker", "image-service", "gateway"):
            self.assertEqual(
                service_of(v2, sid)["revision"],
                service_of(v3, sid)["revision"],
            )
        cfg2 = json.loads(content_of(v2, service_of(v2, "utility")["config"]))
        cfg3 = json.loads(content_of(v3, service_of(v3, "utility")["config"]))
        for item in cfg3:
            model = item["parameters"]["model"]
            self.assertFalse(model.startswith("/"), model)
            self.assertNotIn("..", model.split("/"), model)
        by_name2 = {item["name"]: item for item in cfg2}
        by_name3 = {item["name"]: item for item in cfg3}
        for name, item3 in by_name3.items():
            if item3["backend"] == "faster-whisper":
                self.assertEqual(
                    by_name2[name]["parameters"]["model"], "/models/utility-stt"
                )
                self.assertEqual(item3["parameters"]["model"], "utility-stt")
            else:
                self.assertEqual(by_name2[name], item3, name)


class ImageDigestLocalIdTests(unittest.TestCase):
    def test_local_id_inspect(self):
        captured = []

        def fake_capture(argv, **kwargs):
            captured.append(argv)
            fmt = argv[argv.index("--format") + 1]
            if fmt == "{{json .ID}}":
                return 0, json.dumps("d" * 64)
            return 1, "unused"

        with mock.patch.object(host, "capture", fake_capture):
            self.assertEqual(
                host.image_digests("sha256:" + "d" * 64, {}), ["sha256:" + "d" * 64]
            )
        self.assertIn("{{json .ID}}", captured[0])

    def test_local_id_variants_and_failures(self):
        for output, expected in (
            (json.dumps("sha256:" + "e" * 64), ["sha256:" + "e" * 64]),
            (json.dumps("e" * 64), ["sha256:" + "e" * 64]),
        ):
            with mock.patch.object(host, "capture", lambda *a, _o=output, **k: (0, _o)):
                self.assertEqual(host.image_digests("sha256:" + "e" * 64, {}), expected)
        for output in (json.dumps("ZZ" + "e" * 62), json.dumps(12), "not json"):
            with (
                mock.patch.object(host, "capture", lambda *a, _o=output, **k: (0, _o)),
                self.assertRaises(host.HostError),
            ):
                host.image_digests("sha256:" + "e" * 64, {})
        with mock.patch.object(host, "capture", lambda *a, **k: (1, "")):
            self.assertEqual(host.image_digests("sha256:" + "e" * 64, {}), [])


class LocalaiLifecycleTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.fx = fixture(temporary.name)
        fx_setup, self.store, _, self.runtime = self.fx
        self.fx_setup = fx_setup
        self.assets_dir = Path(temporary.name) / "utility-assets"
        self.setup = self._with_fixture_paths(utility_profile())
        # keep the store in sync: re-stage/publish with the utility service
        self.stage = str(self.runtime.parent / "candidate-stage")
        self.manager = FakeManager(self.runtime)
        patches = ExitStack()
        self.addCleanup(patches.close)
        for patcher in patched(self.fx, self.manager):
            patches.enter_context(patcher)
        self.manager.images.add(svc(self.setup, "utility")["payload"]["image"])
        generation_stage.stage_generation(
            self.setup, self.store, self.stage, execute=True
        )
        generation_store.publish_generation(
            self.setup, self.store, self.stage, execute=True
        )
        self.root = self.runtime / "khazlai" / "example"

    def _with_fixture_paths(self, profile):
        fx_setup = self.fx_setup
        svc(profile, "gateway")["environment_files"] = svc(fx_setup, "gateway")[
            "environment_files"
        ]
        fx_models = {m["id"]: m for m in fx_setup["models"]}
        for model in profile["models"]:
            if model["id"] in fx_models:
                model["files"] = fx_models[model["id"]]["files"]
        for service in profile["services"]:
            if service["component"] in ("llama_cpp", "stable_diffusion_cpp"):
                service["payload"] = svc(fx_setup, service["id"])["payload"]
        assets_dir = self.assets_dir
        for model in profile["models"]:
            if not model["id"].startswith("utility-"):
                continue
            model_dir = assets_dir / model["id"]
            model_dir.mkdir(parents=True, exist_ok=True)
            for entry in model["files"]:
                target = model_dir / Path(entry["path"]).name
                if not target.exists():
                    target.write_bytes(b"fixture asset")
                entry["path"] = str(target)
                entry["sha256"] = hashlib.sha256(target.read_bytes()).hexdigest()
        return profile

    def _gen_id(self):
        return os.readlink(self.root / ".current").split("/")[-1]

    def _container_ids(self):
        return dict(self.manager.containers)

    def test_apply_status_rollback_with_utility(self):
        report = lifecycle.apply_stack(self.setup, self.store, execute=True)
        self.assertEqual(report["status"], "applied", report)
        self.assertEqual(len(report["units"]), 4)
        status = lifecycle.stack_status("example")
        self.assertEqual(status["status"], "observed")
        self.assertEqual(
            {u["id"] for u in status["units"]},
            {"worker", "image-service", "gateway", "utility"},
        )
        # both containers present with unique IDs
        self.assertEqual(len(set(self._container_ids())), 2)
        self.assertIn("khazlai-example.utility", self.manager.containers)

        # utility-only change: bump threads
        changed_setup = self._with_fixture_paths(utility_profile())
        svc(changed_setup, "utility")["settings"]["threads"] = 8
        stage = str(self.runtime.parent / "stage2")
        generation_stage.stage_generation(
            changed_setup, self.store, stage, execute=True
        )
        generation_store.publish_generation(
            changed_setup, self.store, stage, execute=True
        )
        natives = {
            name: self.manager.units[name]["MainPID"]
            for name in (
                "khazlai-example.worker.service",
                "khazlai-example.image-service.service",
            )
        }
        gateway_pid = self.manager.units["khazlai-example.gateway.service"]["MainPID"]
        preview = lifecycle.apply_stack(
            changed_setup, self.store, services=["utility"], execute=False
        )
        self.assertEqual(preview["status"], "planned", preview)
        self.assertEqual(preview["changed_services"], ["utility"])
        report = lifecycle.apply_stack(
            changed_setup, self.store, services=["utility"], execute=True
        )
        self.assertEqual(report["status"], "applied", report)
        # only utility was restarted; gateway/natives untouched
        for name, pid in natives.items():
            self.assertEqual(self.manager.units[name]["MainPID"], pid)
        self.assertEqual(
            self.manager.units["khazlai-example.gateway.service"]["MainPID"],
            gateway_pid,
        )
        # rollback restores the previous generation
        back = lifecycle.rollback_stack("example", execute=True)
        self.assertEqual(back["status"], "rolled_back", back)
        for name, pid in natives.items():
            self.assertEqual(self.manager.units[name]["MainPID"], pid)
        self.assertEqual(
            lifecycle.stop_stack("example", execute=True)["status"], "stopped"
        )
        self.assertEqual(self.manager.containers, {})

    def test_utility_start_failure_recovers(self):
        real = self.manager
        fired = []

        def fail_once(argv, **kwargs):
            if not fired and argv == [
                "systemctl",
                "--user",
                "start",
                "khazlai-example.utility.service",
            ]:
                fired.append(True)
                return 1, "utility start failed"
            return real(argv, **kwargs)

        with mock.patch.object(host, "capture", fail_once):
            report = lifecycle.apply_stack(self.setup, self.store, execute=True)
        self.assertEqual(report["status"], "failed", report)
        status = lifecycle.stack_status("example")
        self.assertFalse(
            any(
                u["id"] == "utility" and u["active_state"] == "active"
                for u in status["units"]
            )
        )

    def test_foreign_utility_container_blocks(self):
        lifecycle.apply_stack(self.setup, self.store, execute=True)
        self.manager.containers["khazlai-example.utility"] = {
            "id": "f" * 64,
            "conmon": 999999,
        }
        self.manager.commands.clear()
        report = lifecycle.stop_stack("example", execute=True)
        self.assertEqual(report["status"], "failed", report)
        self.assertFalse(
            any(
                c[:2] == ["systemctl", "--user"] and c[2] in {"start", "stop", "cancel"}
                for c in self.manager.commands
            )
        )

    def test_native_only_stop_preview_skips_containers(self):
        lifecycle.apply_stack(self.setup, self.store, execute=True)
        self.manager.commands.clear()
        preview = lifecycle.stop_stack("example", services=["worker"], execute=False)
        self.assertEqual(preview["status"], "planned", preview)
        self.assertNotIn("conditional_commands", preview)
        self.assertFalse(any(c[0] == "podman" for c in self.manager.commands))

    def test_duplicate_native_component_rejected(self):
        clone = self._with_fixture_paths(utility_profile())
        extra = json.loads(json.dumps(svc(clone, "worker")))
        extra["id"] = "worker2"
        extra["listen"] = {"host": "127.0.0.1", "port": 19020}
        clone["services"].append(extra)
        clone["routes"].append(
            {
                "name": "chat2",
                "service": "worker2",
                "model": "chat",
                "via": "gateway",
            }
        )
        stage = str(self.runtime.parent / "dup-stage")
        generation_stage.stage_generation(clone, self.store, stage, execute=True)
        generation_store.publish_generation(clone, self.store, stage, execute=True)
        self.manager.commands.clear()
        with self.assertRaisesRegex(ValueError, "standalone trio"):
            lifecycle.apply_stack(clone, self.store)
        self.assertFalse(
            any(
                c[:2] == ["systemctl", "--user"]
                and c[2] in {"start", "stop", "cancel", "daemon-reload"}
                for c in self.manager.commands
            )
        )

    def test_unique_ids_and_exact_writes_and_history(self):
        lifecycle.apply_stack(self.setup, self.store, execute=True)
        ids = {m["id"] for m in self.manager.containers.values()}
        self.assertEqual(len(ids), 2, self.manager.containers)
        others = {
            n: (self.manager.units[n]["MainPID"], self.manager.units[n]["ActiveState"])
            for n in (
                "khazlai-example.worker.service",
                "khazlai-example.image-service.service",
                "khazlai-example.gateway.service",
            )
        }
        changed_setup = self._with_fixture_paths(utility_profile())
        svc(changed_setup, "utility")["settings"]["threads"] = 8
        stage = str(self.runtime.parent / "stage2")
        generation_stage.stage_generation(
            changed_setup, self.store, stage, execute=True
        )
        generation_store.publish_generation(
            changed_setup, self.store, stage, execute=True
        )
        preview = lifecycle.apply_stack(changed_setup, self.store, execute=False)
        self.assertEqual(
            preview["availability_impacts"],
            [{"service": "gateway", "changed_dependencies": ["utility"]}],
        )
        self.manager.commands.clear()
        lifecycle.apply_stack(changed_setup, self.store, execute=True)
        writes = [
            c
            for c in self.manager.commands
            if c[:2] == ["systemctl", "--user"]
            and c[2] in {"start", "stop", "cancel", "daemon-reload"}
        ]
        self.assertEqual(
            writes,
            [
                ["systemctl", "--user", "stop", "khazlai-example.utility.service"],
                ["systemctl", "--user", "daemon-reload"],
                ["systemctl", "--user", "start", "khazlai-example.utility.service"],
            ],
        )
        for name, (pid, state_) in others.items():
            self.assertEqual(self.manager.units[name]["MainPID"], pid)
            self.assertEqual(self.manager.units[name]["ActiveState"], state_)
        # stopping only the utility keeps generation history intact
        selected = os.readlink(self.root / ".current")
        previous = os.readlink(self.root / ".previous")
        lifecycle.stop_stack("example", services=["utility"], execute=True)
        self.assertEqual(lifecycle.stack_status("example")["status"], "observed")
        resumed = lifecycle.apply_stack(
            changed_setup, self.store, services=["utility"], execute=True
        )
        self.assertEqual(resumed["status"], "applied", resumed)
        self.assertEqual(os.readlink(self.root / ".current"), selected)
        self.assertEqual(os.readlink(self.root / ".previous"), previous)
        for name, (pid, state_) in others.items():
            self.assertEqual(self.manager.units[name]["MainPID"], pid)
            self.assertEqual(self.manager.units[name]["ActiveState"], state_)

    def test_failed_utility_update_recovers_to_old(self):
        lifecycle.apply_stack(self.setup, self.store, execute=True)
        old_gen = self._gen_id()
        natives = {
            n: self.manager.units[n]["MainPID"]
            for n in (
                "khazlai-example.worker.service",
                "khazlai-example.image-service.service",
                "khazlai-example.gateway.service",
            )
        }
        changed_setup = self._with_fixture_paths(utility_profile())
        svc(changed_setup, "utility")["settings"]["threads"] = 8
        stage = str(self.runtime.parent / "stage3")
        generation_stage.stage_generation(
            changed_setup, self.store, stage, execute=True
        )
        generation_store.publish_generation(
            changed_setup, self.store, stage, execute=True
        )
        real = self.manager
        fired = []

        def fail_once(argv, **kwargs):
            if not fired and argv == [
                "systemctl",
                "--user",
                "start",
                "khazlai-example.utility.service",
            ]:
                fired.append(True)
                return 1, "utility start failed"
            return real(argv, **kwargs)

        # one-shot start failure -> automatic recovery restores old selection
        with mock.patch.object(host, "capture", fail_once):
            report = lifecycle.apply_stack(
                changed_setup, self.store, services=["utility"], execute=True
            )
        self.assertEqual(report["status"], "failed", report)
        self.assertEqual(self._gen_id(), old_gen)
        self.assertEqual(
            self.manager.units["khazlai-example.utility.service"]["ActiveState"],
            "active",
        )
        for name, pid in natives.items():
            self.assertEqual(self.manager.units[name]["MainPID"], pid)

        # second attempt: store-verify failure during recovery leaves pending
        fired.clear()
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
            lifecycle.apply_stack(
                changed_setup, self.store, services=["utility"], execute=True
            )
        self.assertTrue((self.root / "pending.json").exists())
        self.manager.commands.clear()
        self.assertEqual(lifecycle.recover_stack("example")["status"], "planned")
        report = lifecycle.recover_stack("example", execute=True)
        self.assertEqual(report["status"], "recovered", report)
        self.assertFalse((self.root / "pending.json").exists())
        self.assertEqual(self._gen_id(), old_gen)
        for name, pid in natives.items():
            self.assertEqual(self.manager.units[name]["MainPID"], pid)

    def test_foreign_utility_before_first_apply_fails_closed(self):
        self.manager.containers["khazlai-example.utility"] = {
            "id": "f" * 64,
            "conmon": 1,
        }
        self.manager.commands.clear()
        report = lifecycle.apply_stack(self.setup, self.store, execute=True)
        self.assertEqual(report["status"], "failed", report)
        self.assertFalse(
            any(
                c[:2] == ["systemctl", "--user"]
                and c[2] in {"start", "stop", "cancel", "daemon-reload"}
                for c in self.manager.commands
            )
        )
        self.assertFalse(
            any(
                c[:4] == ["podman", "--remote=false", "container", "rm"]
                for c in self.manager.commands
            )
        )

    def _pending_utility(self):
        """Apply, then leave a pending journal as if interrupted mid-apply."""
        lifecycle.apply_stack(self.setup, self.store, execute=True)
        gen = self._gen_id()
        pending = {
            "kind": "khazlai_pending",
            "schema_version": 1,
            "old": gen,
            "old_previous": None,
            "new": gen,
            "touched": ["utility"],
            "prior_active": ["utility"],
            "new_links": [],
        }
        path = self.root / "pending.json"
        path.write_text(json.dumps(pending))
        path.chmod(0o600)
        return gen

    def test_tampered_utility_dropins_fail_closed(self):
        lifecycle.apply_stack(self.setup, self.store, execute=True)
        dropin = (
            self.runtime
            / "systemd/user"
            / "khazlai-example.utility.service.d/zz-khazlai.conf"
        )
        original = dropin.read_text()
        # unsafe override content -> stop refuses with zero mutations
        dropin.write_text("[Service]\nExecStop=/bin/false\n")
        self.manager.commands.clear()
        self.assertEqual(
            lifecycle.stop_stack("example", execute=True)["status"], "failed"
        )
        self.assertFalse(
            any(
                c[:2] == ["systemctl", "--user"]
                and c[2] in {"start", "stop", "cancel", "daemon-reload"}
                for c in self.manager.commands
            )
        )
        dropin.write_text(original)
        # foreign raw quadlet drop-in on the utility unit -> recovery fails
        self._pending_utility()
        control = lifecycle.recover_stack("example")
        self.assertEqual(control["status"], "planned", control)
        foreign_dir = (
            self.runtime / "containers/systemd" / "khazlai-example.utility.container.d"
        )
        foreign_dir.mkdir(parents=True)
        (foreign_dir / "50-foreign.conf").write_text(
            "[Container]\nEnvironment=UNMANAGED=1\n"
        )
        self.manager.commands.clear()
        report = lifecycle.recover_stack("example", execute=True)
        self.assertEqual(report["status"], "failed", report)
        self.assertFalse(
            any(
                c[:2] == ["systemctl", "--user"]
                and c[2] in {"start", "stop", "cancel", "daemon-reload"}
                for c in self.manager.commands
            )
        )
        self.assertTrue((self.root / "pending.json").exists())

    def test_residual_utility_cleanup_by_own_id(self):
        lifecycle.apply_stack(self.setup, self.store, execute=True)
        utility_container = self.manager.containers["khazlai-example.utility"]["id"]
        gateway_container = self.manager.containers["khazlai-example.gateway"]["id"]

        real_stop = self.manager._stop

        def retain_container(name, **kwargs):
            rc = real_stop(name, **kwargs)
            if name == "khazlai-example.utility.service":
                meta = {
                    "id": utility_container,
                    "conmon": int(self.manager.units[name].get("MainPID") or "0"),
                }
                self.manager.containers["khazlai-example.utility"] = meta
            return rc

        with mock.patch.object(self.manager, "_stop", retain_container):
            report = lifecycle.stop_stack("example", services=["utility"], execute=True)
        self.assertEqual(report["status"], "stopped", report)
        # only the utility's verified container ID was removed
        rm_ids = [
            c[-1]
            for c in self.manager.commands
            if c[:4] == ["podman", "--remote=false", "container", "rm"]
        ]
        self.assertEqual(rm_ids, [utility_container])
        self.assertNotIn(gateway_container, rm_ids)
        self.assertIn("khazlai-example.gateway", self.manager.containers)
        self.assertEqual(
            self.manager.units["khazlai-example.gateway.service"]["ActiveState"],
            "active",
        )

    def test_uncached_image_and_bad_asset_fail_closed(self):
        # remove the utility image from the fake cache
        image = svc(self.setup, "utility")["payload"]["image"]
        self.manager.images.discard(image)
        self.manager.commands.clear()
        report = lifecycle.preflight(self.setup, self.store)
        self.assertEqual(report["status"], "failed", report)
        self.assertTrue(any("not cached" in e["message"] for e in report["errors"]))
        self.assertFalse(
            any(
                c[:2] == ["systemctl", "--user"]
                and c[2] in {"start", "stop", "cancel", "daemon-reload"}
                for c in self.manager.commands
            )
        )
        self.manager.images.add(image)
        # wrong asset digest
        bad = self._with_fixture_paths(utility_profile())
        bad_entry = next(
            e for m in bad["models"] if m["id"] == "utility-chat" for e in m["files"]
        )
        bad_entry["sha256"] = "0" * 64
        self.assertEqual(lifecycle.preflight(bad, self.store)["status"], "failed")
        # local ID whose inspected .Id does not match the pin
        local = self._with_fixture_paths(utility_profile())
        local_ref = "sha256:" + "e" * 64
        svc(local, "utility")["payload"]["image"] = local_ref
        with mock.patch.object(
            host,
            "capture",
            lambda argv, **kw: (
                (0, json.dumps("f" * 64))
                if "{{json .ID}}" in argv
                else self.manager(argv, **kw)
            ),
        ):
            stage = str(self.runtime.parent / "local-stage")
            generation_stage.stage_generation(local, self.store, stage, execute=True)
            generation_store.publish_generation(local, self.store, stage, execute=True)
            report = lifecycle.preflight(local, self.store)
        self.assertEqual(report["status"], "failed", report)

    def test_rollback_restores_v1_renderer_flag(self):
        # stage/publish/apply under localai renderer v1 (keeps --disable-webui)
        v1_stage = str(self.runtime.parent / "v1-stage")
        with mock.patch.dict(generation.RENDERER_VERSIONS, {"localai": 1}):
            generation_stage.stage_generation(
                self.setup, self.store, v1_stage, execute=True
            )
            generation_store.publish_generation(
                self.setup, self.store, v1_stage, execute=True
            )
            applied = lifecycle.apply_stack(self.setup, self.store, execute=True)
        self.assertEqual(applied["status"], "applied", applied)
        v1_gen = applied["generation_id"]
        record = json.loads(
            (self.root / "generations" / v1_gen / "record.json").read_text()
        )
        self.assertEqual(record["schema_version"], 2)
        self.assertEqual(record["renderer_versions"]["localai"], 1)
        unit_text_v1 = (
            self.root / "generations" / v1_gen / "khazlai-example.utility.container"
        ).read_text()
        self.assertIn('"--disable-webui"', unit_text_v1)

        # apply the same setup under the new default (v2)
        natives = {
            n: self.manager.units[n]["MainPID"]
            for n in (
                "khazlai-example.worker.service",
                "khazlai-example.image-service.service",
                "khazlai-example.gateway.service",
            )
        }
        stage = str(self.runtime.parent / "v2-stage")
        generation_stage.stage_generation(self.setup, self.store, stage, execute=True)
        generation_store.publish_generation(self.setup, self.store, stage, execute=True)
        preview = lifecycle.apply_stack(self.setup, self.store, execute=False)
        self.assertEqual(preview["changed_services"], ["utility"], preview)
        applied = lifecycle.apply_stack(self.setup, self.store, execute=True)
        self.assertEqual(applied["status"], "applied", applied)
        self.assertNotEqual(applied["generation_id"], v1_gen)
        record = json.loads(
            (
                self.root / "generations" / applied["generation_id"] / "record.json"
            ).read_text()
        )
        self.assertEqual(record["renderer_versions"]["localai"], 3)
        for name, pid in natives.items():
            self.assertEqual(self.manager.units[name]["MainPID"], pid)

        # rollback regenerates the v1 record's bytes via its recorded map
        back = lifecycle.rollback_stack("example", execute=True)
        self.assertEqual(back["status"], "rolled_back", back)
        self.assertEqual(back["generation_id"], v1_gen)
        self.assertEqual(lifecycle.stack_status("example")["status"], "observed")
        self.assertEqual(
            lifecycle.stop_stack("example", execute=True)["status"], "stopped"
        )
        self.assertEqual(self.manager.containers, {})

    def test_rollback_restores_v2_absolute_stt(self):
        v2_stage = str(self.runtime.parent / "v2-renderer-stage")
        with mock.patch.dict(generation.RENDERER_VERSIONS, {"localai": 2}):
            generation_stage.stage_generation(
                self.setup, self.store, v2_stage, execute=True
            )
            generation_store.publish_generation(
                self.setup, self.store, v2_stage, execute=True
            )
            applied = lifecycle.apply_stack(self.setup, self.store, execute=True)
        self.assertEqual(applied["status"], "applied", applied)
        v2_gen = applied["generation_id"]
        record = json.loads(
            (self.root / "generations" / v2_gen / "record.json").read_text()
        )
        self.assertEqual(record["renderer_versions"]["localai"], 2)
        natives = {
            n: self.manager.units[n]["MainPID"]
            for n in (
                "khazlai-example.worker.service",
                "khazlai-example.image-service.service",
                "khazlai-example.gateway.service",
            )
        }
        stage = str(self.runtime.parent / "v3-stage")
        generation_stage.stage_generation(self.setup, self.store, stage, execute=True)
        generation_store.publish_generation(self.setup, self.store, stage, execute=True)
        preview = lifecycle.apply_stack(self.setup, self.store, execute=False)
        self.assertEqual(preview["changed_services"], ["utility"], preview)
        applied = lifecycle.apply_stack(self.setup, self.store, execute=True)
        self.assertEqual(applied["status"], "applied", applied)
        record = json.loads(
            (
                self.root / "generations" / applied["generation_id"] / "record.json"
            ).read_text()
        )
        self.assertEqual(record["renderer_versions"]["localai"], 3)
        for name, pid in natives.items():
            self.assertEqual(self.manager.units[name]["MainPID"], pid)
        back = lifecycle.rollback_stack("example", execute=True)
        self.assertEqual(back["status"], "rolled_back", back)
        self.assertEqual(back["generation_id"], v2_gen)
        # rolled-back record regenerates v2 bytes incl. absolute STT model
        self.assertEqual(lifecycle.stack_status("example")["status"], "observed")
        self.assertEqual(
            lifecycle.stop_stack("example", execute=True)["status"], "stopped"
        )
        self.assertEqual(self.manager.containers, {})


class QuadletOfflineParseTests(unittest.TestCase):
    """Real packaged quadlet binary parses generated units offline."""

    def test_utility_quadlet_parses_with_space_paths(self):
        binary = "/usr/libexec/podman/quadlet"
        if not os.path.isfile(binary):
            self.skipTest("packaged quadlet not installed")
        report = report_for(utility_profile())
        utility = service_of(report, "utility")
        unit = content_of(report, utility["definition"])
        with tempfile.TemporaryDirectory() as tmp:
            unit_dir = Path(tmp) / "units"
            home = Path(tmp) / "home with space"
            unit_dir.mkdir()
            home.mkdir()
            container = unit_dir / "khazlai-example.utility.container"
            # inject a mount source containing a space
            spaced = unit.replace("/models-src/chat", str(home / "models src" / "chat"))
            (home / "models src" / "chat").mkdir(parents=True)
            container.write_text(spaced)
            result = subprocess.run(
                [binary, "-dryrun", "-user"],
                check=False,
                capture_output=True,
                text=True,
                env={
                    "QUADLET_UNIT_DIRS": str(unit_dir),
                    "HOME": str(home),
                    "PATH": "/usr/bin:/bin",
                },
                timeout=30,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("---khazlai-example.utility.service---", result.stdout)
            text = result.stdout
            self.assertIn("--entrypoint=/usr/bin/env", text)
            self.assertIn("--user %U:%G", text)
            self.assertIn("-i PATH=/usr/bin:/bin", text)
            self.assertIn("\\x20", text)  # space paths escaped
            self.assertIn("ExecStop=", text)  # default present; override clears
            self.assertIn("ExecStopPost=", text)
            from khazlai_ctl.unit_text import BIFROST_SERVICE_OVERRIDE

            self.assertIn("ExecStop=\n", BIFROST_SERVICE_OVERRIDE)
            self.assertIn("ExecStopPost=\n", BIFROST_SERVICE_OVERRIDE)
            self.assertIn("KillMode=control-group\n", BIFROST_SERVICE_OVERRIDE)
