import copy
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from test_stack_plan import stack_profile

from khazlai_ctl import stack_changes


def compare(current, candidate, services=None):
    return stack_changes.build_stack_change_plan(current, candidate, services)


def expect_invalid(current, candidate, services=None):
    with unittest.TestCase().assertRaises((ValueError, TypeError)):
        stack_changes.build_stack_change_plan(current, candidate, services)


def pure_compare(current, candidate, services=None):
    with tempfile.TemporaryDirectory():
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
            report = compare(current, candidate, services)
        for probe in (opened, path_open, read, stat_call, resolve, spawned, popen):
            probe.assert_not_called()
        socket_call.assert_not_called()
        environ.__getitem__.assert_not_called()
        environ.get.assert_not_called()
        return report


def change(report, service_id):
    for item in report["transition"]["changes"]:
        if item["service"] == service_id:
            return item
    return None


def svc(profile, service_id):
    return next(s for s in profile["services"] if s["id"] == service_id)


def mdl(profile, model_id):
    return next(m for m in profile["models"] if m["id"] == model_id)


def add_worker_b(profile):
    profile["services"].append(
        {
            "id": "worker-b",
            "component": "llama_cpp",
            "listen": {"host": "127.0.0.1", "port": 19007},
            "device": "cpu",
            "models": ["chat"],
            "depends_on": [],
            "environment_files": [],
            "config": "/srv/example/config/worker-b.ini",
            "payload": {
                "executable": "/srv/example/bin/worker-b",
                "artifact_manifest": "/srv/example/pins/worker-b.toml",
            },
            "admission": {"required": False},
        }
    )
    profile["routes"].append(
        {
            "name": "assistant-worker-b",
            "service": "worker-b",
            "model": "chat",
            "via": "gateway",
        }
    )


class TransitionContractTests(unittest.TestCase):
    def test_identical_and_permuted_profiles(self):
        current = stack_profile()
        candidate = copy.deepcopy(current)
        report = pure_compare(current, candidate)
        transition = report["transition"]
        self.assertEqual(report["status"], "unverified")
        self.assertFalse(report["executes"])
        self.assertFalse(report["promotes"])
        self.assertFalse(report["deployment_ready"])
        self.assertEqual(transition["basis"], "declared_profiles_only")
        self.assertEqual(transition["status"], "unverified")
        self.assertTrue(transition["scope_satisfied"])
        self.assertEqual(transition["changes"], [])
        self.assertEqual(transition["host_changes"], [])
        self.assertEqual(transition["outside_scope"], [])
        self.assertFalse(transition["requires_stack_scope"])
        self.assertEqual(transition["availability_impacts"], [])
        self.assertEqual(transition["changed_start_order"], [])
        self.assertEqual(transition["changed_stop_order"], [])
        self.assertEqual(transition["scope"]["kind"], "stack")
        self.assertEqual(transition["scope"]["requested_services"], [])
        self.assertEqual(
            sorted(transition["scope"]["included_nodes"]),
            sorted(transition["unchanged_nodes"]),
        )
        self.assertEqual(len(transition["unchanged_nodes"]), 5)
        self.assertFalse(transition["external_content_checked"])
        self.assertFalse(transition["running_state_checked"])
        self.assertFalse(transition["activation_ready"])
        self.assertTrue(transition["requires_approval"])
        self.assertEqual(len(transition["limitations"]), 5)

        permuted = stack_profile()
        permuted["services"] = list(reversed(permuted["services"]))
        permuted["routes"] = list(reversed(permuted["routes"]))
        permuted["models"] = list(reversed(permuted["models"]))
        for model in permuted["models"]:
            model["files"] = list(reversed(model["files"]))
        self.assertEqual(pure_compare(current, permuted)["transition"], transition)
        frozen_current = copy.deepcopy(current)
        frozen_candidate = copy.deepcopy(candidate)
        mutation_probe = pure_compare(current, candidate)
        mutation_probe["transition"]["changes"].append({"x": 1})
        mutation_probe["models"][0]["files"].append({"x": 1})
        self.assertEqual(current, frozen_current)
        self.assertEqual(candidate, frozen_candidate)

    def test_worker_payload_change_scoped_to_worker(self):
        current = stack_profile()
        candidate = stack_profile()
        svc(candidate, "worker")["payload"]["executable"] = (
            "/srv/example/bin/llama-server-new"
        )
        report = pure_compare(current, candidate, ["worker"])
        transition = report["transition"]
        self.assertEqual(
            transition["changes"],
            [
                {
                    "service": "worker",
                    "change": "modified",
                    "fields": ["payload"],
                }
            ],
        )
        self.assertTrue(transition["scope_satisfied"])
        self.assertEqual(
            transition["scope"]["included_nodes"],
            ["worker", "worker-admission"],
        )
        impacts = {
            item["service"]: item["changed_dependencies"]
            for item in transition["availability_impacts"]
        }
        self.assertEqual(impacts["worker-admission"], ["worker"])
        self.assertEqual(impacts["gateway"], ["worker"])
        self.assertNotIn("utility", impacts)
        self.assertEqual(transition["changed_stop_order"], ["worker"])
        self.assertEqual(transition["changed_start_order"], ["worker"])

    def test_internal_worker_port_only_moves_guard_upstream(self):
        current = stack_profile()
        candidate = stack_profile()
        svc(candidate, "worker")["listen"]["port"] = 19101
        report = pure_compare(current, candidate, ["worker"])
        transition = report["transition"]
        self.assertTrue(transition["scope_satisfied"])
        self.assertEqual(
            sorted(item["service"] for item in transition["changes"]),
            ["worker", "worker-admission"],
        )
        self.assertEqual(change(report, "worker")["fields"], ["listen"])
        self.assertEqual(change(report, "worker-admission")["fields"], ["upstream"])
        self.assertIsNone(change(report, "gateway"))
        impacts = {
            item["service"]: item["changed_dependencies"]
            for item in transition["availability_impacts"]
        }
        self.assertEqual(impacts["gateway"], ["worker", "worker-admission"])

    def test_admission_port_moves_gateway_routes(self):
        current = stack_profile()
        candidate = stack_profile()
        svc(candidate, "worker")["admission"]["listen"]["port"] = 19102
        report = pure_compare(current, candidate, ["worker"])
        transition = report["transition"]
        self.assertFalse(transition["scope_satisfied"])
        self.assertEqual(transition["outside_scope"], ["gateway"])
        self.assertEqual(transition["status"], "scope_expansion_required")
        changed = {item["service"]: item["fields"] for item in transition["changes"]}
        self.assertEqual(changed["worker"], ["admission"])
        self.assertEqual(changed["worker-admission"], ["listen"])
        self.assertIn("routes", changed["gateway"])
        wide = pure_compare(current, candidate, ["worker", "gateway"])
        self.assertTrue(wide["transition"]["scope_satisfied"])

    def test_unguarded_worker_port_touches_gateway(self):
        current = stack_profile()
        svc(current, "worker")["admission"] = {"required": False}
        candidate = copy.deepcopy(current)
        svc(candidate, "worker")["listen"]["port"] = 19101
        report = pure_compare(current, candidate)
        transition = report["transition"]
        changed = {item["service"]: item["fields"] for item in transition["changes"]}
        self.assertEqual(changed["worker"], ["listen"])
        self.assertIn("routes", changed["gateway"])
        self.assertIsNone(change(report, "worker-admission"))

    def test_shared_device_selector_change(self):
        current = stack_profile()
        candidate = stack_profile()
        candidate["devices"][0]["selector"] = "1"
        report = pure_compare(current, candidate, ["worker"])
        transition = report["transition"]
        self.assertEqual(transition["outside_scope"], ["image-service"])
        wide = pure_compare(current, candidate)
        changed = {
            item["service"]: item["fields"] for item in wide["transition"]["changes"]
        }
        self.assertEqual(changed["worker"], ["device"])
        self.assertEqual(changed["image-service"], ["device"])
        self.assertNotIn("gateway", changed)
        self.assertNotIn("worker-admission", changed)

    def test_shared_model_pin_propagates_to_consumers(self):
        current = stack_profile()
        add_worker_b(current)
        candidate = copy.deepcopy(current)
        mdl(candidate, "chat")["files"][0]["sha256"] = "f" * 64
        report = pure_compare(current, candidate, ["worker"])
        transition = report["transition"]
        self.assertEqual(transition["outside_scope"], ["worker-b"])
        wide = pure_compare(current, candidate, ["worker", "worker-b"])
        self.assertTrue(wide["transition"]["scope_satisfied"])
        changed = {
            item["service"]: item["fields"] for item in wide["transition"]["changes"]
        }
        self.assertEqual(changed["worker"], ["models"])
        self.assertEqual(changed["worker-b"], ["models"])
        self.assertNotIn("gateway", changed)

        candidate2 = copy.deepcopy(current)
        mdl(candidate2, "chat")["api_name"] = "renamed-model"
        report2 = pure_compare(current, candidate2)
        changed2 = {
            item["service"]: item["fields"] for item in report2["transition"]["changes"]
        }
        self.assertEqual(changed2["worker"], ["models"])
        self.assertIn("routes", changed2["gateway"])

    def test_environment_file_order_is_significant(self):
        current = stack_profile()
        svc(current, "gateway")["environment_files"] = [
            "/srv/example/secrets/a.env",
            "/srv/example/secrets/b.env",
        ]
        reordered = copy.deepcopy(current)
        svc(reordered, "gateway")["environment_files"] = [
            "/srv/example/secrets/b.env",
            "/srv/example/secrets/a.env",
        ]
        report = pure_compare(current, reordered)
        self.assertEqual(change(report, "gateway")["fields"], ["environment_files"])
        permuted = copy.deepcopy(current)
        permuted["services"] = list(reversed(permuted["services"]))
        for model in permuted["models"]:
            model["files"] = list(reversed(model["files"]))
        self.assertEqual(pure_compare(current, permuted)["transition"]["changes"], [])

    def test_service_removal_and_reverse_add(self):
        current = stack_profile()
        candidate = stack_profile()
        candidate["services"] = [
            s for s in candidate["services"] if s["id"] != "utility"
        ]
        candidate["models"] = [m for m in candidate["models"] if m["id"] != "speech"]
        candidate["routes"] = [
            r for r in candidate["routes"] if r["name"] != "transcribe"
        ]
        report = pure_compare(current, candidate, ["utility", "gateway"])
        transition = report["transition"]
        self.assertTrue(transition["scope_satisfied"])
        self.assertEqual(change(report, "utility")["change"], "removed")
        self.assertEqual(change(report, "gateway")["change"], "modified")
        self.assertIn("utility", transition["changed_stop_order"])
        self.assertNotIn("utility", transition["changed_start_order"])
        reverse = pure_compare(candidate, current)
        self.assertEqual(change(reverse, "utility")["change"], "added")
        self.assertIn("utility", reverse["transition"]["changed_start_order"])

    def test_admission_toggle_moves_guard_and_gateway(self):
        current = stack_profile()
        candidate = stack_profile()
        svc(candidate, "worker")["admission"] = {"required": False}
        report = pure_compare(current, candidate, ["worker"])
        transition = report["transition"]
        changed = {item["service"]: item["change"] for item in transition["changes"]}
        self.assertEqual(changed["worker-admission"], "removed")
        self.assertEqual(changed["worker"], "modified")
        self.assertEqual(changed["gateway"], "modified")
        self.assertEqual(transition["outside_scope"], ["gateway"])

    def test_host_change_requires_stack_scope(self):
        current = stack_profile()
        candidate = stack_profile()
        candidate["target"]["rocm_version"] = "7.2"
        all_services = ["utility", "image-service", "worker", "gateway"]
        scoped = pure_compare(current, candidate, all_services)
        self.assertEqual(scoped["transition"]["host_changes"], ["rocm_version"])
        self.assertTrue(scoped["transition"]["requires_stack_scope"])
        self.assertFalse(scoped["transition"]["scope_satisfied"])
        whole = pure_compare(current, candidate)
        self.assertFalse(whole["transition"]["requires_stack_scope"])
        self.assertTrue(whole["transition"]["scope_satisfied"])
        self.assertEqual(whole["transition"]["changes"], [])
        self.assertFalse(whole["transition"]["activation_ready"])

    def test_scope_and_identity_validation(self):
        current = stack_profile()
        candidate = stack_profile()
        for bad in (
            ["nope"],
            ["worker", "worker"],
            ["worker-admission"],
            [],
            "worker",
            [1],
        ):
            expect_invalid(current, candidate, bad)
        renamed = stack_profile()
        renamed["name"] = "other"
        expect_invalid(current, renamed)
        othermode = stack_profile()
        othermode["mode"] = "other"
        expect_invalid(current, othermode)
        expect_invalid({}, candidate)
        broken = stack_profile()
        svc(broken, "worker")["depends_on"] = ["gateway"]
        svc(broken, "gateway")["depends_on"] = ["worker"]
        expect_invalid(current, broken)

    def test_repurposed_node_id_covers_both_owners(self):
        current = stack_profile()
        svc(current, "worker")["admission"] = {"required": False}
        svc(current, "utility")["id"] = "worker-admission"
        for route in current["routes"]:
            if route["service"] == "utility":
                route["service"] = "worker-admission"
        candidate = stack_profile()
        selected = ["worker", "utility", "gateway"]
        for current_first, candidate_profile in (
            (current, candidate),
            (candidate, current),
        ):
            report = pure_compare(current_first, candidate_profile, selected)
            transition = report["transition"]
            self.assertFalse(transition["scope_satisfied"])
            self.assertEqual(transition["outside_scope"], ["worker-admission"])
        wider = pure_compare(current, candidate, [*selected, "worker-admission"])
        self.assertTrue(wider["transition"]["scope_satisfied"])
        whole = pure_compare(current, candidate)
        self.assertTrue(whole["transition"]["scope_satisfied"])
        self.assertFalse(whole["transition"]["activation_ready"])

    def test_model_kind_change_reaches_gateway_routes(self):
        current = stack_profile()
        candidate = stack_profile()
        mdl(candidate, "chat")["kind"] = "embedding"
        report = pure_compare(current, candidate, ["worker"])
        transition = report["transition"]
        self.assertFalse(transition["scope_satisfied"])
        self.assertEqual(transition["outside_scope"], ["gateway"])
        changed = {item["service"]: item["fields"] for item in transition["changes"]}
        self.assertEqual(changed["worker"], ["models"])
        self.assertIn("routes", changed["gateway"])

    def test_union_cycle_terminates_in_availability(self):
        current = stack_profile()
        svc(current, "worker")["admission"] = {"required": False}
        svc(current, "worker")["depends_on"] = ["utility"]
        candidate = stack_profile()
        svc(candidate, "worker")["admission"] = {"required": False}
        svc(candidate, "utility")["depends_on"] = ["worker"]
        report = pure_compare(current, candidate)
        transition = report["transition"]
        self.assertEqual(
            {item["service"] for item in transition["changes"]},
            {"worker", "utility"},
        )
        impacts = {
            item["service"]: item["changed_dependencies"]
            for item in transition["availability_impacts"]
        }
        self.assertEqual(impacts["gateway"], ["utility", "worker"])
        self.assertNotIn("image-service", impacts)

    def test_direct_rerank_name_change_scoped(self):
        def add_rerank(profile):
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
            svc(profile, "worker")["models"].append("rank")
            profile["routes"].append(
                {
                    "name": "ranking",
                    "service": "worker",
                    "model": "rank",
                    "via": "direct",
                }
            )

        current = stack_profile()
        add_rerank(current)
        candidate = copy.deepcopy(current)
        next(r for r in candidate["routes"] if r["model"] == "rank")["name"] = (
            "ranking-v2"
        )
        report = pure_compare(current, candidate, ["worker"])
        transition = report["transition"]
        self.assertTrue(transition["scope_satisfied"])
        changed = {item["service"]: item["fields"] for item in transition["changes"]}
        self.assertEqual(changed["worker"], ["routes"])
        self.assertNotIn("gateway", changed)

    def test_same_path_content_change_not_detected(self):
        current = stack_profile()
        candidate = stack_profile()
        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp) / "worker.ini"
            config.write_text("version=1\n")
            for profile in (current, candidate):
                svc(profile, "worker")["config"] = str(config)
            first = pure_compare(current, candidate)
            config.write_text("version=2\n")
            second = pure_compare(current, candidate)
        self.assertEqual(first["transition"], second["transition"])
        self.assertEqual(first["transition"]["changes"], [])
        self.assertFalse(first["transition"]["external_content_checked"])
        self.assertFalse(first["transition"]["activation_ready"])


if __name__ == "__main__":
    unittest.main()
