import ipaddress
import json
import math
import os
import pwd
import re
import selectors
import signal
import socket
import stat
import subprocess
import time


class HostError(RuntimeError):
    pass


def runtime_directory():
    euid = os.geteuid()
    if euid == 0:
        raise HostError("refusing to run as root")
    runtime = os.environ.get("XDG_RUNTIME_DIR")
    expected = f"/run/user/{euid}"
    if runtime != expected:
        raise HostError(f"XDG_RUNTIME_DIR must be exactly {expected}, got {runtime!r}")
    entry = os.stat(runtime, follow_symlinks=False)
    if not stat.S_ISDIR(entry.st_mode):
        raise HostError("XDG_RUNTIME_DIR is not a directory")
    if entry.st_uid != euid:
        raise HostError("XDG_RUNTIME_DIR has wrong owner")
    if stat.S_IMODE(entry.st_mode) & 0o077:
        raise HostError("XDG_RUNTIME_DIR is not private")
    return runtime


def session_environment(runtime):
    if not isinstance(runtime, str) or not runtime.startswith("/"):
        raise HostError("runtime directory is not absolute")
    entry = os.stat(runtime, follow_symlinks=False)
    if not stat.S_ISDIR(entry.st_mode) or entry.st_uid != os.geteuid():
        raise HostError("invalid runtime directory")
    passwd = pwd.getpwuid(os.geteuid())
    home = passwd.pw_dir
    if not home or not os.path.isabs(home):
        raise HostError("no valid home directory")
    inherited = os.environ.get("HOME")
    if inherited is not None and os.path.normpath(inherited) != os.path.normpath(home):
        raise HostError("HOME conflicts with passwd entry")
    for override in ("XDG_CONFIG_HOME", "XDG_DATA_HOME"):
        if os.environ.get(override):
            raise HostError(f"{override} override is not supported in session commands")
    expected_dbus = f"unix:path={runtime}/bus"
    return {
        "HOME": home,
        "PATH": "/usr/bin:/bin",
        "LC_ALL": "C",
        "XDG_RUNTIME_DIR": runtime,
        "DBUS_SESSION_BUS_ADDRESS": expected_dbus,
    }


def _terminate(process):
    error = None
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    except OSError as exc:
        error = exc
    try:
        process.wait(timeout=5)
    except subprocess.TimeoutExpired as exc:
        raise HostError("child process did not exit after kill") from exc
    if error is not None:
        raise HostError(f"could not signal process group: {error}")


def capture(argv, *, timeout=30, output_limit=65536, env=None):
    if (
        not isinstance(timeout, (int, float))
        or isinstance(timeout, bool)
        or math.isinf(timeout)
        or math.isnan(timeout)
        or not 0 < timeout
    ):
        raise HostError("timeout must be finite and positive")
    if (
        not isinstance(output_limit, int)
        or isinstance(output_limit, bool)
        or output_limit <= 0
    ):
        raise HostError("output_limit must be a positive integer")
    if env is None:
        env = {
            "HOME": pwd.getpwuid(os.geteuid()).pw_dir,
            "PATH": "/usr/bin:/bin",
            "LC_ALL": "C",
        }
    deadline = time.monotonic() + timeout
    try:
        process = subprocess.Popen(
            argv,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            env=env,
            start_new_session=True,
            shell=False,
        )
    except OSError as exc:
        raise HostError(str(exc)) from exc
    out = bytearray()
    selector = selectors.DefaultSelector()
    eof = False
    stdout = process.stdout
    if stdout is None:
        raise HostError("process stdout unavailable")
    try:
        os.set_blocking(stdout.fileno(), False)
        selector.register(stdout, selectors.EVENT_READ)
        while True:
            now = time.monotonic()
            if now >= deadline:
                raise HostError(f"command timed out after {timeout}s")
            for _key, _events in selector.select(
                0.05 if eof else max(0.0, deadline - now)
            ):
                chunk = stdout.read(65536)
                if chunk is None:
                    continue
                if chunk:
                    out += chunk
                    if len(out) > output_limit:
                        raise HostError("output exceeded limit")
                else:
                    eof = True
                    selector.unregister(stdout)
            if eof and process.poll() is not None:
                break
        return process.returncode or 0, out.decode("utf-8", errors="replace")
    finally:
        selector.close()
        try:
            stdout.close()
        except OSError:
            pass
        _terminate(process)
        process.wait()


def _binary_path(name):
    for directory in ("/usr/bin", "/bin"):
        candidate = f"{directory}/{name}"
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    return None


def quadlet_generator():
    for candidate in (
        "/usr/libexec/podman/quadlet",
        "/usr/lib/systemd/system-generators/podman-system-generator",
    ):
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    return None


def os_release_id():
    try:
        with open("/etc/os-release", encoding="utf-8") as lines:
            for line in lines:
                if line.startswith("ID="):
                    return line.strip()[3:].strip('"')
    except OSError:
        return ""
    return ""


_VALID_PROPERTIES = {
    "LoadState": {"loaded", "not-found", "masked", "error", "bad-setting"},
    "ActiveState": {
        "active",
        "inactive",
        "failed",
        "activating",
        "deactivating",
        "reloading",
    },
    "SubState": None,
    "FragmentPath": None,
    "SourcePath": None,
    "DropInPaths": None,
    "Job": None,
    "MainPID": None,
    "ExecStop": None,
    "ExecStopPost": None,
    "KillMode": None,
    "Version": None,
    "UnitPath": None,
}


def _parse_properties(output):
    props = {}
    for line in output.splitlines():
        if not line:
            continue
        key, sep, value = line.partition("=")
        if not sep:
            raise HostError("malformed manager property output")
        if key in props:
            raise HostError(f"duplicate property {key}")
        if key not in _VALID_PROPERTIES:
            raise HostError(f"unexpected property {key}")
        allowed = _VALID_PROPERTIES[key]
        if allowed is not None and value not in allowed:
            raise HostError(f"unexpected {key}={value}")
        props[key] = value
    return props


def _unit_object_path(name):
    label = "".join(
        chr(byte)
        if 65 <= byte <= 90 or 97 <= byte <= 122 or (index > 0 and 48 <= byte <= 57)
        else f"_{byte:02x}"
        for index, byte in enumerate(name.encode("utf-8"))
    )
    return "/org/freedesktop/systemd1/unit/" + (label or "_")


def _confirm_empty_exec_properties(name, properties, env):
    rc, output = capture(
        [
            "busctl",
            "--user",
            "--json=short",
            "get-property",
            "org.freedesktop.systemd1",
            _unit_object_path(name),
            "org.freedesktop.systemd1.Service",
            *properties,
        ],
        timeout=30,
        env=env,
    )
    if rc != 0:
        raise HostError(f"could not verify omitted command properties for {name}")
    lines = output.splitlines()
    if len(lines) != len(properties):
        raise HostError("unexpected command-property response count")
    for key, line in zip(properties, lines, strict=True):
        try:
            value = json.loads(line)
        except json.JSONDecodeError as exc:
            raise HostError("malformed command-property response") from exc
        if (
            not isinstance(value, dict)
            or set(value) != {"type", "data"}
            or value["type"] != "a(sasbttttuii)"
            or value["data"] != []
        ):
            raise HostError(
                f"omitted {key} was not proven to be an empty command array"
            )
    return dict.fromkeys(properties, "")


def show_unit(name, env):
    rc, out = capture(
        [
            "systemctl",
            "--user",
            "show",
            "--all",
            "--property="
            + ",".join(
                k for k in sorted(_VALID_PROPERTIES) if k not in ("Version", "UnitPath")
            ),
            name,
        ],
        timeout=30,
        env=env,
    )
    props = _parse_properties(out)
    if props.get("LoadState") == "not-found" and rc in (0, 1):
        return None
    if rc != 0:
        raise HostError(f"systemctl show failed for {name} rc={rc}")
    required = {
        "LoadState",
        "ActiveState",
        "SubState",
        "FragmentPath",
        "SourcePath",
        "DropInPaths",
        "Job",
    }
    if name.endswith(".service"):
        required |= {"MainPID", "ExecStop", "ExecStopPost", "KillMode"}
    missing = required - set(props)
    omitted_commands = missing & {"ExecStop", "ExecStopPost"}
    if missing - omitted_commands:
        raise HostError("manager response missing properties")
    if omitted_commands:
        props.update(
            _confirm_empty_exec_properties(name, sorted(omitted_commands), env)
        )
    return props


def manager_summary(env):
    rc, out = capture(
        [
            "systemctl",
            "--user",
            "show",
            "--property=Version,UnitPath",
        ],
        timeout=30,
        env=env,
    )
    if rc != 0:
        raise HostError("user systemd manager not responding")
    return _parse_properties(out)


def image_digests(ref, env):
    if isinstance(ref, str) and re.fullmatch(r"sha256:[0-9a-f]{64}", ref):
        rc, out = capture(
            [
                "podman",
                "--remote=false",
                "image",
                "inspect",
                "--format",
                "{{json .Id}}",
                ref,
            ],
            timeout=30,
            env=env,
        )
        if rc != 0:
            return []
        try:
            value = json.loads(out.strip() or "null")
        except ValueError:
            raise HostError("podman image inspect output invalid")
        if not isinstance(value, str):
            raise HostError("podman image ID malformed")
        if re.fullmatch(r"[0-9a-f]{64}", value):
            value = "sha256:" + value
        if not re.fullmatch(r"sha256:[0-9a-f]{64}", value):
            raise HostError("podman image ID malformed")
        return [value]
    rc, out = capture(
        [
            "podman",
            "--remote=false",
            "image",
            "inspect",
            "--format",
            "{{json .RepoDigests}}",
            ref,
        ],
        timeout=30,
        env=env,
    )
    if rc != 0:
        return []
    try:
        value = json.loads(out.strip() or "null")
    except ValueError:
        raise HostError("podman image inspect output invalid")
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise HostError("podman image digests malformed")
    return value


def container_exists(name, env):
    rc, _ = capture(
        ["podman", "--remote=false", "container", "exists", name],
        timeout=30,
        env=env,
    )
    if rc == 0:
        return True
    if rc == 1:
        return False
    raise HostError(f"podman container exists failed rc={rc}")


def container_metadata(name, env):
    rc, out = capture(
        [
            "podman",
            "--remote=false",
            "container",
            "inspect",
            "--format",
            "{{.Id}} {{.State.ConmonPid}}",
            name,
        ],
        timeout=30,
        env=env,
    )
    if rc != 0:
        raise HostError(f"podman inspect failed rc={rc}")
    fields = out.strip().split()
    if len(fields) != 2:
        raise HostError("podman inspect output malformed")
    container_id, conmon = fields
    if not re.fullmatch(r"[0-9a-f]{64}", container_id):
        raise HostError("container id malformed")
    if not conmon.isdigit() or int(conmon) <= 0:
        raise HostError("ConmonPid not positive")
    return container_id, int(conmon)


def device_accessible(device):
    backend = device["backend"]
    if backend == "cpu":
        return True, "cpu placement"
    observed = []
    if backend == "hip":
        kfd = "/dev/kfd"
        try:
            entry = os.stat(kfd, follow_symlinks=False)
        except OSError:
            entry = None
        if (
            entry is None
            or not stat.S_ISCHR(entry.st_mode)
            or not os.access(kfd, os.R_OK | os.W_OK)
        ):
            return (
                False,
                "/dev/kfd not accessible; selector mapping unqualified",
            )
        observed.append(kfd)
    renders = []
    dri = "/dev/dri"
    try:
        for entry_name in sorted(os.listdir(dri)):
            path = os.path.join(dri, entry_name)
            if not re.fullmatch(r"renderD[0-9]+", entry_name):
                continue
            try:
                entry = os.stat(path, follow_symlinks=False)
            except OSError:
                continue
            if stat.S_ISCHR(entry.st_mode) and os.access(path, os.R_OK | os.W_OK):
                renders.append(path)
    except OSError:
        renders = []
    if not renders:
        return (
            False,
            "no render node accessible; selector mapping unqualified",
        )
    observed.extend(renders)
    return True, (
        "accessible: " + ",".join(observed) + "; selector mapping unqualified"
    )


def listener_free(host_addr, port):
    try:
        parsed = ipaddress.ip_address(host_addr)
    except ValueError:
        family = socket.AF_INET
    else:
        family = (
            socket.AF_INET6
            if isinstance(parsed, ipaddress.IPv6Address)
            else socket.AF_INET
        )
    try:
        sock = socket.socket(family, socket.SOCK_STREAM)
        try:
            sock.bind((host_addr, int(port)))
        finally:
            sock.close()
        return True
    except OSError:
        return False
