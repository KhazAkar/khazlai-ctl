from copy import deepcopy

from .stack_plan import build_stack_plan

SPEC_FIELDS = (
    "component",
    "manager",
    "unit",
    "definition",
    "network",
    "listen",
    "device",
    "dependencies",
    "payload",
    "config",
    "environment_files",
)

TRANSITION_LIMITATIONS = [
    "Only declared profile settings are compared; unchanged paths do not prove unchanged configuration, environment, models or native artifacts.",
    "The current profile is caller-supplied, not an observation of running services or managed-file drift.",
    "Scope satisfaction is not user approval or deployment readiness; all existing verification and qualification gates still apply.",
    "Changed-node orders describe topology, not executable actions or required restarts; availability-only dependents are not automatically restarted.",
    "This comparison does not generate configurations, tune settings, activate services or perform rollback; use the separate generation and lifecycle commands.",
]


def _fail(message):
    raise ValueError(message)


def _service_owners(plan):
    owners = {}
    for entry in plan["services"]:
        if entry["component"] == "admission_guard":
            owners[entry["id"]] = entry["dependencies"][0]
        else:
            owners[entry["id"]] = entry["id"]
    return owners


def _service_specs(plan):
    models_by_id = {model["id"]: model for model in plan["models"]}
    endpoints = {entry["id"]: entry["endpoint"] for entry in plan["services"]}
    owners = _service_owners(plan)
    specs = {}
    for entry in plan["services"]:
        spec = {field: deepcopy(entry[field]) for field in SPEC_FIELDS}
        models = []
        for model_id in entry["models"]:
            record = deepcopy(models_by_id[model_id])
            record["files"] = sorted(record["files"], key=lambda item: item["name"])
            models.append(record)
        spec["models"] = sorted(models, key=lambda item: item["id"])
        if entry["component"] == "admission_guard":
            spec["admission"] = {"required": False}
            spec["upstream"] = endpoints[owners[entry["id"]]]
            spec["routes"] = []
        else:
            if entry["requires_admission"]:
                guard = next(
                    node
                    for node in plan["services"]
                    if node["component"] == "admission_guard"
                    and node["dependencies"] == [entry["id"]]
                )
                spec["admission"] = {
                    "required": True,
                    "listen": deepcopy(guard["listen"]),
                }
            else:
                spec["admission"] = {"required": False}
            spec["upstream"] = None
            if entry["component"] == "bifrost":
                spec["routes"] = [
                    {
                        **deepcopy(route),
                        "model_kind": models_by_id[route["model"]]["kind"],
                    }
                    for route in plan["routes"]
                    if route["via"] == "gateway"
                ]
            else:
                spec["routes"] = [
                    {key: route[key] for key in ("name", "service", "model", "via")}
                    for route in plan["routes"]
                    if route["service"] == entry["id"]
                ]
        specs[entry["id"]] = spec
    return specs


def _changed_services(old_specs, new_specs):
    changes = []
    for node_id in sorted(set(old_specs) | set(new_specs)):
        if node_id not in old_specs:
            changes.append({"service": node_id, "change": "added", "fields": []})
        elif node_id not in new_specs:
            changes.append({"service": node_id, "change": "removed", "fields": []})
        else:
            fields = sorted(
                field
                for field in old_specs[node_id]
                if old_specs[node_id][field] != new_specs[node_id][field]
            )
            if fields:
                changes.append(
                    {
                        "service": node_id,
                        "change": "modified",
                        "fields": fields,
                    }
                )
    return changes


def _validate_scope(services, current_plan, candidate_plan):
    if services is None:
        return None
    if not isinstance(services, list) or not services:
        raise TypeError("services must be a nonempty list")
    ordinary = {
        entry["id"]
        for plan in (current_plan, candidate_plan)
        for entry in plan["services"]
        if entry["component"] != "admission_guard"
    }
    selected = set()
    for name in services:
        if not isinstance(name, str):
            raise TypeError("service scope entries must be strings")
        if name in selected:
            _fail("duplicate service scope entry")
        if name not in ordinary:
            _fail("scope must select declared services")
        selected.add(name)
    return selected


def _availability_impacts(changed_ids, plans):
    impacts = {}
    for plan in plans:
        dependents: dict[str, list] = {}
        for entry in plan["services"]:
            for dep in entry["dependencies"]:
                dependents.setdefault(dep, []).append(entry["id"])
        for changed in changed_ids:
            seen = {changed}
            queue = [changed]
            while queue:
                node = queue.pop()
                for dependent in dependents.get(node, ()):
                    if dependent in seen:
                        continue
                    seen.add(dependent)
                    queue.append(dependent)
                    if dependent not in changed_ids:
                        impacts.setdefault(dependent, set()).add(changed)
    return [
        {
            "service": node_id,
            "changed_dependencies": sorted(causes),
        }
        for node_id, causes in sorted(impacts.items())
    ]


def compare_stack_profiles(
    current_profile: dict,
    candidate_profile: dict,
    services: list[str] | None = None,
) -> dict:
    current_plan = build_stack_plan(current_profile)
    candidate_plan = build_stack_plan(candidate_profile)
    if (
        current_plan["name"] != candidate_plan["name"]
        or current_plan["mode"] != candidate_plan["mode"]
    ):
        _fail("compared profiles must describe the same logical stack")
    selected = _validate_scope(services, current_plan, candidate_plan)
    old_specs = _service_specs(current_plan)
    new_specs = _service_specs(candidate_plan)
    changes = _changed_services(old_specs, new_specs)
    changed_ids = {item["service"] for item in changes}
    host_changes = sorted(
        key
        for key in set(current_plan["target"]) | set(candidate_plan["target"])
        if current_plan["target"].get(key) != candidate_plan["target"].get(key)
    )
    owners: dict[str, set[str]] = {}
    for plan in (current_plan, candidate_plan):
        for node_id, owner in _service_owners(plan).items():
            owners.setdefault(node_id, set()).add(owner)
    if selected is None:
        allowed = set(owners)
    else:
        allowed = {
            node_id
            for node_id, node_owners in owners.items()
            if node_owners <= selected
        }
    outside = sorted(changed_ids - allowed)
    requires_stack_scope = bool(host_changes) and selected is not None
    scope_satisfied = not outside and not requires_stack_scope
    unchanged = sorted((set(old_specs) & set(new_specs)) - changed_ids)
    report = candidate_plan
    report["operation"] = "compare_stack"
    report["transition"] = {
        "basis": "declared_profiles_only",
        "status": ("unverified" if scope_satisfied else "scope_expansion_required"),
        "scope": {
            "kind": "stack" if selected is None else "services",
            "requested_services": sorted(selected or ()),
            "included_nodes": sorted(allowed),
        },
        "changes": changes,
        "host_changes": host_changes,
        "outside_scope": outside,
        "requires_stack_scope": requires_stack_scope,
        "scope_satisfied": scope_satisfied,
        "unchanged_nodes": unchanged,
        "availability_impacts": _availability_impacts(
            changed_ids, (current_plan, candidate_plan)
        ),
        "changed_stop_order": [
            node for node in current_plan["stop_order"] if node in changed_ids
        ],
        "changed_start_order": [
            node for node in candidate_plan["start_order"] if node in changed_ids
        ],
        "external_content_checked": False,
        "running_state_checked": False,
        "activation_ready": False,
        "requires_approval": True,
        "limitations": list(TRANSITION_LIMITATIONS),
    }
    return report
