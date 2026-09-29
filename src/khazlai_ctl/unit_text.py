import json

BIFROST_SERVICE_OVERRIDE = (
    "[Service]\nExecStop=\nExecStopPost=\nKillMode=control-group\n"
)


def quote_unit_arg(value):
    return json.dumps(str(value), ensure_ascii=False)


def _unit_header(stack, node_id, dependencies):
    lines = [
        "[Unit]",
        f"Description=KhazLAI {stack} / {node_id}",
        f"PartOf=khazlai-{stack}.target",
    ]
    if dependencies:
        names = " ".join(f"khazlai-{stack}.{dep}.service" for dep in dependencies)
        lines.append(f"Wants={names}")
        lines.append(f"After={names}")
    return lines


def _exec_env(stack, node_id, device, library_path, llama):
    env = {
        "PATH": "/usr/bin:/bin",
        "HOME": f"%t/khazlai-{stack}.{node_id}",
        "XDG_CONFIG_HOME": f"%t/khazlai-{stack}.{node_id}/config",
        "LD_LIBRARY_PATH": ":".join(library_path),
    }
    if llama:
        env["LLAMA_CACHE"] = f"%t/khazlai-{stack}.{node_id}/cache"
    if device["backend"] == "hip":
        env["ROCR_VISIBLE_DEVICES"] = str(device["selector"])
        env["HIP_VISIBLE_DEVICES"] = "0"
    elif device["backend"] == "vulkan":
        env["GGML_VK_VISIBLE_DEVICES"] = str(device["selector"])
    return env


def native_unit(stack, node_id, dependencies, device, library_path, argv, llama):
    lines = _unit_header(stack, node_id, dependencies)
    lines += [
        "",
        "[Service]",
        "Type=exec",
        "WorkingDirectory=/",
        f"RuntimeDirectory=khazlai-{stack}.{node_id}",
        "RuntimeDirectoryMode=0700",
        "UMask=0077",
        "NoNewPrivileges=yes",
        "PrivateUsers=yes",
    ]
    if llama:
        lines.append("InaccessiblePaths=-/etc/llama.cpp")
    if device["id"] == "cpu":
        lines.append("PrivateDevices=yes")
    env = _exec_env(stack, node_id, device, library_path, llama)
    args = (
        ["/usr/bin/env", quote_unit_arg("-i")]
        + [quote_unit_arg(f"{key}={value}") for key, value in sorted(env.items())]
        + [quote_unit_arg(arg) for arg in argv]
    )
    lines.append("ExecStart=:" + " ".join(args))
    lines += ["Restart=on-failure", "RestartSec=5s"]
    return "\n".join(lines) + "\n"


def bifrost_container(
    stack,
    node_id,
    dependencies,
    image,
    listen,
    environment_files,
    config_path,
    *,
    file_only_startup=False,
):
    lines = _unit_header(stack, node_id, dependencies)
    if file_only_startup:
        lines += ["StartLimitIntervalSec=60", "StartLimitBurst=3"]
    lines += [
        "",
        "[Container]",
        f"Image={image}",
        f"ContainerName=khazlai-{stack}.{node_id}",
        "Network=host",
        "Pull=never",
        "ReadOnly=true",
        "NoNewPrivileges=true",
        "UserNS=keep-id",
        "PodmanArgs=--image-volume=ignore",
        "PodmanArgs=--replace=false",
        "GlobalArgs=--remote=false",
        'Environment="APP_DIR=/app/data"',
        f'Environment="APP_HOST={listen["host"]}"',
        f'Environment="APP_PORT={listen["port"]}"',
        'Environment="LOG_LEVEL=warn"',
    ]
    if file_only_startup:
        lines.append('Environment="BIFROST_SKIP_WRITE_CHECK=1"')
    for env_file in environment_files:
        lines.append(f"EnvironmentFile={quote_unit_arg(env_file)}")
    lines.append(
        'Mount="type=bind,source='
        + config_path
        + ',destination=/app/data/config.json,readonly,relabel=shared"'
    )
    lines += [
        "",
        "[Service]",
        "UnsetEnvironment=CONTAINER_HOST CONTAINER_CONNECTION",
        "Restart=on-failure",
        "RestartSec=5s",
    ]
    return "\n".join(lines) + "\n"


def valkey_container(
    stack,
    node_id,
    dependencies,
    image,
    listen,
    settings,
    config_path,
    *,
    legacy_tmpfs_ownership=False,
):
    """Fixed Valkey cache unit; returns (unit text, in-container argv).

    The clean-env entrypoint deliberately bypasses the image's
    automatic module-loading script; only the pinned search module is
    loaded via valkey.conf. Ephemeral storage: /data is a bounded
    tmpfs, no host volume or adoption.
    """
    argv = [
        "-i",
        "PATH=/usr/local/bin:/usr/bin:/bin",
        "valkey-server",
        "/etc/khazlai/valkey.conf",
    ]
    tmpfs_options = "mode=0700,uid=%U,gid=%G" if legacy_tmpfs_ownership else "mode=1777"
    lines = _unit_header(stack, node_id, dependencies)
    lines += ["StartLimitIntervalSec=60", "StartLimitBurst=3"]
    lines += [
        "",
        "[Container]",
        f"Image={image}",
        f"ContainerName=khazlai-{stack}.{node_id}",
        "Network=host",
        "Pull=never",
        "ReadOnly=true",
        "ReadOnlyTmpfs=false",
        "NoNewPrivileges=true",
        "UserNS=keep-id",
        "User=%U",
        "Group=%G",
        "WorkingDir=/data",
        "PodmanArgs=--image-volume=ignore",
        "PodmanArgs=--replace=false",
        "GlobalArgs=--remote=false",
        f"PodmanArgs=--memory={settings['memory_max_mib']}m",
        f"PodmanArgs=--memory-swap={settings['memory_max_mib']}m",
        "Entrypoint=/usr/bin/env",
        "Exec=" + " ".join(quote_unit_arg(arg) for arg in argv),
        'Mount="type=bind,source='
        + config_path
        + ',destination=/etc/khazlai/valkey.conf,readonly,relabel=shared"',
        f"Tmpfs=/data:rw,nodev,nosuid,noexec,size={settings['scratch_size_mib']}m,{tmpfs_options}",
        "",
        "[Service]",
        "UnsetEnvironment=CONTAINER_HOST CONTAINER_CONNECTION",
        "Restart=on-failure",
        "RestartSec=5s",
    ]
    return "\n".join(lines) + "\n", argv


def stack_target(stack, unit_names):
    names = " ".join(sorted(unit_names))
    return (
        "[Unit]\n"
        f"Description=KhazLAI {stack}\n"
        f"Wants={names}\n"
        f"After={names}\n"
        "\n"
        "[Install]\n"
        "WantedBy=default.target\n"
    )


def localai_container(
    stack,
    node_id,
    dependencies,
    image,
    listen,
    settings,
    models_dir,
    asset_mounts,
    *,
    legacy_webui_flag=False,
    use_host_user=True,
):
    """Fixed LocalAI utility unit; returns (unit text, in-container argv)."""
    import ipaddress

    from .localai_config import BACKEND_NAMES

    host = listen["host"]
    address = ipaddress.ip_address(host)
    connect = "127.0.0.1" if address.is_unspecified else host
    if ":" in connect:
        connect = f"[{connect}]"
    backends = ",".join(
        BACKEND_NAMES[backend] + ":" + path
        for backend, path in sorted(settings["backend_paths"].items())
    )
    argv = [
        "-i",
        "PATH=/usr/bin:/bin",
        "HOME=/tmp",
        "TMPDIR=/tmp",
        "PYTHONDONTWRITEBYTECODE=1",
        "HF_HUB_OFFLINE=1",
        "TRANSFORMERS_OFFLINE=1",
        "HF_HOME=/tmp/huggingface",
        "LOCALAI_DISABLE_HARDWARE_DEFAULTS=true",
        "LOCALAI_DISABLE_ASSISTANT=true",
        "/local-ai",
        "run",
        f"--address={connect}:{listen['port']}",
        "--models-path=/models",
        "--backends-path=/opt/khazlai/backends",
        "--backends-system-path=/opt/khazlai/backends",
        "--localai-config-dir=/models",
        "--data-path=/tmp/data",
        "--generated-content-path=/tmp/generated",
        "--upload-path=/tmp/uploads",
        f"--threads={settings['threads']}",
        f"--max-active-backends={settings['max_active_backends']}",
        "--autoload-galleries=false",
        "--autoload-backend-galleries=false",
        "--auto-upgrade-backends=false",
        "--galleries=[]",
        "--backend-galleries=[]",
        "--disable-webui" if legacy_webui_flag else "--disable-web-ui",
        "--disable-runtime-settings",
        "--disable-gallery-endpoint",
        "--disable-mcp",
        "--disable-agents",
    ]
    if backends:
        argv.append(f"--external-grpc-backends={backends}")
    lines = _unit_header(stack, node_id, dependencies)
    lines += ["StartLimitIntervalSec=60", "StartLimitBurst=3"]
    lines += [
        "",
        "[Container]",
        f"Image={image}",
        f"ContainerName=khazlai-{stack}.{node_id}",
        "Network=host",
        "Pull=never",
        "ReadOnly=true",
        "ReadOnlyTmpfs=false",
        "NoNewPrivileges=true",
        "UserNS=keep-id",
        "PodmanArgs=--image-volume=ignore",
        "PodmanArgs=--replace=false",
        "GlobalArgs=--remote=false",
        "Entrypoint=/usr/bin/env",
        "Exec=" + " ".join(quote_unit_arg(arg) for arg in argv),
        f'Mount="type=bind,source={models_dir},destination=/models,readonly,relabel=shared"',
    ]
    if use_host_user:
        lines += ["User=%U", "Group=%G"]
    for source, destination in asset_mounts:
        lines.append(
            f'Mount="type=bind,source={source},destination={destination},readonly,relabel=shared"'
        )
    lines.append(
        f"Tmpfs=/tmp:rw,nodev,nosuid,noexec,size={settings['scratch_size_mib']}m,mode=1777"
    )
    lines += [
        "",
        "[Service]",
        "UnsetEnvironment=CONTAINER_HOST CONTAINER_CONNECTION",
        "Restart=on-failure",
        "RestartSec=5s",
    ]
    return "\n".join(lines) + "\n", argv
