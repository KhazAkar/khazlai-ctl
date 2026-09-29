import json

LAYOUT_VERSION = 1

MARKER = {
    "schema_version": 1,
    "kind": "khazlai_configuration_store",
    "layout_version": LAYOUT_VERSION,
}
ROOT_NAMES = {
    ".khazlai-store.json",
    ".lock",
    ".transactions",
    "services",
    "stacks",
}
LOCK_NAME = ".lock"
MARKER_NAME = ".khazlai-store.json"
TRANSACTIONS = ".transactions"
CATALOG_NAME = "manifest.json"


def canonical(record):
    return (
        json.dumps(
            record,
            sort_keys=True,
            indent=2,
            ensure_ascii=False,
            allow_nan=False,
        )
        + "\n"
    ).encode("utf-8")


MARKER_BYTES = canonical(MARKER)


def target_path(bundle):
    return (
        f"{bundle['store_root']}/stacks/{bundle['name']}/"
        f"{bundle['generation_id']}/khazlai-{bundle['name']}.target"
    )


def definition_paths(bundle):
    return {service["definition"] for service in bundle["services"]} | {
        target_path(bundle)
    }


def stored_index(bundle):
    definitions = definition_paths(bundle)
    return [
        {
            "path": entry["path"],
            "stored_path": entry["path"]
            + (".template" if entry["path"] in definitions else ""),
            "sha256": entry["sha256"],
            "mode": entry["mode"],
        }
        for entry in bundle["files"]
    ]


def catalog_record(bundle):
    return {
        "schema_version": 1,
        "kind": "published_ai_configuration",
        "layout_version": LAYOUT_VERSION,
        "name": bundle["name"],
        "store_root": bundle["store_root"],
        "generation_id": bundle["generation_id"],
        "services": [
            {"id": s["id"], "revision": s["revision"]} for s in bundle["services"]
        ],
        "files": stored_index(bundle),
    }


def catalog_bytes(bundle):
    return canonical(catalog_record(bundle))


def catalog_path(bundle):
    return (
        f"{bundle['store_root']}/stacks/{bundle['name']}/"
        f"{bundle['generation_id']}/{CATALOG_NAME}"
    )


def relative(bundle, stored_path):
    prefix = bundle["store_root"] + "/"
    if not stored_path.startswith(prefix):
        raise ValueError("stored path outside store root")
    return stored_path[len(prefix) :]


def revision_dir(bundle, service):
    return (
        f"{bundle['store_root']}/services/{bundle['name']}/"
        f"{service['id']}/{service['revision']}"
    )


def revision_files(bundle):
    grouped = {service["id"]: [] for service in bundle["services"]}
    content = {entry["path"]: entry["content"] for entry in bundle["files"]}
    for entry in stored_index(bundle):
        rel = relative(bundle, entry["stored_path"])
        parts = rel.split("/")
        owner = parts[2] if parts[0] == "services" else None
        name = "/".join(parts[4:])
        if owner is None:
            continue
        grouped.setdefault(owner, []).append(
            {
                "rel": rel,
                "name": name,
                "content": content[entry["path"]],
                "sha256": entry["sha256"],
                "mode": entry["mode"],
            }
        )
    return grouped


def stack_files(bundle):
    entries = []
    content = {entry["path"]: entry["content"] for entry in bundle["files"]}
    for entry in stored_index(bundle):
        rel = relative(bundle, entry["stored_path"])
        if rel.startswith(f"stacks/{bundle['name']}/{bundle['generation_id']}/"):
            entries.append(
                {
                    "name": rel.rsplit("/", 1)[-1],
                    "content": content[entry["path"]],
                    "sha256": entry["sha256"],
                    "mode": entry["mode"],
                }
            )
    return entries
