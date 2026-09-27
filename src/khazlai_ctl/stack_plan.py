import heapq
import ipaddress
from copy import deepcopy
from typing import NoReturn

from .stack_schema import COMPONENTS, validate_stack_profile


def _fail(message) -> NoReturn:
    raise ValueError(message)


def _unit_names(stack, node_id, manager):
    stem = f"khazlai-{stack}.{node_id}"
    unit = stem + ".service"
    definition = (
        None
        if manager == "unimplemented"
        else stem + (".container" if manager == "podman_quadlet" else ".service")
    )
    return unit, definition


def _endpoint(listener, component):
    address = ipaddress.ip_address(listener["host"])
    connect = (
        ("127.0.0.1" if address.version == 4 else "::1")
        if address.is_unspecified
        else str(address)
    )
    host = f"[{connect}]" if ":" in connect else connect
    scheme = "redis" if component == "valkey" else "http"
    return f"{scheme}://{host}:{listener['port']}"


def _toposort(dependencies):
    remaining = {node: set(deps) for node, deps in dependencies.items()}
    order = []
    ready = [node for node, deps in remaining.items() if not deps]
    heapq.heapify(ready)
    while ready:
        node = heapq.heappop(ready)
        order.append(node)
        remaining.pop(node)
        for other, deps in remaining.items():
            if node in deps:
                deps.remove(node)
                if not deps:
                    heapq.heappush(ready, other)
    if remaining:
        _fail("service dependency cycle")
    return order


def _nodes_and_routes(data):
    nodes: dict[str, dict] = {}
    gateway_id = None
    route_records = []
    for record in data["services"]:
        nodes[record["id"]] = {
            "id": record["id"],
            "component": record["component"],
            "record": record,
            "dependencies": set(record["depends_on"]),
        }
        if record["component"] == "bifrost":
            gateway_id = record["id"]
    for record in data["services"]:
        if record["admission"]["required"]:
            guard_id = f"{record['id']}-admission"
            if guard_id in nodes:
                _fail("admission guard id collides with a declared id")
            nodes[guard_id] = {
                "id": guard_id,
                "component": "admission_guard",
                "record": record,
                "dependencies": {record["id"]},
            }
    if gateway_id is None:
        _fail("exactly one bifrost gateway is required")
    for route in data["routes"]:
        worker = nodes[route["service"]]
        upstream_id = (
            f"{route['service']}-admission"
            if worker["record"]["admission"]["required"]
            else route["service"]
        )
        route_records.append(
            {
                "name": route["name"],
                "via": route["via"],
                "service": route["service"],
                "model": route["model"],
                "upstream_model": data["models_by_id"][route["model"]]["api_name"],
                "provider": route["service"],
                "upstream_node": upstream_id,
            }
        )
        if route["via"] == "gateway":
            nodes[gateway_id]["dependencies"].add(upstream_id)
    return nodes, gateway_id, route_records


def _service_entry(name, node, devices):
    node_id = node["id"]
    if node["component"] == "admission_guard":
        record = node["record"]
        unit, definition = _unit_names(name, node_id, "unimplemented")
        return {
            "id": node_id,
            "component": "admission_guard",
            "role": "admission",
            "manager": "unimplemented",
            "unit": unit,
            "definition": definition,
            "network": None,
            "listen": deepcopy(record["admission"]["listen"]),
            "endpoint": _endpoint(record["admission"]["listen"], "admission_guard"),
            "device": {"id": "cpu", "backend": "cpu", "selector": None},
            "models": [],
            "dependencies": sorted(node["dependencies"]),
            "payload": None,
            "config": None,
            "environment_files": [],
            "requires_admission": False,
            "blocked_by": ["admission_controller_not_implemented"],
        }
    record = node["record"]
    component = record["component"]
    role, manager, _allowed = COMPONENTS[component]
    unit, definition = _unit_names(name, node_id, manager)
    device_id = record["device"]
    return {
        "id": node_id,
        "component": component,
        "role": role,
        "manager": manager,
        "unit": unit,
        "definition": definition,
        "network": "host" if manager == "podman_quadlet" else None,
        "listen": deepcopy(record["listen"]),
        "endpoint": _endpoint(record["listen"], component),
        "device": (
            {"id": "cpu", "backend": "cpu", "selector": None}
            if device_id == "cpu"
            else deepcopy(devices[device_id])
        ),
        "models": list(record["models"]),
        "dependencies": sorted(node["dependencies"]),
        "payload": deepcopy(record["payload"]),
        "config": record["config"],
        "environment_files": list(record["environment_files"]),
        "requires_admission": record["admission"]["required"],
        "blocked_by": [],
    }


def _route_entries(route_records, entries, gateway_id):
    endpoints = {entry["id"]: entry["endpoint"] for entry in entries}
    units = {entry["id"]: entry["unit"] for entry in entries}
    routes = []
    for record in sorted(route_records, key=lambda item: item["name"]):
        upstream_url = endpoints[record["upstream_node"]]
        routes.append(
            {
                "name": record["name"],
                "via": record["via"],
                "service": record["service"],
                "model": record["model"],
                "upstream_model": record["upstream_model"],
                "provider": record["provider"],
                "upstream_node": record["upstream_node"],
                "upstream_url": upstream_url,
                "entrypoint_url": (
                    endpoints[gateway_id]
                    if record["via"] == "gateway"
                    else upstream_url
                ),
                "gateway_unit": (
                    units[gateway_id] if record["via"] == "gateway" else None
                ),
            }
        )
    return routes


def _model_checks(models):
    assets: dict[str, dict] = {}
    for model in models:
        for entry in model["files"]:
            assets.setdefault(
                entry["path"], {"sha256": entry["sha256"], "models": set()}
            )
            assets[entry["path"]]["models"].add(model["id"])
    return [
        {
            "operation": "verify_model_asset",
            "path": path,
            "sha256": assets[path]["sha256"],
            "models": sorted(assets[path]["models"]),
            "status": "not_implemented",
        }
        for path in sorted(assets)
    ]


def _verification_steps(target, entries, models):
    steps = [
        {
            "operation": "check_host_prerequisites",
            "requirements": deepcopy(target),
            "status": "not_implemented",
        }
    ]
    for entry in entries:
        if entry["component"] == "admission_guard":
            continue
        if entry["manager"] == "native_systemd":
            manifest = entry["payload"]["artifact_manifest"]
            steps.append(
                {
                    "operation": "verify_native_artifacts",
                    "service": entry["id"],
                    "manifest": manifest,
                    "argv": [
                        "khazlai",
                        "verify-artifacts",
                        "--manifest",
                        manifest,
                        "--json",
                    ],
                    "status": "pending",
                }
            )
        else:
            steps.append(
                {
                    "operation": "verify_image_digest",
                    "service": entry["id"],
                    "image": entry["payload"]["image"],
                    "status": "not_implemented",
                }
            )
        steps.append(
            {
                "operation": "inspect_configuration",
                "service": entry["id"],
                "path": entry["config"],
                "status": "not_implemented",
            }
        )
        if entry["environment_files"]:
            steps.append(
                {
                    "operation": "resolve_environment_files",
                    "service": entry["id"],
                    "paths": list(entry["environment_files"]),
                    "status": "not_implemented",
                }
            )
    steps.extend(_model_checks(models))
    return steps


def _warnings(entries, route_records):
    warnings = []
    for entry in entries:
        address = ipaddress.ip_address(entry["listen"]["host"])
        if not address.is_loopback:
            warnings.append(
                {
                    "code": "network_exposure",
                    "services": [entry["id"]],
                    "detail": "non-loopback listener requires explicit access-control and exposure review",
                }
            )
    consumers: dict[str, list] = {}
    for entry in entries:
        if entry["device"]["id"] != "cpu":
            consumers.setdefault(entry["device"]["id"], []).append(entry["id"])
    for device_id in sorted(consumers):
        if len(consumers[device_id]) > 1:
            warnings.append(
                {
                    "code": "shared_gpu",
                    "services": sorted(consumers[device_id]),
                    "device": device_id,
                    "detail": "shared device memory and admission policy are not qualified",
                }
            )
    for record in sorted(route_records, key=lambda item: item["name"]):
        if record["via"] == "direct":
            warnings.append(
                {
                    "code": "direct_rerank",
                    "route": record["name"],
                    "detail": "reranking bypasses the gateway in the current adapter scope",
                }
            )
    return warnings


def _blockers(records):
    blockers = [
        "service_rendering_and_apply_not_implemented",
        "prerequisite_and_payload_acquisition_not_implemented",
        "model_gpu_gateway_qualification_not_implemented",
        "activation_rollback_not_implemented",
    ]
    for worker in sorted(
        record["id"] for record in records if record["admission"]["required"]
    ):
        blockers.append(f"admission_controller_not_implemented:{worker}")
    return blockers


def build_stack_plan(profile: dict) -> dict:
    data = validate_stack_profile(profile)
    name = data["name"]
    nodes, gateway_id, route_records = _nodes_and_routes(data)
    order = _toposort(
        {node_id: node["dependencies"] for node_id, node in nodes.items()}
    )
    entries = [
        _service_entry(name, nodes[node_id], data["devices_by_id"]) for node_id in order
    ]
    return {
        "schema_version": 1,
        "operation": "plan_stack",
        "name": name,
        "mode": data["mode"],
        "target": deepcopy(data["target"]),
        "status": "unverified",
        "executes": False,
        "promotes": False,
        "deployment_ready": False,
        "models": deepcopy(data["models"]),
        "services": entries,
        "routes": _route_entries(route_records, entries, gateway_id),
        "start_order": order,
        "stop_order": list(reversed(order)),
        "verification_steps": _verification_steps(
            data["target"], entries, data["models"]
        ),
        "warnings": _warnings(entries, route_records),
        "blockers": _blockers(data["services"]),
        "preconditions": [
            "paths, files, hashes, images, secret references and device selectors are declared only; nothing is read or verified",
            "host support and existing service-name, port and path conflicts must be checked before deployment",
            "external configurations must agree with declared listeners, models and routes; no vendor configuration or units are rendered",
            "service ordering is not a readiness or health guarantee; guarded routes remain blocked until admission control exists",
            "runtime qualification and explicit activation/rollback gates are required before any live cutover",
        ],
    }
