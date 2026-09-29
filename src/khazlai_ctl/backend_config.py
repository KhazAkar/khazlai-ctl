import json


def files_by_name(model):
    return {entry["name"]: entry for entry in model["files"]}


def llama_preset(record, models):
    settings = record["settings"]
    sections = []
    for model in models:
        knobs = settings["models"][model["id"]]
        files = files_by_name(model)
        lines = [
            f"[{model['api_name']}]",
            f"model = {files['weights']['path']}",
        ]
        if model["kind"] == "vision":
            lines.append(f"mmproj = {files['projector']['path']}")
        lines += [
            f"ctx-size = {knobs['context_size']}",
            f"n-gpu-layers = {knobs['gpu_layers']}",
            f"parallel = {knobs['parallel']}",
            f"threads = {knobs['threads']}",
        ]
        if model["kind"] == "embedding":
            lines.append("embeddings = true")
        elif model["kind"] == "rerank":
            lines += ["reranking = true", "pooling = rank"]
        sections.append("\n".join(lines))
    return "\n\n".join(sections) + "\n"


def llama_argv(record, preset_path):
    settings = record["settings"]
    argv = [
        record["payload"]["executable"],
        "--host",
        record["listen"]["host"],
        "--port",
        str(record["listen"]["port"]),
        "--models-preset",
        preset_path,
        "--models-max",
        str(settings["models_max"]),
        "--models-autoload" if settings["autoload"] else "--no-models-autoload",
        "--models-dir",
        "",
        "--offline",
    ]
    if record["device"] == "cpu":
        argv += ["--device", "none"]
    return argv


def sd_argv(record, model):
    files = files_by_name(model)
    settings = record["settings"]
    argv = [
        record["payload"]["executable"],
        "--listen-ip",
        record["listen"]["host"],
        "--listen-port",
        str(record["listen"]["port"]),
        "--diffusion-model",
        files["diffusion"]["path"],
        "--vae",
        files["vae"]["path"],
        "--llm",
        files["text_encoder"]["path"],
    ]
    if settings["offload_to_cpu"]:
        argv.append("--offload-to-cpu")
    if settings["diffusion_flash_attention"]:
        argv.append("--diffusion-fa")
    if settings["vae_tiling"]:
        argv.append("--vae-tiling")
    return argv


def bifrost_providers(plan_routes, models_by_id):
    providers = {}
    for route in plan_routes:
        if route["via"] != "gateway":
            continue
        service_id = route["service"]
        provider_id = f"khazlai-{service_id}"
        model = models_by_id[route["model"]]
        entry = providers.setdefault(
            provider_id,
            {
                "models": set(),
                "base_url": route["upstream_url"],
                "kinds": set(),
            },
        )
        entry["models"].add(model["api_name"])
        entry["kinds"].add(model["kind"])
    rendered = {}
    for provider_id, entry in sorted(providers.items()):
        allowed = {"list_models": True}
        if entry["kinds"] & {"chat", "vision"}:
            allowed["chat_completion"] = True
            allowed["chat_completion_stream"] = True
        if "embedding" in entry["kinds"]:
            allowed["embedding"] = True
        if "image" in entry["kinds"]:
            allowed["image_generation"] = True
        if "tts" in entry["kinds"]:
            allowed["speech"] = True
        if "stt" in entry["kinds"]:
            allowed["transcription"] = True
        rendered[provider_id] = {
            "keys": [
                {
                    "name": "local",
                    "value": "dummy",
                    "models": sorted(entry["models"]),
                    "weight": 1.0,
                }
            ],
            "network_config": {"base_url": entry["base_url"]},
            "custom_provider_config": {
                "base_provider_type": "openai",
                "is_key_less": True,
                "allowed_requests": allowed,
            },
        }
    return rendered


def bifrost_config_document(providers, *, cache_fields=None):
    document = {
        "client": {"enable_logging": False},
        "config_store": {"enabled": False},
        "logs_store": {"enabled": False},
        "providers": providers,
    }
    if cache_fields is not None:
        document.update(cache_fields)
    return json.dumps(document, sort_keys=True, indent=2) + "\n"
