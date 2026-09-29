import copy
import hashlib
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from test_generation import expect_invalid, pure_generate, setup_profile
from test_lifecycle import FakeManager, patched
from test_stack_changes import svc

from khazlai_ctl import (
    cache_observation,
    generation,
    generation_stage,
    generation_store,
    lifecycle,
)

VALKEY_SETTINGS = {
    "storage": {"mode": "ephemeral"},
    "maxmemory_mib": 64,
    "memory_max_mib": 256,
    "eviction_policy": "allkeys-lru",
    "scratch_size_mib": 16,
    "search_module": "/usr/lib/valkey/libsearch.so",
}
VALKEY_IMAGE = "registry.example.invalid/valkey@sha256:" + "2" * 64
STORE = "/srv/khazlai-store"


def direct_cache():
    return {
        "mode": "direct",
        "service": "cache",
        "ttl_seconds": 60,
        "conversation_history_threshold": 5,
        "epoch": "fixture",
    }


def cache_profile(cache_settings=None, policy=None):
    """Trio fixture plus an ephemeral Valkey service and gateway policy."""
    profile = setup_profile()
    profile["services"].append(
        {
            "id": "cache",
            "component": "valkey",
            "listen": {"host": "127.0.0.1", "port": 19006},
            "device": "cpu",
            "models": [],
            "depends_on": [],
            "environment_files": [],
            "payload": {"image": VALKEY_IMAGE},
            "admission": {"required": False},
            "settings": VALKEY_SETTINGS if cache_settings is None else cache_settings,
        }
    )
    gateway = svc(profile, "gateway")
    gateway["depends_on"].append("cache")
    gateway["environment_files"] = []
    if policy is not None:
        gateway["settings"] = {"file_only_startup": True, "response_cache": policy}
    else:
        gateway["settings"] = {}
    return profile


def semantic_cache():
    return {
        "mode": "semantic",
        "service": "cache",
        "ttl_seconds": 60,
        "conversation_history_threshold": 5,
        "epoch": "fixture",
        "embedding_service": "utility",
        "embedding_model": "utility-embed",
        "dimension": 768,
        "threshold": 0.9,
    }


def semantic_profile(cache_settings=None):
    from test_localai import utility_profile

    profile = utility_profile()
    profile["services"].append(
        {
            "id": "cache",
            "component": "valkey",
            "listen": {"host": "127.0.0.1", "port": 19006},
            "device": "cpu",
            "models": [],
            "depends_on": [],
            "environment_files": [],
            "payload": {"image": VALKEY_IMAGE},
            "admission": {"required": False},
            "settings": VALKEY_SETTINGS if cache_settings is None else cache_settings,
        }
    )
    gateway = svc(profile, "gateway")
    gateway["depends_on"].append("cache")
    gateway["environment_files"] = []
    gateway["settings"] = {
        "file_only_startup": True,
        "response_cache": semantic_cache(),
    }
    # route the embedding model through the gateway
    route = next(r for r in profile["routes"] if r["model"] == "utility-embed")
    route["via"] = "gateway"
    return profile


class CacheSchemaTests(unittest.TestCase):
    def _settings(self):
        return copy.deepcopy(VALKEY_SETTINGS)

    def test_complete_settings_accepted(self):
        report = pure_generate(cache_profile())
        self.assertEqual(report["status"], "generated_unverified", report)

    def test_persistent_storage_rejected(self):
        s = self._settings()
        s["storage"] = {"mode": "persistent"}
        expect_invalid(cache_profile(s, direct_cache()))

    def test_unknown_valkey_key_rejected(self):
        s = self._settings()
        s["extra"] = True
        expect_invalid(cache_profile(s, direct_cache()))

    def test_bool_budget_rejected(self):
        s = self._settings()
        s["maxmemory_mib"] = True
        expect_invalid(cache_profile(s, direct_cache()))

    def test_undersized_memory_max_rejected(self):
        s = self._settings()
        s["memory_max_mib"] = 80  # 64+16 == 80, must strictly exceed
        expect_invalid(cache_profile(s, direct_cache()))

    def test_bad_eviction_rejected(self):
        s = self._settings()
        s["eviction_policy"] = "volatile-lru"
        expect_invalid(cache_profile(s, direct_cache()))

    def test_unsafe_module_paths_rejected(self):
        for bad in (
            "libsearch.so",
            "/opt/../libsearch.so",
            "/opt//libsearch.so",
            "/opt/libsearch.txt",
            "/opt/lib search.so",
            "/opt/lib%2eso",
        ):
            s = self._settings()
            s["search_module"] = bad
            with self.subTest(bad=bad):
                expect_invalid(cache_profile(s, direct_cache()))

    def test_relative_module_no_absolute_rejected(self):
        s = self._settings()
        s["search_module"] = "usr/lib/valkey/libsearch.so"
        expect_invalid(cache_profile(s, direct_cache()))

    def test_empty_valkey_settings_blocked_not_invalid(self):
        report = pure_generate(cache_profile({}, direct_cache()))
        # {} normalizes to incomplete; schema must not reject it at parse,
        # generation reports the blocker
        self.assertIn(report["status"], ("blocked", "generated_unverified"))
        if report["status"] == "generated_unverified":
            self.fail("empty valkey settings must be an unsupported blocker")

    def test_valkey_envfiles_unsupported(self):
        profile = cache_profile(policy=direct_cache())
        svc(profile, "cache")["environment_files"] = ["/tmp/x.env"]
        report = pure_generate(profile)
        self.assertEqual(report["status"], "blocked")

    def test_response_cache_unknown_mode_rejected(self):
        policy = direct_cache()
        policy["mode"] = "fuzzy"
        expect_invalid(cache_profile(policy=policy))

    def test_response_cache_extra_key_rejected(self):
        policy = direct_cache()
        policy["extra"] = 1
        expect_invalid(cache_profile(policy=policy))

    def test_direct_missing_ttl_rejected(self):
        policy = direct_cache()
        del policy["ttl_seconds"]
        expect_invalid(cache_profile(policy=policy))

    def test_semantic_dimension_one_rejected(self):
        policy = semantic_cache()
        policy["dimension"] = 1
        expect_invalid(semantic_profile_with(policy))

    def test_semantic_threshold_nan_inf_zero_rejected(self):
        for bad in (float("nan"), float("inf"), 0, -0.1, 2, "0.9", True):
            with self.subTest(bad=bad):
                p = semantic_cache()
                p["threshold"] = bad
                expect_invalid(semantic_profile_with(p))

    def test_missing_cache_service_rejected(self):
        profile = setup_profile()
        svc(profile, "gateway")["settings"] = {
            "file_only_startup": True,
            "response_cache": direct_cache(),
        }
        svc(profile, "gateway")["depends_on"].append("cache")
        expect_invalid(profile)

    def test_non_cache_service_rejected(self):
        profile = setup_profile()
        policy = direct_cache()
        policy["service"] = "worker"
        svc(profile, "gateway")["settings"] = {
            "file_only_startup": True,
            "response_cache": policy,
        }
        svc(profile, "gateway")["depends_on"].append("worker")
        expect_invalid(profile)

    def test_cache_not_gateway_dependency_rejected(self):
        profile = cache_profile()
        svc(profile, "gateway")["depends_on"].remove("cache")
        expect_invalid(profile)

    def test_gateway_envfiles_rejected(self):
        profile = cache_profile(policy=direct_cache())
        svc(profile, "gateway")["environment_files"] = ["/tmp/gw.env"]
        expect_invalid(profile)

    def test_off_mode_still_rejects_envfiles_and_unset_file_only(self):
        for mutate in (
            lambda p: svc(p, "gateway")["environment_files"].append("/tmp/g.env"),
            lambda p: svc(p, "gateway")["settings"].update(file_only_startup=False),
        ):
            with self.subTest(mutate=mutate):
                profile = cache_profile(policy={"mode": "off"})
                mutate(profile)
                expect_invalid(profile)

    def test_legacy_empty_settings_with_envfiles_still_accepted(self):
        profile = cache_profile()
        svc(profile, "gateway")["environment_files"] = ["/tmp/gw.env"]
        svc(profile, "gateway")["settings"] = {}
        report = pure_generate(profile)
        self.assertEqual(report["status"], "generated_unverified", report)

    def test_file_only_startup_false_rejected(self):
        profile = cache_profile(policy=direct_cache())
        svc(profile, "gateway")["settings"]["file_only_startup"] = False
        expect_invalid(profile)

    def test_semantic_missing_embedding_service(self):
        p = semantic_cache()
        p["embedding_service"] = "nope"
        expect_invalid(semantic_profile_with(p))

    def test_semantic_wrong_kind_rejected(self):
        p = semantic_cache()
        p["embedding_model"] = "utility-chat"
        expect_invalid(semantic_profile_with(p))

    def test_semantic_unrouted_model_rejected(self):
        profile = semantic_profile()
        # remove gateway route for utility-embed -> keep direct
        for r in profile["routes"]:
            if r["model"] == "utility-embed":
                r["via"] = "direct"
        expect_invalid(profile)


def semantic_profile_with(policy):
    profile = semantic_profile()
    svc(profile, "gateway")["settings"]["response_cache"] = policy
    return profile


def gateway_config(report):
    entry = next(s for s in report["services"] if s["component"] == "bifrost")
    content = next(
        f["content"] for f in report["files"] if f["path"] == entry["config"]
    )
    return json.loads(content)


def valkey_entry(report):
    return next(s for s in report["services"] if s["component"] == "valkey")


def valkey_files(report):
    return {f["path"]: f["content"] for f in report["files"]}


class CacheGenerationTests(unittest.TestCase):
    def test_renderer_versions(self):
        report = pure_generate(cache_profile(policy=direct_cache()))
        self.assertEqual(report["renderer_versions"]["bifrost"], 5)
        self.assertEqual(report["renderer_versions"]["valkey"], 2)

    def test_old_bifrost_with_cache_blocked(self):
        profile = cache_profile(policy=direct_cache())
        report = pure_generate(
            profile,
            renderer_versions={
                "generation": 1,
                "bifrost": 3,
                "llama_cpp": 1,
                "stable_diffusion_cpp": 1,
                "valkey": 1,
            },
        )
        self.assertEqual(report["status"], "blocked")
        self.assertTrue(any("renderer 4" in b for b in report["blockers"]), report)

    def test_old_bifrost_without_cache_still_works(self):
        report = pure_generate(
            cache_profile(),
            renderer_versions={
                "generation": 1,
                "bifrost": 3,
                "llama_cpp": 1,
                "stable_diffusion_cpp": 1,
                "valkey": 1,
            },
        )
        self.assertEqual(report["status"], "generated_unverified", report)
        config = gateway_config(report)
        self.assertNotIn("plugins", config)
        self.assertNotIn("vector_store", config)

    def test_direct_fields(self):
        report = pure_generate(cache_profile(policy=direct_cache()))
        config = gateway_config(report)
        self.assertTrue(config["vector_store"]["enabled"])
        self.assertEqual(config["vector_store"]["type"], "redis")
        self.assertEqual(config["vector_store"]["config"]["addr"], "127.0.0.1:19006")
        plugin = config["plugins"][0]
        self.assertEqual(plugin["name"], "semantic_cache")
        self.assertTrue(plugin["enabled"])
        pc = plugin["config"]
        self.assertEqual(pc["provider"], "")
        self.assertEqual(pc["dimension"], 1)
        self.assertEqual(pc["ttl"], "60s")
        self.assertEqual(pc["conversation_history_threshold"], 5)
        self.assertTrue(pc["cache_by_model"])
        self.assertTrue(pc["cache_by_provider"])
        self.assertFalse(pc["exclude_system_prompt"])
        self.assertTrue(pc["vector_store_namespace"].startswith("khazlai_"))
        self.assertEqual(pc["vector_store_namespace"], pc["default_cache_key"])

    def test_off_explicit_disables(self):
        profile = cache_profile(policy={"mode": "off"})
        report = pure_generate(profile)
        config = gateway_config(report)
        self.assertEqual(config["plugins"], [])
        self.assertNotIn("vector_store", config)
        entry = next(s for s in report["services"] if s["component"] == "bifrost")
        self.assertEqual(entry["cache_contract"]["mode"], "off")

    def test_semantic_fields(self):
        report = pure_generate(semantic_profile())
        config = gateway_config(report)
        pc = config["plugins"][0]["config"]
        self.assertEqual(pc["provider"], "khazlai-utility")
        self.assertEqual(pc["embedding_model"], "utility-embed-api")
        self.assertEqual(pc["dimension"], 768)
        self.assertEqual(pc["threshold"], 0.9)

    def test_valkey_conf_document(self):
        report = pure_generate(cache_profile(policy=direct_cache()))
        entry = valkey_entry(report)
        content = valkey_files(report)[entry["config"]]
        self.assertTrue(content.startswith("bind 127.0.0.1\n"))
        self.assertIn("port 19006\n", content)
        self.assertIn("protected-mode yes\n", content)
        self.assertIn('save ""\n', content)
        self.assertIn("appendonly no\n", content)
        self.assertIn("dir /data\n", content)
        self.assertIn("maxmemory 67108864\n", content)
        self.assertIn("maxmemory-policy allkeys-lru\n", content)
        self.assertIn("daemonize no\n", content)
        self.assertIn('logfile ""\n', content)
        self.assertIn("pidfile /data/valkey.pid\n", content)
        self.assertIn("loadmodule /usr/lib/valkey/libsearch.so\n", content)
        self.assertTrue(content.endswith("\n"))

    def test_valkey_unit_text(self):
        report = pure_generate(cache_profile(policy=direct_cache()))
        entry = valkey_entry(report)
        unit = valkey_files(report)[entry["definition"]]
        self.assertIn("ReadOnly=true\n", unit)
        self.assertIn("ReadOnlyTmpfs=false\n", unit)
        self.assertIn("UserNS=keep-id\n", unit)
        self.assertIn("User=%U\n", unit)
        self.assertIn("Group=%G\n", unit)
        self.assertIn("WorkingDir=/data\n", unit)
        self.assertIn("PodmanArgs=--memory=256m\n", unit)
        self.assertIn("PodmanArgs=--memory-swap=256m\n", unit)
        self.assertIn("Entrypoint=/usr/bin/env\n", unit)
        self.assertIn('"valkey-server"', unit)
        self.assertIn("/etc/khazlai/valkey.conf", unit)
        self.assertIn("Tmpfs=/data:rw,nodev,nosuid,noexec,size=16m,mode=1777", unit)
        self.assertNotIn("EnvironmentFile", unit)
        self.assertEqual(
            entry["argv"],
            [
                "-i",
                "PATH=/usr/local/bin:/usr/bin:/bin",
                "valkey-server",
                "/etc/khazlai/valkey.conf",
            ],
        )

    def test_namespace_invariant_under_input_ordering(self):
        profile = semantic_profile()
        a = pure_generate(profile)
        shuffled = copy.deepcopy(profile)
        for key in ("services", "models", "routes", "devices"):
            shuffled[key].reverse()
        for model in shuffled["models"]:
            model["files"].reverse()
        for service in shuffled["services"]:
            service["models"].reverse()
            service["depends_on"].reverse()
        b = pure_generate(shuffled)
        self.assertEqual(
            gateway_config(a)["plugins"][0]["config"]["vector_store_namespace"],
            gateway_config(b)["plugins"][0]["config"]["vector_store_namespace"],
        )

    def test_namespace_invalidates_serving_inputs(self):
        base = semantic_profile()
        expected = gateway_config(pure_generate(base))["plugins"][0]["config"][
            "vector_store_namespace"
        ]
        for change in (
            "weights",
            "manifest",
            "native-tuning",
            "utility-tuning",
            "gateway-image",
            "dimension",
            "threshold",
        ):
            with self.subTest(change=change):
                candidate = copy.deepcopy(base)
                worker = svc(candidate, "worker")
                gateway = svc(candidate, "gateway")
                policy = gateway["settings"]["response_cache"]
                if change == "weights":
                    candidate["models"][0]["files"][0]["sha256"] = "9" * 64
                elif change == "manifest":
                    worker["payload"]["artifact_manifest_sha256"] = "8" * 64
                elif change == "native-tuning":
                    worker["settings"]["models"]["chat"]["context_size"] = 8192
                elif change == "utility-tuning":
                    svc(candidate, "utility")["settings"]["threads"] = 3
                elif change == "gateway-image":
                    gateway["payload"]["image"] = (
                        "registry.example.invalid/bifrost@sha256:" + "7" * 64
                    )
                elif change == "dimension":
                    policy["dimension"] = 384
                else:
                    policy["threshold"] = 0.95
                actual = gateway_config(pure_generate(candidate))["plugins"][0][
                    "config"
                ]["vector_store_namespace"]
                self.assertNotEqual(expected, actual)

    def test_namespace_changes_on_policy_epoch_and_ttl(self):
        base = cache_profile(policy=direct_cache())
        ref = gateway_config(pure_generate(base))["plugins"][0]["config"][
            "vector_store_namespace"
        ]
        for mutate in (
            lambda p: p.update(epoch="v2"),
            lambda p: p.update(ttl_seconds=61),
            lambda p: p.update(conversation_history_threshold=6),
        ):
            policy = direct_cache()
            mutate(policy)
            report = pure_generate(cache_profile(policy=policy))
            ns = gateway_config(report)["plugins"][0]["config"][
                "vector_store_namespace"
            ]
            self.assertNotEqual(ref, ns)

    def test_valkey_renderer_v1_freezes_and_v2_fixes_tmpfs(self):
        profile = cache_profile(policy=direct_cache())
        components = {svc_["component"] for svc_ in profile["services"]}
        v1map = {
            "generation": 1,
            **{c: 1 if c != "bifrost" else 4 for c in components},
        }
        v1map["valkey"] = 1
        v1 = generation.generate_stack(
            profile, "/srv/khazlai-store", renderer_versions=v1map
        )
        svc1 = next(s for s in v1["services"] if s["component"] == "valkey")
        f1 = {f["path"]: f["content"] for f in v1["files"]}
        self.assertEqual(
            svc1["revision"],
            "d18b7a0f60bfd99580d3e365d3d792e117e066c2988794127e0d3a64371812b9",
        )
        self.assertEqual(
            hashlib.sha256(f1[svc1["definition"]].encode()).hexdigest(),
            "ff8c743b34f51fb3cc8f11f461f566a83b71f1f0e14b89aafb6b417762870533",
        )
        self.assertIn("uid=%U", f1[svc1["definition"]])

        v2 = generation.generate_stack(
            profile, "/srv/khazlai-store", renderer_versions=dict(v1map, valkey=2)
        )
        self.assertEqual(v2["renderer_versions"]["valkey"], 2)
        self.assertEqual(v2["renderer_versions"]["bifrost"], 4)
        unit2 = valkey_files(v2)[valkey_entry(v2)["definition"]]
        self.assertNotIn("uid=%U", unit2)
        self.assertNotIn("gid=%G", unit2)
        self.assertIn("mode=1777", unit2)

        # renderer selection feeds the cache namespace, so cache and
        # gateway revisions change; native revisions stay frozen
        r1 = {s["id"]: s["revision"] for s in v1["services"]}
        r2 = {s["id"]: s["revision"] for s in v2["services"]}
        self.assertNotEqual(r1["cache"], r2["cache"])
        self.assertNotEqual(r1["gateway"], r2["gateway"])
        for sid in ("worker", "image-service"):
            self.assertEqual(r1[sid], r2[sid], sid)
        gw1 = next(s for s in v1["services"] if s["component"] == "bifrost")
        gw2 = next(s for s in v2["services"] if s["component"] == "bifrost")
        self.assertNotEqual(
            gw1["cache_contract"]["namespace"],
            gw2["cache_contract"]["namespace"],
        )

    def test_namespace_changes_on_image(self):
        profile = cache_profile(policy=direct_cache())
        svc(profile, "cache")["payload"]["image"] = (
            "registry.example.invalid/valkey@sha256:" + "3" * 64
        )
        report = pure_generate(profile)
        ns = gateway_config(report)["plugins"][0]["config"]["vector_store_namespace"]
        self.assertNotEqual(
            ns,
            gateway_config(pure_generate(cache_profile(policy=direct_cache())))[
                "plugins"
            ][0]["config"]["vector_store_namespace"],
        )

    def test_cache_off_does_not_couple_unrelated_worker_revision(self):
        off = pure_generate(cache_profile(policy={"mode": "off"}))
        none = pure_generate(cache_profile())
        worker_off = next(s for s in off["services"] if s["id"] == "worker")
        worker_none = next(s for s in none["services"] if s["id"] == "worker")
        self.assertEqual(worker_off["revision"], worker_none["revision"])

    def test_bifrost_v4_off_shape_frozen_and_v5_omits_vector_store(self):
        profile = cache_profile(policy={"mode": "off"})
        components = {svc_["component"] for svc_ in profile["services"]}
        v4map = {
            "generation": 1,
            **{c: 1 if c != "bifrost" else 4 for c in components},
        }
        v4map["valkey"] = 2
        v4 = generation.generate_stack(
            profile, "/srv/khazlai-store", renderer_versions=v4map
        )
        gw4 = next(s for s in v4["services"] if s["component"] == "bifrost")
        f4 = {f["path"]: f["content"] for f in v4["files"]}
        cfg4 = json.loads(f4[gw4["config"]])
        # historical v4 emits the bad shape: vector_store.enabled=false
        self.assertEqual(
            gw4["revision"],
            "7f8e130860e5e2e1c67ce3d6bde3b061d5cf434fb44d3a0ab07a5407f4cea4ca",
        )
        self.assertEqual(
            hashlib.sha256(f4[gw4["config"]].encode()).hexdigest(),
            "e6e4d29ce3081f238a18b3b6a3d485b70833d76bca1d89cb9a53841e418b4f4c",
        )
        self.assertEqual(cfg4["vector_store"], {"enabled": False})
        self.assertEqual(cfg4["plugins"], [])

        # current v5: explicit off policy and implicit {} both omit
        # vector_store entirely while keeping plugins=[]
        for candidate in (
            cache_profile(policy={"mode": "off"}),
            cache_profile(),
        ):
            v5 = pure_generate(candidate)
            cfg5 = gateway_config(v5)
            self.assertNotIn("vector_store", cfg5)
            self.assertEqual(cfg5["plugins"], [])

        # v4->v5 off: only gateway revision changes
        r4 = {s["id"]: s["revision"] for s in v4["services"]}
        v5 = pure_generate(profile)
        r5 = {s["id"]: s["revision"] for s in v5["services"]}
        self.assertNotEqual(r4["gateway"], r5["gateway"])
        for sid in ("worker", "image-service", "cache"):
            self.assertEqual(r4[sid], r5[sid], sid)

    def test_worker_change_with_mode_off_keeps_gateway_revision(self):
        off = cache_profile(policy={"mode": "off"})
        ref = next(s for s in pure_generate(off)["services"] if s["id"] == "gateway")[
            "revision"
        ]
        mutated = copy.deepcopy(off)
        svc(mutated, "worker")["settings"]["models"]["chat"]["context_size"] = 8192
        new = next(
            s for s in pure_generate(mutated)["services"] if s["id"] == "gateway"
        )["revision"]
        self.assertEqual(ref, new)

    def test_stage_publish_verify_nested_layout(self):
        with tempfile.TemporaryDirectory() as tmp:
            profile = cache_profile(policy=direct_cache())
            store = str(Path(tmp) / "store")
            stage = str(Path(tmp) / "stage")
            generation_stage.stage_generation(profile, store, stage, execute=True)
            report = generation_store.publish_generation(
                profile, store, stage, execute=True
            )
            self.assertEqual(report["status"], "published_configuration")
            entry = valkey_entry(generation.generate_stack(profile, store))
            self.assertTrue(Path(entry["definition"] + ".template").is_file())
            self.assertTrue(Path(entry["config"]).is_file())
            verify = generation_store.verify_store(profile, store)
            self.assertEqual(verify["status"], "store_verified")


class CacheFakeManager(FakeManager):
    def __init__(self, runtime):
        super().__init__(runtime)
        self.exec_replies = {}
        self.exec_fail = None
        self.fail_start = set()
        self.exec_calls = []
        self.capture_kwargs = []
        self.exec_hook = None
        self.exec_raw = None

    def __call__(self, argv, *, timeout=30.0, output_limit=65536, env=None):
        self.capture_kwargs.append(
            {"timeout": timeout, "output_limit": output_limit, "env": env}
        )
        return super().__call__(
            argv, timeout=timeout, output_limit=output_limit, env=env
        )

    def _podman(self, argv):
        if argv[:3] == ["podman", "--remote=false", "exec"]:
            self.exec_calls.append(argv)
            if not any(m["id"] == argv[3] for m in self.containers.values()):
                return 125, "no container with ID"
            if self.exec_fail is not None:
                return 1, self.exec_fail
            key = " ".join(argv[6:])
            result = (
                self.exec_raw
                if self.exec_raw is not None
                else (0, json.dumps(self.exec_replies.get(key, {})))
            )
            if self.exec_hook is not None:
                self.exec_hook(argv)
            return result
        return super()._podman(argv)

    def _start(self, name):
        if name in self.fail_start:
            return 1, "injected cache start failure"
        return super()._start(name)


class CacheLifecycleTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        tmp = Path(self.tmp.name)
        self.runtime = tmp / "run"
        self.runtime.mkdir(mode=0o700)
        self.profile = cache_profile(policy=direct_cache())
        models_dir = tmp / "models"
        models_dir.mkdir()
        for model in self.profile["models"]:
            for entry in model["files"]:
                rel = Path(entry["path"]).name
                target = models_dir / rel
                target.write_bytes(f"weights:{entry['path']}".encode())
                entry["path"] = str(target)
                entry["sha256"] = hashlib.sha256(target.read_bytes()).hexdigest()
        binaries = tmp / "bin"
        binaries.mkdir()
        for service in self.profile["services"]:
            if service["component"] in ("bifrost", "valkey"):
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
        self.store = str(tmp / "store")
        self.stage = str(tmp / "stage")
        generation_stage.stage_generation(
            self.profile, self.store, self.stage, execute=True
        )
        generation_store.publish_generation(
            self.profile, self.store, self.stage, execute=True
        )
        self.manager = CacheFakeManager(self.runtime)
        for service in self.profile["services"]:
            if service["component"] in ("bifrost", "valkey"):
                self.manager.images.add(service["payload"]["image"])
        self.patches = patched(
            (
                self.profile,
                self.store,
                self.stage,
                self.runtime,
            ),
            self.manager,
        )
        for patch in self.patches:
            patch.start()
            self.addCleanup(patch.stop)

    def _config_reply(self):
        return {
            "bind": "127.0.0.1",
            "port": "19006",
            "protected-mode": "yes",
            "save": "",
            "appendonly": "no",
            "dir": "/data",
            "maxmemory": str(64 * 1024 * 1024),
            "maxmemory-policy": "allkeys-lru",
            "unixsocket": "/data/valkey.sock",
            "unixsocketperm": "700",
        }

    def _module_reply(self):
        return [{"name": "search", "path": "/usr/lib/valkey/libsearch.so", "args": []}]

    CONFIG_KEY = (
        "-s /data/valkey.sock CONFIG GET bind port "
        "protected-mode save appendonly dir maxmemory "
        "maxmemory-policy unixsocket unixsocketperm"
    )
    MODULE_KEY = "-s /data/valkey.sock MODULE LIST"

    def _seed_replies(self):
        self.manager.exec_replies[self.CONFIG_KEY] = self._config_reply()
        self.manager.exec_replies[self.MODULE_KEY] = self._module_reply()

    def _apply(self):
        result = lifecycle.apply_stack(self.profile, self.store, execute=True)
        self.assertEqual(result["status"], "applied", result)
        return result

    def test_apply_owns_cache(self):
        self._apply()
        status = lifecycle.stack_status("example")
        self.assertEqual(status["status"], "observed", status)
        units = {u["id"]: u for u in status["units"]}
        self.assertIn("cache", units)
        self.assertTrue(units["cache"]["owned"])
        self.assertEqual(units["cache"]["active_state"], "active")
        self.assertIn("khazlai-example.cache", self.manager.containers)

    def test_observed_cache_verifies_settings(self):
        self._apply()
        self._seed_replies()
        report = cache_observation.observe_cache("example")
        self.assertEqual(report["status"], "observed", report)
        self.assertTrue(report["valkey_settings_verified"])
        self.assertFalse(report["gateway_runtime_verified"])
        self.assertEqual(report["effective_settings"], self._config_reply())
        self.assertEqual(report["cache_contract"]["mode"], "direct")
        commands = [c[3] for c in report["observation_commands"]]
        cid = self.manager.containers["khazlai-example.cache"]["id"]
        self.assertTrue(all(c == cid for c in commands))
        self.assertTrue(
            all(
                cmd[:3] == ["podman", "--remote=false", "exec"]
                for cmd in report["observation_commands"]
            )
        )

    def test_observed_rejects_config_drift(self):
        self._apply()
        self._seed_replies()
        self.manager.exec_replies[self.CONFIG_KEY] = {
            **self._config_reply(),
            "maxmemory": "0",
        }
        report = cache_observation.observe_cache("example")
        self.assertEqual(report["status"], "failed")
        # actual values retained for review
        self.assertEqual(report["effective_settings"]["maxmemory"], "0")

    def test_observed_rejects_missing_module(self):
        self._apply()
        self._seed_replies()
        self.manager.exec_replies[self.MODULE_KEY] = [
            {"name": "lua", "path": "/lua.so", "args": []}
        ]
        report = cache_observation.observe_cache("example")
        self.assertEqual(report["status"], "failed")

    def test_observed_rejects_malformed_json(self):
        self._apply()
        self.manager.exec_fail = "not json"
        report = cache_observation.observe_cache("example")
        self.assertIn(report["status"], ("failed", "blocked"))

    def test_observed_rejects_inactive_cache(self):
        self._apply()
        self.manager._stop("khazlai-example.cache.service")
        report = cache_observation.observe_cache("example")
        self.assertNotEqual(report["status"], "observed")

    def test_observed_rejects_foreign_container(self):
        self._apply()
        self._seed_replies()
        row = self.manager.units["khazlai-example.cache.service"]
        row["MainPID"] = str(int(row["MainPID"]) + 1)
        report = cache_observation.observe_cache("example")
        self.assertNotEqual(report["status"], "observed")

    def test_observed_no_state(self):
        report = cache_observation.observe_cache("example")
        self.assertEqual(report["status"], "failed")

    def test_no_queries_when_unowned(self):
        self._apply()
        self.manager._stop("khazlai-example.cache.service")
        self._seed_replies()
        before = len(self.manager.commands)
        cache_observation.observe_cache("example")
        exec_cmds = [
            c
            for c in self.manager.commands[before:]
            if c[:3] == ["podman", "--remote=false", "exec"]
        ]
        self.assertEqual(exec_cmds, [])

    def test_stop_leaves_cache_recorded(self):
        self._apply()
        result = lifecycle.stop_stack("example", execute=True)
        self.assertEqual(result["status"], "stopped")
        self.assertEqual(self.manager.containers, {})

    def _republish(self, mutate):
        profile = copy.deepcopy(self.profile)
        mutate(profile)
        stage = self.stage + "-new"
        generation_stage.stage_generation(profile, self.store, stage, execute=True)
        generation_store.publish_generation(profile, self.store, stage, execute=True)
        return profile

    def test_worker_only_update_blocked_by_namespace_coupling(self):
        # worker tuning change alters the canonical setup -> gateway namespace
        # -> gateway revision; a worker-only apply is out of scope.
        self._apply()
        profile = self._republish(
            lambda p: svc(p, "worker")["settings"]["models"]["chat"].update(
                context_size=8192
            )
        )
        preview = lifecycle.apply_stack(
            profile, self.store, services=["worker"], execute=False
        )
        self.assertEqual(preview["status"], "blocked")
        self.assertIn("gateway", preview["outside_scope"])

    def test_worker_plus_gateway_update_leaves_cache_pid(self):
        self._apply()
        cache_pid = self.manager.units["khazlai-example.cache.service"]["MainPID"]
        profile = self._republish(
            lambda p: svc(p, "worker")["settings"]["models"]["chat"].update(
                context_size=8192
            )
        )
        report = lifecycle.apply_stack(
            profile,
            self.store,
            services=["worker", "gateway"],
            execute=True,
        )
        self.assertEqual(report["status"], "applied", report)
        self.assertNotIn("cache", report["changed_services"])
        self.assertEqual(
            self.manager.units["khazlai-example.cache.service"]["MainPID"],
            cache_pid,
        )

    def test_cache_budget_change_requires_cache_and_gateway(self):
        self._apply()
        profile = self._republish(
            lambda p: svc(p, "cache")["settings"].update(memory_max_mib=320)
        )
        preview = lifecycle.apply_stack(
            profile, self.store, services=["cache"], execute=False
        )
        self.assertEqual(preview["status"], "blocked")
        self.assertIn("gateway", preview["outside_scope"])
        report = lifecycle.apply_stack(
            profile,
            self.store,
            services=["cache", "gateway"],
            execute=True,
        )
        self.assertEqual(report["status"], "applied", report)
        self.assertIn("cache", report["changed_services"])
        self.assertIn("gateway", report["changed_services"])

    def _exec_commands(self):
        return [c for c in self.manager.exec_calls]

    def test_query_invokes_capture_with_exact_bounds(self):
        self._apply()
        self._seed_replies()
        cache_observation.observe_cache("example")
        cid = self.manager.containers["khazlai-example.cache"]["id"]
        execs = self._exec_commands()
        self.assertEqual(len(execs), 2)
        for cmd in execs:
            self.assertEqual(cmd[3], cid)
            self.assertEqual(
                cmd[4:8], ["valkey-cli", "--json", "-s", "/data/valkey.sock"]
            )
            self.assertNotIn("-h", cmd)
            self.assertNotIn("-p", cmd)
        # pair each recorded argv call with its capture kwargs
        pairs = [
            (argv, kw)
            for argv, kw in zip(self.manager.commands, self.manager.capture_kwargs)
            if argv[:3] == ["podman", "--remote=false", "exec"]
        ]
        self.assertEqual(len(pairs), 2)
        for _argv, kwargs in pairs:
            self.assertEqual(kwargs["timeout"], 5)
            self.assertEqual(kwargs["output_limit"], 131072)
            self.assertIsNotNone(kwargs["env"])

    def test_pending_recovery_runs_no_queries(self):
        self._apply()
        # fabricate pending marker the way a failed apply would leave it
        session_dir = self.runtime / "khazlai" / "example"
        (session_dir / "pending.json").write_text("{}")
        self._seed_replies()
        report = cache_observation.observe_cache("example")
        self.assertNotEqual(report["status"], "observed")
        self.assertEqual(self._exec_commands(), [])
        (session_dir / "pending.json").unlink()

    def test_rc_zero_invalid_json_fails(self):
        self._apply()
        self.manager.exec_raw = (0, "{broken JSON")
        report = cache_observation.observe_cache("example")
        self.assertEqual(report["status"], "failed")
        self.assertIn(
            "CONFIG GET returned invalid data",
            next(e["message"] for e in report["errors"]),
        )
        self.manager.exec_raw = None

    def test_nonzero_exec_fails(self):
        self._apply()
        self.manager.exec_fail = "connection refused"
        report = cache_observation.observe_cache("example")
        self.assertEqual(report["status"], "failed")

    def test_module_list_wrong_shapes_fail(self):
        self._apply()
        for shape in (7, "text", {"name": "search"}, [7], [["name"]]):
            with self.subTest(shape=shape):
                self._seed_replies()
                self.manager.exec_replies[self.MODULE_KEY] = shape
                report = cache_observation.observe_cache("example")
                self.assertEqual(report["status"], "failed", (shape, report["errors"]))
                # observed data retained for review
                self.assertEqual(report["modules"], shape)

    def test_wrong_module_path_or_args_fail(self):
        self._apply()
        self._seed_replies()
        self.manager.exec_replies[self.MODULE_KEY] = [
            {"name": "search", "path": "/other/mod.so", "args": []}
        ]
        report = cache_observation.observe_cache("example")
        self.assertEqual(report["status"], "failed")
        self.manager.exec_replies[self.MODULE_KEY] = [
            {
                "name": "search",
                "path": "/usr/lib/valkey/libsearch.so",
                "args": ["extra"],
            }
        ]
        report = cache_observation.observe_cache("example")
        self.assertEqual(report["status"], "failed")

    def test_cid_swap_after_second_query_fails(self):
        self._apply()
        self._seed_replies()
        meta = self.manager.containers["khazlai-example.cache"]
        original_id = meta["id"]
        calls = {"n": 0}

        def swap_exec(argv):
            if argv[:3] == ["podman", "--remote=false", "exec"]:
                calls["n"] += 1
                if calls["n"] == 2:
                    meta["id"] = original_id[:-1] + "f"

        self.manager.exec_hook = swap_exec
        report = cache_observation.observe_cache("example")
        self.assertEqual(report["status"], "failed")
        self.assertIn(
            "cache container changed during observation",
            next(e["message"] for e in report["errors"]),
        )
        meta["id"] = original_id
        self.manager.exec_hook = None

    def test_main_pid_change_after_queries_fails(self):
        self._apply()
        self._seed_replies()
        calls = {"n": 0}

        def bump(argv):
            if argv[:3] == ["podman", "--remote=false", "exec"]:
                calls["n"] += 1
                if calls["n"] == 2:
                    row = self.manager.units["khazlai-example.cache.service"]
                    row["MainPID"] = str(int(row["MainPID"]) + 5)

        self.manager.exec_hook = bump
        report = cache_observation.observe_cache("example")
        self.assertEqual(report["status"], "failed")
        self.assertIn(
            "cache unit changed during observation",
            next(e["message"] for e in report["errors"]),
        )
        self.manager.exec_hook = None

    def test_store_drift_runs_no_queries(self):
        self._apply()
        self._seed_replies()
        # corrupt a published store file -> verify-store fails before queries
        store_path = Path(self.store) / "services" / "example" / "cache"
        leaf = next(store_path.rglob("valkey.conf"))
        leaf.write_text("corrupted\n")
        report = cache_observation.observe_cache("example")
        self.assertNotEqual(report["status"], "observed")
        self.assertEqual(self._exec_commands(), [])

    def test_scoped_worker_stop_keeps_cache_and_gateway(self):
        self._apply()
        cache_pid = self.manager.units["khazlai-example.cache.service"]["MainPID"]
        gw_pid = self.manager.units["khazlai-example.gateway.service"]["MainPID"]
        result = lifecycle.stop_stack("example", services=["worker"], execute=True)
        self.assertEqual(result["status"], "stopped", result)
        self.assertEqual(
            self.manager.units["khazlai-example.cache.service"]["MainPID"],
            cache_pid,
        )
        self.assertEqual(
            self.manager.units["khazlai-example.gateway.service"]["MainPID"],
            gw_pid,
        )
        rm_targets = [
            c[-1]
            for c in self.manager.commands
            if c[:4] == ["podman", "--remote=false", "container", "rm"]
        ]
        self.assertEqual(rm_targets, [])

    def test_rollback_restores_namespace_and_native_pids(self):
        first = self._apply()
        old_pids = {
            n: self.manager.units[n]["MainPID"]
            for n in (
                "khazlai-example.worker.service",
                "khazlai-example.image-service.service",
            )
        }
        old_contract = next(
            s
            for s in generation.generate_stack(self.profile, self.store)["services"]
            if s["component"] == "bifrost"
        )["cache_contract"]["namespace"]
        profile = self._republish(
            lambda p: svc(p, "gateway")["settings"]["response_cache"].update(
                epoch="bumped"
            )
        )
        report = lifecycle.apply_stack(
            profile, self.store, services=["gateway"], execute=True
        )
        self.assertEqual(report["status"], "applied", report)
        new_contract = next(
            s
            for s in generation.generate_stack(profile, self.store)["services"]
            if s["component"] == "bifrost"
        )["cache_contract"]["namespace"]
        self.assertNotEqual(old_contract, new_contract)
        back = lifecycle.rollback_stack("example", execute=True)
        self.assertEqual(back["status"], "rolled_back", back)
        for name, pid in old_pids.items():
            self.assertEqual(self.manager.units[name]["MainPID"], pid)
        restored = next(
            s
            for s in generation.generate_stack(self.profile, self.store)["services"]
            if s["component"] == "bifrost"
        )["cache_contract"]["namespace"]
        self.assertEqual(old_contract, restored)
        self.assertEqual(back["generation_id"], first["generation_id"])

    def test_cache_update_failure_recovers_prior_running(self):
        first = self._apply()
        self.manager.fail_start.add("khazlai-example.cache.service")
        profile = self._republish(
            lambda p: svc(p, "cache")["settings"].update(maxmemory_mib=32)
        )
        report = lifecycle.apply_stack(
            profile,
            self.store,
            services=["cache", "gateway"],
            execute=True,
        )
        self.assertIn(report["status"], ("failed", "interrupted"), report)
        self.manager.fail_start.clear()
        recovery = lifecycle.recover_stack("example", execute=True)
        self.assertEqual(recovery["status"], "recovered", recovery)
        status = lifecycle.stack_status("example")
        self.assertEqual(status["status"], "observed", status)
        self.assertEqual(status["generation_id"], first["generation_id"], status)
        self.assertTrue("khazlai-example.cache" in self.manager.containers)

    def test_cache_start_failure_auto_recovers_owned_only(self):
        self.manager.fail_start.add("khazlai-example.cache.service")
        report = lifecycle.apply_stack(self.profile, self.store, execute=True)
        self.assertEqual(report["status"], "failed", report)
        status = lifecycle.stack_status("example")
        self.assertFalse(status["recovery_required"], status)
        self.assertEqual(status["status"], "failed")
        # auto-recovery removed only owned units; nothing lingers active
        self.assertEqual(self.manager.containers, {})
        self.assertFalse(
            any(u.get("ActiveState") == "active" for u in self.manager.units.values())
        )
        self.manager.fail_start.clear()
        retry = lifecycle.apply_stack(self.profile, self.store, execute=True)
        self.assertEqual(retry["status"], "applied", retry)

    def test_rollback_restores_prior_cache_generation(self):
        first = self._apply()
        profile = self._republish(
            lambda p: svc(p, "cache")["settings"].update(maxmemory_mib=32)
        )
        report = lifecycle.apply_stack(
            profile, self.store, services=["cache", "gateway"], execute=True
        )
        self.assertEqual(report["status"], "applied", report)
        back = lifecycle.rollback_stack("example", execute=True)
        self.assertEqual(back["status"], "rolled_back", back)
        self.assertEqual(back["generation_id"], first["generation_id"])


class CacheQuadletTests(unittest.TestCase):
    """Real packaged quadlet parses the generated Valkey unit."""

    def test_valkey_quadlet_dryrun(self):
        binary = "/usr/libexec/podman/quadlet"
        if not Path(binary).is_file():
            self.skipTest("packaged quadlet not installed")
        report = pure_generate(cache_profile(policy=direct_cache()))
        entry = valkey_entry(report)
        unit = valkey_files(report)[entry["definition"]]
        with tempfile.TemporaryDirectory() as tmp:
            unit_dir = Path(tmp) / "units"
            unit_dir.mkdir()
            (unit_dir / "khazlai-example.cache.container").write_text(unit)
            result = subprocess.run(
                [binary, "-dryrun", "-user"],
                check=False,
                capture_output=True,
                text=True,
                env={
                    "QUADLET_UNIT_DIRS": str(unit_dir),
                    "HOME": tmp,
                    "PATH": "/usr/bin:/bin",
                },
                timeout=30,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            text = result.stdout
            self.assertIn("---khazlai-example.cache.service---", text)
            self.assertIn("--entrypoint=/usr/bin/env", text)
            self.assertIn("--user %U:%G", text)
            self.assertIn("valkey-server", text)
            self.assertIn("/etc/khazlai/valkey.conf", text)
            self.assertIn("--memory=256m", text)
            self.assertIn("--memory-swap=256m", text)
            self.assertIn("--replace=false", text)


if __name__ == "__main__":
    unittest.main()
