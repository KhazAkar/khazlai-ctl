import json
import math
import os
import re
import stat
import time
from contextlib import contextmanager, nullcontext

from . import generation_archive as archive
from . import host
from . import preflight as pf
from . import session_io as session
from .generation import generate_stack
from .generation_checks import _utf8
from .generation_store import verify_store
from .stack_changes import compare_stack_profiles
from .stack_plan import build_stack_plan
from .stack_schema import _fail, _path
from .store_io import StoreError, load_rename_noreplace

TRIO = ("bifrost", "llama_cpp", "stable_diffusion_cpp")

LIMITATIONS = [
    "Session lifecycle manages owned definitions only; nothing is enabled for boot or installed system-wide.",
    "Active unit state is not API readiness, model quality or GPU placement proof; runtime_verified stays false.",
    "Same-UID or hostile-root actors and post-check edits are outside the point-in-time model.",
    "Rollback cannot restore overwritten external binaries, payloads, drivers or kernels.",
    "A reboot drops runtime registration; published configuration remains but nothing is active.",
    "Rehearsal resource use is caller-approved; no budget is inferred from model size.",
]

_FAILURES = (OSError, archive.ArchiveError, host.HostError, StoreError)


def _report(operation, name, execute):
    return {
        "schema_version": 1,
        "operation": operation,
        "status": "pending",
        "name": name,
        "generation_id": None,
        "active_generation_id": None,
        "previous_generation_id": None,
        "execute": execute,
        "writes_files": False,
        "selection_changed": False,
        "commands": [],
        "changed_services": [],
        "outside_scope": [],
        "availability_impacts": [],
        "errors": [],
        "blockers": [],
        "recovery_required": False,
        "runtime_verified": False,
        "production_ready": False,
        "activation_scope": "user_session",
        "units": [],
        "limitations": list(LIMITATIONS),
    }


def _blocked(report, path, message, **extra):
    report["status"] = "blocked"
    report["errors"].append({"path": path, "message": message})
    report.update(extra)
    return report


def _failed(report, path, message, **extra):
    report["status"] = "failed"
    report["errors"].append({"path": path, "message": message})
    report.update(extra)
    return report


def _interrupted(report, name):
    report["status"] = "interrupted"
    report["errors"].append({"path": name, "message": "interrupted"})
    return report


@contextmanager
def _observed_report(state, report):
    try:
        yield
    finally:
        if state is not None:
            current, previous = session.selection(state["root_fd"])
            report["active_generation_id"] = current
            report["previous_generation_id"] = previous
            report["selection_changed"] = current != state["current"]
            try:
                os.stat(
                    session.PENDING_NAME, dir_fd=state["root_fd"], follow_symlinks=False
                )
            except FileNotFoundError:
                report["recovery_required"] = False
            else:
                report["recovery_required"] = True


CONTAINER_COMPONENTS = ("bifrost", "localai", "valkey")


def _container_ids(bundle):
    return {
        service["id"]
        for service in bundle["services"]
        if service["component"] in CONTAINER_COMPONENTS
    }


def _supported_stack(bundle):
    target = bundle["resolved_setup"]["target"]
    services = bundle["services"]
    counts = {}
    for service in services:
        counts[service["component"]] = counts.get(service["component"], 0) + 1
    if (
        target["os"] != "fedora"
        or target["container_runtime"] != "podman"
        or target["service_scope"] != "user"
        or bundle["resolved_setup"]["mode"] != "standalone"
        or set(counts) - {"localai", "valkey"} != set(TRIO)
        or any(counts.get(component) != 1 for component in TRIO)
        or len({s["id"] for s in services}) != len(services)
    ):
        _fail(
            "session lifecycle supports the standalone trio plus "
            "optional LocalAI and Valkey services only"
        )


def _check_name(name):
    if not isinstance(name, str) or not re.fullmatch(r"[a-z0-9][a-z0-9-]*", name):
        _fail("invalid stack name")


def _validate_timeout(timeout):
    if (
        not isinstance(timeout, (int, float))
        or isinstance(timeout, bool)
        or math.isinf(timeout)
        or math.isnan(timeout)
        or not 0 < timeout <= 3600
    ):
        _fail("timeout must be a positive finite value <= 3600")


def _validate_services(services, bundle):
    if services is None:
        return
    if (
        not isinstance(services, list)
        or not services
        or not all(isinstance(s, str) for s in services)
        or len(set(services)) != len(services)
    ):
        _fail("services must be a non-empty list of distinct ids")
    known = {s["id"] for s in bundle["services"]}
    for service_id in services:
        if service_id not in known:
            _fail(f"unknown service id {service_id}")


def _topology_shape(bundle):
    devices = {"cpu": {"backend": "cpu"}}
    devices.update(
        {device["id"]: device for device in bundle["resolved_setup"]["devices"]}
    )
    return sorted(
        (
            s["id"],
            s["component"],
            next(
                r["listen"]
                for r in bundle["resolved_setup"]["services"]
                if r["id"] == s["id"]
            ),
            _dumps_device(
                devices[
                    next(
                        r["device"]
                        for r in bundle["resolved_setup"]["services"]
                        if r["id"] == s["id"]
                    )
                ]
            ),
        )
        for s in bundle["services"]
    )


def _dumps_device(device):
    return json.dumps(device, sort_keys=True)


def _diff_services(old_bundle, bundle):
    old_rev = (
        {s["id"]: s["revision"] for s in old_bundle["services"]} if old_bundle else {}
    )
    return [
        s["id"] for s in bundle["services"] if old_rev.get(s["id"]) != s["revision"]
    ]


def _unit_names(bundle):
    return {s["id"]: s["unit"] for s in bundle["services"]}


def _start_order(bundle):
    return build_stack_plan(bundle["resolved_profile"])["start_order"]


def _stop_order(bundle):
    return list(reversed(_start_order(bundle)))


def _definition_filename(bundle, service_id):
    service = next(s for s in bundle["services"] if s["id"] == service_id)
    return service["definition"].rsplit("/", 1)[-1]


def _gen_file(runtime, name, generation_id, filename):
    return os.path.join(
        runtime,
        session.NAMESPACE,
        name,
        "generations",
        generation_id,
        filename,
    )


def _default_control_dropin(path, runtime, unit):
    if runtime is None or unit is None:
        return False
    directory = os.path.join(runtime, "systemd", "user.control", unit + ".d")
    allowed = {
        os.path.join(directory, "50-CPUWeight.conf"): "CPUWeight=100",
        os.path.join(directory, "50-IOWeight.conf"): "IOWeight=100",
    }
    if path not in allowed:
        return False
    try:
        fd = archive.open_dir(directory)
        try:
            parent = archive.fingerprint(os.fstat(fd))
            data, _ = archive.read_regular(
                fd, os.path.basename(path), max_size=4096, owned_mode=0o644
            )
        finally:
            os.close(fd)
        fd = archive.open_dir(directory)
        try:
            if archive.fingerprint(os.fstat(fd)) != parent:
                return False
        finally:
            os.close(fd)
        lines = [
            line.strip()
            for line in data.decode("ascii").splitlines()
            if line.strip() and not line.lstrip().startswith("#")
        ]
        return lines == ["[Service]", allowed[path]]
    except (OSError, archive.ArchiveError, UnicodeDecodeError):
        return False


def _dropins_ok(props, required=None, *, runtime=None, unit=None):
    dropins = props.get("DropInPaths", "")
    found = required is None
    for path in dropins.split():
        real = os.path.realpath(path)
        if required is not None and real == required:
            found = True
            continue
        if _default_control_dropin(path, runtime, unit):
            continue
        if not path or not real.startswith("/usr/lib/systemd/user/"):
            return False
        try:
            entry = os.stat(path, follow_symlinks=False)
        except OSError:
            return False
        if not (
            stat.S_ISREG(entry.st_mode)
            and entry.st_uid == 0
            and stat.S_IMODE(entry.st_mode) & 0o022 == 0
        ):
            return False
    return found


def _owned_unit(props, runtime, name, service_id, bundle, generation_id):
    if props is None or props.get("LoadState") != "loaded":
        return False
    filename = _definition_filename(bundle, service_id)
    if service_id in _container_ids(bundle):
        expected_fragment = os.path.join(
            runtime,
            "systemd",
            "generator",
            _unit_names(bundle)[service_id],
        )
        if props.get("FragmentPath") != expected_fragment:
            return False
        source = props.get("SourcePath", "")
        if not source:
            return False
        if os.path.realpath(source) != _gen_file(
            runtime, name, generation_id, filename
        ):
            return False
        safety = _gen_file(
            runtime,
            name,
            generation_id,
            _unit_names(bundle)[service_id] + ".safety.conf",
        )
        return (
            _dropins_ok(
                props, safety, runtime=runtime, unit=_unit_names(bundle)[service_id]
            )
            and props.get("ExecStop") == ""
            and props.get("ExecStopPost") == ""
            and props.get("KillMode") == "control-group"
        )
    fragment = props.get("FragmentPath", "")
    if not fragment:
        return False
    if os.path.realpath(fragment) != _gen_file(runtime, name, generation_id, filename):
        return False
    return _dropins_ok(props, runtime=runtime, unit=_unit_names(bundle)[service_id])


def _gateway_id(bundle):
    return next(s["id"] for s in bundle["services"] if s["component"] == "bifrost")


def _unit_rows(runtime, name, bundle, env, generation_id):
    rows = []
    for service in sorted(bundle["services"], key=lambda item: item["id"]):
        props = host.show_unit(service["unit"], env)
        row = {
            "id": service["id"],
            "unit": service["unit"],
            "load_state": (props or {}).get("LoadState", "not-found"),
            "active_state": (props or {}).get("ActiveState", "unknown"),
            "sub_state": (props or {}).get("SubState", "unknown"),
            "job": (props or {}).get("Job", ""),
            "main_pid": (props or {}).get("MainPID", ""),
            "owned": bool(props)
            and _owned_unit(
                props,
                runtime,
                name,
                service["id"],
                bundle,
                generation_id,
            ),
        }
        rows.append(row)
    return rows


def _check_foreign_links(runtime, name, bundle, current_gen):
    for link_path, filename in sorted(
        session.session_link_paths(runtime, name, bundle).items()
    ):
        try:
            entry = os.stat(link_path, follow_symlinks=False)
        except FileNotFoundError:
            continue
        if not stat.S_ISLNK(entry.st_mode) or entry.st_uid != os.geteuid():
            raise archive.ArchiveError(f"foreign registration entry: {link_path}")
        if os.readlink(link_path) != session.link_target(runtime, name, filename):
            raise archive.ArchiveError(f"foreign registration link: {link_path}")
        if current_gen is None:
            raise archive.ArchiveError(f"preexisting registration link: {link_path}")


def _require_owned(rows, *, recorded=True):
    for row in rows:
        if row["load_state"] != "not-found" and (not recorded or not row["owned"]):
            raise archive.ArchiveError(f"foreign unit occupies {row['unit']}")


def _check_target(runtime, name, env, generation_id, *, required=False):
    target = f"khazlai-{name}.target"
    props = host.show_unit(target, env)
    if props is None and not required:
        return
    if (
        props is None
        or generation_id is None
        or props.get("LoadState") != "loaded"
        or os.path.realpath(props.get("FragmentPath", ""))
        != _gen_file(runtime, name, generation_id, target)
        or not _dropins_ok(props)
    ):
        raise archive.ArchiveError(f"target ownership unavailable: {target}")


def _container_name(name, service_id):
    return f"khazlai-{name}.{service_id}"


def _check_quadlet_conflicts(runtime, home, bundle):
    for service_id in sorted(_container_ids(bundle)):
        pf.check_quadlet_conflicts(
            runtime,
            home,
            f"khazlai-{bundle['name']}.{service_id}.container",
        )


def _check_containers(runtime, name, bundle, env, rows, services=None):
    """Verify each container-backed service; return {service_id: container_id}."""
    rows_by_id = {row["id"]: row for row in rows}
    containers = {}
    selected = _container_ids(bundle)
    if services is not None:
        selected &= set(services)
    for service_id in sorted(selected):
        container = _container_name(name, service_id)
        row = rows_by_id[service_id]
        exists = host.container_exists(container, env)
        if not exists:
            continue
        if not row["owned"]:
            raise archive.ArchiveError(f"foreign container {container}")
        main_pid = row.get("main_pid") or "0"
        if not main_pid.isdigit() or int(main_pid) <= 0:
            raise archive.ArchiveError(f"managed container {container} lacks MainPID")
        container_id, conmon = host.container_metadata(container, env)
        if conmon != int(main_pid):
            raise archive.ArchiveError(
                f"container {container} ConmonPid does not match MainPID"
            )
        containers[service_id] = container_id
    return containers


def _cleanup_preview(report, containers):
    """Preview removal only for the supplied verified container IDs."""
    report["conditional_commands"] = [
        {
            "condition": "only if this verified container ID remains after systemd stop",
            "argv": [
                "podman",
                "--remote=false",
                "container",
                "rm",
                "--ignore",
                container_id,
            ],
        }
        for _, container_id in sorted(containers.items())
    ]
    if not report["conditional_commands"]:
        report.pop("conditional_commands", None)


def _check_runtime_scratch(runtime, bundle, rows):
    for service in bundle["services"]:
        if service["component"] in CONTAINER_COMPONENTS:
            continue
        path = f"{runtime}/khazlai-{bundle['name']}.{service['id']}"
        try:
            entry = os.stat(path, follow_symlinks=False)
        except FileNotFoundError:
            continue
        row = next(row for row in rows if row["id"] == service["id"])
        if (
            not stat.S_ISDIR(entry.st_mode)
            or entry.st_uid != os.geteuid()
            or stat.S_IMODE(entry.st_mode) != 0o700
            or not row["owned"]
            or row["active_state"] not in {"active", "activating", "deactivating"}
        ):
            raise archive.ArchiveError(f"unowned runtime scratch directory: {path}")


def _host_gates(bundle, env, runtime, report):
    if host.os_release_id() != "fedora":
        raise host.HostError("host is not Fedora")
    for binary in ("systemctl", "systemd-analyze", "podman", "busctl"):
        if host._binary_path(binary) is None:
            raise host.HostError(f"missing packaged binary {binary}")
    if host.quadlet_generator() is None:
        raise host.HostError("no packaged Quadlet generator")
    facts = host.manager_summary(env)
    if not facts.get("Version"):
        raise host.HostError("user systemd manager not responding")
    if f"{runtime}/systemd/user" not in facts.get("UnitPath", "").split():
        raise host.HostError("runtime unit path missing from user manager")
    for device in bundle["resolved_setup"]["devices"]:
        ok, detail = host.device_accessible(device)
        report["limitations"].append(f"device {device['id']}: {detail}")
        if not ok:
            raise host.HostError(detail)


def _check_listeners(bundle, rows):
    owned_active = {
        row["id"] for row in rows if row["active_state"] == "active" and row["owned"]
    }
    for service in bundle["services"]:
        if service["id"] in owned_active:
            continue
        record = next(
            r for r in bundle["resolved_setup"]["services"] if r["id"] == service["id"]
        )
        if not host.listener_free(record["listen"]["host"], record["listen"]["port"]):
            raise archive.ArchiveError(f"listener already bound: {service['id']}")


def _manager(argv, env, report, timeout, expect=None):
    report["commands"].append(list(argv))
    rc, out = host.capture(argv, timeout=timeout, env=env)
    if rc != 0:
        raise host.HostError(f"manager command failed ({rc}): {argv[1]}")
    return out


def _settle(env, units, timeout):
    end = time.monotonic() + min(30.0, timeout)
    while time.monotonic() < end:
        pending = []
        for unit in units:
            props = host.show_unit(unit, env)
            if props and props.get("Job", "0") not in ("", "0"):
                pending.append(unit)
        if not pending:
            return
        time.sleep(0.05)
    raise host.HostError("manager jobs did not settle")


def _cancel_owned_jobs(rows, env, report, timeout):
    for row in rows:
        job = row.get("job", "")
        if job and job != "0":
            if not job.isdigit() or not row["owned"]:
                raise archive.ArchiveError("cannot cancel an unverified job")
            _manager(
                ["systemctl", "--user", "cancel", job],
                env,
                report,
                timeout,
            )


def _check_action(state, bundle, service_id, env, alternatives=()):
    session.verify_handle(state)
    current, _ = session.selection(state["root_fd"])
    _check_foreign_links(
        state["runtime"], state["name"], bundle, current or bundle["generation_id"]
    )
    if current:
        session.verify_registration(state["runtime"], state["name"], bundle)
    props = host.show_unit(_unit_names(bundle)[service_id], env)
    for expected in (bundle, *alternatives):
        session.load_generation_record(state["root_fd"], expected["generation_id"])
    if props is not None and not any(
        _owned_unit(
            props,
            state["runtime"],
            state["name"],
            service_id,
            expected,
            expected["generation_id"],
        )
        for expected in (bundle, *alternatives)
    ):
        raise archive.ArchiveError("unit ownership changed before action")
    if service_id in _container_ids(bundle) and props is not None:
        rows = _unit_rows(
            state["runtime"],
            state["name"],
            bundle,
            env,
            current or bundle["generation_id"],
        )
        for row in rows:
            if row["id"] == service_id:
                row["owned"] = True
        _check_containers(
            state["runtime"],
            state["name"],
            bundle,
            env,
            rows,
            services={service_id},
        )
    else:
        rows = _unit_rows(
            state["runtime"],
            state["name"],
            bundle,
            env,
            current or bundle["generation_id"],
        )
        _check_runtime_scratch(state["runtime"], bundle, rows)
    return props


def _stop_ids(bundle, ids, env, report, timeout, state, alternatives=()):
    units = _unit_names(bundle)
    container_ids = _container_ids(bundle)
    for service_id in _stop_order(bundle):
        if service_id not in ids:
            continue
        container_id = None
        if _check_action(state, bundle, service_id, env, alternatives) is None:
            continue
        if service_id in container_ids:
            name = _container_name(bundle["name"], service_id)
            if host.container_exists(name, env):
                container_id, _ = host.container_metadata(name, env)
        _manager(
            ["systemctl", "--user", "stop", units[service_id]],
            env,
            report,
            timeout,
        )
        if container_id and host.container_exists(container_id, env):
            _manager(
                [
                    "podman",
                    "--remote=false",
                    "container",
                    "rm",
                    "--ignore",
                    container_id,
                ],
                env,
                report,
                timeout,
            )
    _settle(env, [units[s] for s in ids], timeout)
    for service_id in ids:
        unit = units[service_id]
        props = host.show_unit(unit, env)
        if props and props.get("ActiveState") not in (
            "inactive",
            "failed",
        ):
            raise host.HostError(f"{unit} did not stop")
        if props and props.get("Job", "0") not in ("", "0"):
            raise host.HostError(f"{unit} still has a job")
    for service_id in ids & container_ids:
        if host.container_exists(_container_name(bundle["name"], service_id), env):
            raise archive.ArchiveError(
                f"container still present after stop: {service_id}"
            )


def _start_ids(bundle, ids, env, report, timeout, state):
    units = _unit_names(bundle)
    for service_id in _start_order(bundle):
        if service_id not in ids:
            continue
        if _check_action(state, bundle, service_id, env) is None:
            raise archive.ArchiveError("unit missing before start")
        _manager(
            ["systemctl", "--user", "start", units[service_id]],
            env,
            report,
            timeout,
        )
    for service_id in ids:
        unit = units[service_id]
        props = host.show_unit(unit, env)
        if not props or props.get("ActiveState") != "active":
            raise host.HostError(f"{unit} did not become active")
        if props.get("Job", "0") not in ("", "0"):
            raise host.HostError(f"{unit} still has a job")


def _verify_loaded_rows(runtime, name, bundle, env, generation_id):
    _check_target(runtime, name, env, generation_id, required=True)
    rows = _unit_rows(runtime, name, bundle, env, generation_id)
    for row in rows:
        if row["load_state"] == "not-found":
            raise archive.ArchiveError(f"{row['unit']} not loaded after reload")
        if not row["owned"]:
            raise archive.ArchiveError(f"{row['unit']} is not owned by this session")
    return rows


def _recover_session(state, runtime, name, env, report, timeout, *, execute=True):
    session.verify_handle(state)
    pending = state["pending"]
    old = pending["old"]
    new = pending["new"]
    old_previous = pending["old_previous"]
    touched = set(pending["touched"])
    prior_active = set(pending["prior_active"])
    new_links = pending["new_links"]
    root_fd = state["root_fd"]
    new_record = session.load_generation_record(root_fd, new)
    new_bundle = session.recorded_bundle(new_record) if new_record else None
    if new_bundle:
        _check_quadlet_conflicts(runtime, env["HOME"], new_bundle)
    old_bundle = None
    if old:
        old_record = session.load_generation_record(root_fd, old)
        old_bundle = session.recorded_bundle(old_record)
    known = set(_unit_names(new_bundle))
    expected_links = set(session.unit_files(new_bundle)) if old is None else set()
    if (
        not touched <= known
        or not prior_active <= known
        or (old is None and prior_active)
        or set(new_links) != expected_links
        or session.selection(root_fd)[0] not in {old, new}
    ):
        raise archive.ArchiveError("pending scope does not match recorded generations")
    if old_previous:
        session.load_generation_record(root_fd, old_previous)
    units = _unit_names(new_bundle) if new_bundle else {}
    rows = _unit_rows(
        runtime, name, new_bundle or old_bundle, env, new if new_bundle else old
    )
    for row in rows:
        if row["load_state"] != "not-found" and not row["owned"] and old_bundle:
            props = host.show_unit(row["unit"], env)
            row["owned"] = _owned_unit(props, runtime, name, row["id"], old_bundle, old)
    _require_owned(rows)
    for row in rows:
        if row["id"] in touched:
            _check_action(
                state, new_bundle, row["id"], env, (old_bundle,) if old_bundle else ()
            )
    if not execute:
        report["restore_generation_id"] = old
        report["restore_previous_generation_id"] = old_previous
        report["commands"] = [
            ["systemctl", "--user", "cancel", row["job"]]
            for row in rows
            if row["id"] in touched and row["job"] not in ("", "0")
        ]
        report["commands"].extend(
            ["systemctl", "--user", "stop", units[sid]]
            for sid in _stop_order(new_bundle)
            if sid in touched and any(row["id"] == sid and row["owned"] for row in rows)
        )
        report["commands"].append(["systemctl", "--user", "daemon-reload"])
        if old_bundle:
            report["commands"].extend(
                ["systemctl", "--user", "start", units[sid]]
                for sid in _start_order(old_bundle)
                if sid in touched and sid in prior_active
            )
        if new_bundle:
            _cleanup_preview(
                report,
                _check_containers(
                    runtime,
                    name,
                    new_bundle,
                    env,
                    rows,
                    services=touched & _container_ids(new_bundle),
                ),
            )
        return
    _cancel_owned_jobs(
        [row for row in rows if row["id"] in touched and row["owned"]],
        env,
        report,
        timeout,
    )
    stop_ids = {
        service_id
        for service_id, unit in units.items()
        if service_id in touched
        and any(
            row["id"] == service_id and row["load_state"] == "loaded" and row["owned"]
            for row in rows
        )
    }
    _stop_ids(
        new_bundle,
        stop_ids,
        env,
        report,
        timeout,
        state,
        (old_bundle,) if old_bundle else (),
    )
    session.verify_handle(state)
    if old:
        session.switch_selection(root_fd, ".current", old)
    else:
        session.remove_owned_links(runtime, name, new_bundle, new_links)
        session.switch_selection(root_fd, ".current", None)
    if old_previous:
        session.switch_selection(root_fd, ".previous", old_previous)
    else:
        session.switch_selection(root_fd, ".previous", None)
    report["commands"].append(["systemctl", "--user", "daemon-reload"])
    rc, _ = host.capture(
        ["systemctl", "--user", "daemon-reload"],
        timeout=timeout,
        env=env,
    )
    if rc != 0:
        raise host.HostError("daemon-reload failed during recovery")
    if old_bundle is not None:
        store = verify_store(
            old_record["resolved_setup"],
            old_record["store_root"],
            renderer_versions=old_bundle["renderer_versions"],
        )
        if store["status"] != "store_verified":
            raise archive.ArchiveError("previous configuration store not verified")
        pf.check_inputs(old_bundle, old_record["store_root"], runtime, env)
        rows = _verify_loaded_rows(runtime, name, old_bundle, env, old)
        restart = {
            sid
            for sid in touched
            if sid in prior_active
            and any(row["id"] == sid and row["owned"] for row in rows)
        }
        _start_ids(old_bundle, restart, env, report, timeout, state)
        rows = _unit_rows(runtime, name, old_bundle, env, old)
        for row in rows:
            if row["id"] in touched and (row["active_state"] == "active") != (
                row["id"] in prior_active
            ):
                raise archive.ArchiveError("previous active state was not restored")
    session.verify_handle(state)
    session.clear_pending(root_fd, pending)
    state["pending"] = None
    report["writes_files"] = True
    report["recovery_required"] = False
    report["selection_changed"] = False
    report["active_generation_id"] = old


def _topology_blocked(report, name, old_bundle, bundle):
    if old_bundle is not None and _topology_shape(old_bundle) != _topology_shape(
        bundle
    ):
        return _blocked(
            report,
            name,
            "topology change requires a new stack name",
        )
    return None


def _execute_apply(
    report, bundle, setup, store_root, state, runtime, env, timeout, services
):
    name = bundle["name"]
    rename = load_rename_noreplace()
    root_fd = state["root_fd"]
    current_gen = state["current"]
    first = current_gen is None
    old_bundle = None
    if current_gen:
        old_record = session.load_generation_record(root_fd, current_gen)
        old_bundle = session.recorded_bundle(old_record)
        if old_bundle is None:
            raise archive.ArchiveError("current generation invalid")
        if _topology_shape(old_bundle) != _topology_shape(bundle):
            raise archive.ArchiveError("topology change requires a new stack name")
    changed = _diff_services(old_bundle, bundle)
    rows = _unit_rows(
        runtime, name, bundle, env, current_gen or bundle["generation_id"]
    )
    _require_owned(rows)
    _check_containers(runtime, name, bundle, env, rows)
    _check_listeners(bundle, rows)
    _check_quadlet_conflicts(runtime, env["HOME"], bundle)
    loaded_owned = {
        row["id"] for row in rows if row["load_state"] == "loaded" and row["owned"]
    }
    owned_active = {
        row["id"] for row in rows if row["active_state"] == "active" and row["owned"]
    }
    selected = {s["id"] for s in bundle["services"]} - owned_active
    if services is not None:
        selected &= set(services)
    if not changed and not selected and current_gen == bundle["generation_id"]:
        report["status"] = "applied"
        return
    gen_dir = os.path.join(
        runtime,
        session.NAMESPACE,
        name,
        "generations",
        bundle["generation_id"],
    )
    created = session.prepare_generation(root_fd, bundle, rename)
    report["writes_files"] |= created
    session.load_generation_record(root_fd, bundle["generation_id"])
    rc, generated = host.capture(
        [host.quadlet_generator(), "-dryrun", "-user"],
        timeout=60,
        env={
            "HOME": env["HOME"],
            "PATH": env["PATH"],
            "LC_ALL": env["LC_ALL"],
            "QUADLET_UNIT_DIRS": gen_dir,
        },
    )
    report["commands"].append([host.quadlet_generator(), "-dryrun", "-user"])
    required_units = [
        _unit_names(bundle)[sid] for sid in sorted(_container_ids(bundle))
    ]
    if rc != 0 or not all(unit in generated for unit in required_units):
        raise host.HostError("offline Quadlet generation failed")
    native_paths = [
        os.path.join(gen_dir, filename)
        for filename in session.unit_files(bundle)
        if filename.endswith((".service", ".target"))
    ]
    _manager(["systemd-analyze", "verify", "--man=no", *native_paths], env, report, 60)
    touched = sorted(set(changed) | selected)
    pending = {
        "kind": session.PENDING_KIND,
        "schema_version": 1,
        "old": current_gen,
        "old_previous": state["previous"],
        "new": bundle["generation_id"],
        "touched": touched,
        "prior_active": sorted(owned_active),
        "new_links": [
            filename
            for path, filename in sorted(
                session.session_link_paths(runtime, name, bundle).items()
            )
        ]
        if first
        else [],
    }
    session.verify_handle(state)
    session.publish_pending(root_fd, pending)
    report["writes_files"] = True
    state["pending"] = pending
    report["recovery_required"] = True
    report["units"] = []
    try:
        session.create_links(runtime, name, bundle, first)
        report["writes_files"] = True
        _stop_ids(
            old_bundle or bundle,
            {sid for sid in changed if sid in loaded_owned},
            env,
            report,
            timeout,
            state,
        )
        for sid in set(changed) & _container_ids(bundle):
            if host.container_exists(_container_name(name, sid), env):
                raise archive.ArchiveError(f"container still present after stop: {sid}")
        session.switch_selection(root_fd, ".current", bundle["generation_id"])
        report["selection_changed"] = True
        _manager(
            ["systemctl", "--user", "daemon-reload"],
            env,
            report,
            timeout,
        )
        rows = _verify_loaded_rows(
            runtime,
            name,
            bundle,
            env,
            bundle["generation_id"],
        )
        start_ids = {sid for sid in touched if sid not in owned_active} | set(changed)
        _start_ids(bundle, start_ids, env, report, timeout, state)
        report["units"] = _unit_rows(
            runtime, name, bundle, env, bundle["generation_id"]
        )
        _check_containers(
            runtime,
            name,
            bundle,
            env,
            report["units"],
            services=set(start_ids) & _container_ids(bundle),
        )
        if current_gen and current_gen != bundle["generation_id"]:
            session.switch_selection(root_fd, ".previous", current_gen)
            report["writes_files"] = True
    except KeyboardInterrupt:
        raise
    except _FAILURES:
        _recover_session(state, runtime, name, env, report, timeout)
        raise
    session.clear_pending(root_fd, pending)
    state["pending"] = None
    report["status"] = "applied"
    report["recovery_required"] = False
    report["active_generation_id"] = bundle["generation_id"]
    report["selection_changed"] = current_gen != bundle["generation_id"]


def _apply_common(
    setup,
    store_root,
    services,
    execute,
    timeout,
    report,
    held=None,
    *,
    renderer_versions=None,
):
    bundle = generate_stack(setup, store_root, renderer_versions=renderer_versions)
    report["name"] = bundle["name"]
    report["generation_id"] = bundle["generation_id"]
    if bundle["status"] != "generated_unverified":
        return _blocked(
            report,
            store_root,
            "unsupported setup",
            blockers=list(bundle["blockers"]),
        )
    _supported_stack(bundle)
    _validate_services(services, bundle)
    store = (
        verify_store(setup, store_root, renderer_versions=renderer_versions)
        if renderer_versions is not None
        else verify_store(setup, store_root)
    )
    if store["status"] != "store_verified":
        return _failed(report, store_root, "configuration store not verified")
    if held is None:
        runtime = host.runtime_directory()
        env = host.session_environment(runtime)
        rename = load_rename_noreplace() if execute else None
        guard = session.session_handle(
            runtime,
            bundle["name"],
            store_root=store_root,
            create=execute,
            exclusive=execute,
            rename=rename,
        )
    else:
        state, runtime, env = held
        if state["store_root"] != store_root:
            raise archive.ArchiveError(
                "recorded generation store does not match session"
            )
        guard = nullcontext(state)
    try:
        with guard as state, _observed_report(state, report):
            if execute and state is None:
                raise archive.ArchiveError("session root not created")
            pending = state["pending"] if state else None
            if pending is not None:
                return _blocked(
                    report,
                    bundle["name"],
                    "pending operation must be recovered first",
                    recovery_required=True,
                )
            current_gen = state["current"] if state else None
            previous_gen = state["previous"] if state else None
            report["previous_generation_id"] = previous_gen
            report["active_generation_id"] = current_gen
            old_bundle = None
            if state and current_gen:
                record = session.load_generation_record(state["root_fd"], current_gen)
                if record is None:
                    raise archive.ArchiveError("current generation record missing")
                old_bundle = session.recorded_bundle(record)
                session.verify_registration(runtime, bundle["name"], old_bundle)
            blocked = _topology_blocked(report, bundle["name"], old_bundle, bundle)
            if blocked is not None:
                return blocked
            changed = _diff_services(old_bundle, bundle)
            report["changed_services"] = changed
            if services is not None and not set(changed) <= set(services):
                report["outside_scope"] = sorted(set(changed) - set(services))
                return _blocked(
                    report,
                    bundle["name"],
                    "selected scope misses changed services",
                )
            transition = (
                compare_stack_profiles(
                    old_bundle["resolved_profile"],
                    bundle["resolved_profile"],
                    services,
                )["transition"]
                if old_bundle is not None
                else {
                    "availability_impacts": [],
                    "outside_scope": [],
                }
            )
            report["availability_impacts"] = transition["availability_impacts"]
            report["outside_scope"] = transition["outside_scope"]
            if old_bundle is not None and not transition["scope_satisfied"]:
                return _blocked(
                    report, bundle["name"], "declared changes require wider approval"
                )
            rows = _unit_rows(
                runtime,
                bundle["name"],
                bundle,
                env,
                current_gen or bundle["generation_id"],
            )
            report["units"] = rows
            report["registration_links"] = session.session_link_paths(
                runtime, bundle["name"], bundle
            )
            report["gateway_safety_override"] = session.GATEWAY_DROPIN
            _require_owned(rows, recorded=current_gen is not None)
            _check_target(runtime, bundle["name"], env, current_gen)
            units = _unit_names(bundle)
            order = _start_order(bundle)
            loaded_owned = {
                row["id"]
                for row in rows
                if row["load_state"] == "loaded" and row["owned"]
            }
            for service_id in _stop_order(bundle):
                if service_id in changed and service_id in loaded_owned:
                    report["commands"].append(
                        [
                            "systemctl",
                            "--user",
                            "stop",
                            units[service_id],
                        ]
                    )
            report["commands"].append(["systemctl", "--user", "daemon-reload"])
            owned_active = {
                row["id"]
                for row in rows
                if row["active_state"] == "active" and row["owned"]
            }
            selected = {s["id"] for s in bundle["services"]} - owned_active
            if services is not None:
                selected &= set(services)
            planned = set(selected) | set(changed)
            plan = build_stack_plan(bundle["resolved_profile"])
            required = set(planned)
            for service_id in reversed(plan["start_order"]):
                if service_id in required:
                    node = next(s for s in plan["services"] if s["id"] == service_id)
                    required.update(set(node["dependencies"]) - owned_active)
            outside = required - set(services or required)
            if outside:
                return _blocked(
                    report,
                    bundle["name"],
                    "inactive dependencies require wider scope",
                    outside_scope=sorted(outside),
                )
            for service_id in order:
                if service_id in selected or service_id in changed:
                    report["commands"].append(
                        [
                            "systemctl",
                            "--user",
                            "start",
                            units[service_id],
                        ]
                    )
            _check_foreign_links(runtime, bundle["name"], bundle, current_gen)
            _host_gates(bundle, env, runtime, report)
            pf.check_inputs(bundle, store_root, runtime, env)
            _check_quadlet_conflicts(runtime, env["HOME"], bundle)
            containers = _check_containers(runtime, bundle["name"], bundle, env, rows)
            _cleanup_preview(
                report,
                {sid: cid for sid, cid in containers.items() if sid in changed},
            )
            _check_runtime_scratch(runtime, bundle, rows)
            _check_listeners(bundle, rows)
            if not execute:
                if not planned and current_gen == bundle["generation_id"]:
                    report["commands"] = []
                report["status"] = "planned"
                return report
            report["commands"] = []
            _execute_apply(
                report,
                bundle,
                setup,
                store_root,
                state,
                runtime,
                env,
                timeout,
                services,
            )
            return report
    except BlockingIOError:
        return _blocked(report, bundle["name"], "session lock is busy")


def preflight(setup: dict, store_root: str) -> dict:
    _path(store_root, "store_root")
    _utf8(store_root, "store_root")
    report = _report("preflight", None, False)
    try:
        bundle = generate_stack(setup, store_root)
        report["name"] = bundle["name"]
        report["generation_id"] = bundle["generation_id"]
        if bundle["status"] != "generated_unverified":
            return _blocked(
                report,
                store_root,
                "unsupported setup",
                blockers=list(bundle["blockers"]),
            )
        _supported_stack(bundle)
        runtime = host.runtime_directory()
        env = host.session_environment(runtime)
        current_generation = None
        with session.session_handle(
            runtime, bundle["name"], store_root=store_root
        ) as state:
            if state is not None:
                report["active_generation_id"] = state["current"]
                report["previous_generation_id"] = state["previous"]
                if state["pending"] is not None:
                    return _blocked(
                        report,
                        bundle["name"],
                        "pending operation must be recovered first",
                        recovery_required=True,
                    )
                if state["current"]:
                    current_generation = state["current"]
                    record = session.load_generation_record(
                        state["root_fd"], state["current"]
                    )
                    old_bundle = session.recorded_bundle(record)
                    blocked = _topology_blocked(
                        report, bundle["name"], old_bundle, bundle
                    )
                    if blocked:
                        return blocked
                    session.verify_registration(runtime, bundle["name"], bundle)
        store = verify_store(setup, store_root)
        if store["status"] != "store_verified":
            return _failed(report, store_root, "configuration store not verified")
        _host_gates(bundle, env, runtime, report)
        rows = _unit_rows(
            runtime,
            bundle["name"],
            bundle,
            env,
            current_generation or bundle["generation_id"],
        )
        report["units"] = rows
        _require_owned(rows, recorded=current_generation is not None)
        _check_target(runtime, bundle["name"], env, current_generation)
        _check_foreign_links(runtime, bundle["name"], bundle, current_generation)
        _check_containers(runtime, bundle["name"], bundle, env, rows)
        _check_runtime_scratch(runtime, bundle, rows)
        pf.check_inputs(bundle, store_root, runtime, env)
        _check_quadlet_conflicts(runtime, env["HOME"], bundle)
        _check_listeners(bundle, rows)
        report["status"] = "preflight_passed"
        return report
    except KeyboardInterrupt:
        return _interrupted(report, store_root)
    except _FAILURES as exc:
        return _failed(report, store_root, str(exc))


def apply_stack(
    setup: dict,
    store_root: str,
    *,
    services: list[str] | None = None,
    execute: bool = False,
    timeout: float = 120,
) -> dict:
    if not isinstance(execute, bool):
        raise TypeError("execute must be a boolean")
    _validate_timeout(timeout)
    _path(store_root, "store_root")
    _utf8(store_root, "store_root")
    report = _report("apply", None, execute)
    try:
        return _apply_common(setup, store_root, services, execute, timeout, report)
    except KeyboardInterrupt:
        report["status"] = "interrupted"
        return report
    except _FAILURES as exc:
        return _failed(report, store_root, str(exc))


def _stack_env_and_state(name, execute):
    runtime = host.runtime_directory()
    env = host.session_environment(runtime)
    return runtime, env


def stop_stack(
    name: str,
    *,
    services: list[str] | None = None,
    execute: bool = False,
    timeout: float = 120,
) -> dict:
    if not isinstance(execute, bool):
        raise TypeError("execute must be a boolean")
    _validate_timeout(timeout)
    _check_name(name)
    report = _report("stop", name, execute)
    try:
        runtime, env = _stack_env_and_state(name, execute)
        with (
            session.session_handle(runtime, name, exclusive=execute) as state,
            _observed_report(state, report),
        ):
            if state is None:
                return _failed(report, name, "no session state")
            if state["pending"] is not None:
                return _blocked(
                    report,
                    name,
                    "pending operation must be recovered first",
                    recovery_required=True,
                )
            current_gen = state["current"]
            if not current_gen:
                return _failed(report, name, "no current selection")
            record = session.load_generation_record(state["root_fd"], current_gen)
            bundle = session.recorded_bundle(record)
            report["generation_id"] = current_gen
            report["previous_generation_id"] = state["previous"]
            _validate_services(services, bundle)
            rows = _unit_rows(runtime, name, bundle, env, current_gen)
            report["units"] = rows
            _require_owned(rows)
            _check_quadlet_conflicts(runtime, env["HOME"], bundle)
            ids = services or [s["id"] for s in bundle["services"]]
            _cleanup_preview(
                report,
                _check_containers(
                    runtime,
                    name,
                    bundle,
                    env,
                    rows,
                    services=set(ids) & _container_ids(bundle),
                ),
            )
            units = _unit_names(bundle)
            stop_scope = {
                sid
                for sid in ids
                if any(
                    row["id"] == sid and row["load_state"] == "loaded" for row in rows
                )
            }
            for service_id in _stop_order(bundle):
                if service_id in stop_scope:
                    report["commands"].append(
                        [
                            "systemctl",
                            "--user",
                            "stop",
                            units[service_id],
                        ]
                    )
            if not execute:
                report["status"] = "planned"
                return report
            report["commands"] = []
            session.verify_registration(runtime, name, bundle)
            _stop_ids(bundle, stop_scope, env, report, timeout, state)
            for sid in set(stop_scope) & _container_ids(bundle):
                if host.container_exists(_container_name(name, sid), env):
                    raise archive.ArchiveError(
                        f"container still present after stop: {sid}"
                    )
            report["status"] = "stopped"
            return report
    except KeyboardInterrupt:
        return _interrupted(report, name)
    except BlockingIOError:
        return _blocked(report, name, "session lock is busy")
    except _FAILURES as exc:
        return _failed(report, name, str(exc))


def recover_stack(name: str, *, execute: bool = False, timeout: float = 120) -> dict:
    if not isinstance(execute, bool):
        raise TypeError("execute must be a boolean")
    _validate_timeout(timeout)
    _check_name(name)
    report = _report("recover", name, execute)
    try:
        runtime, env = _stack_env_and_state(name, execute)
        with (
            session.session_handle(runtime, name, exclusive=execute) as state,
            _observed_report(state, report),
        ):
            if state is None:
                return _failed(report, name, "no session state")
            pending = state["pending"]
            if pending is None:
                return _blocked(report, name, "no pending operation")
            report["recovery_required"] = True
            report["generation_id"] = pending["new"]
            report["previous_generation_id"] = pending["old"]
            if not execute:
                _recover_session(
                    state, runtime, name, env, report, timeout, execute=False
                )
                report["status"] = "planned"
                return report
            _recover_session(state, runtime, name, env, report, timeout)
            report["recovery_required"] = False
            report["status"] = "recovered"
            return report
    except KeyboardInterrupt:
        return _interrupted(report, name)
    except BlockingIOError:
        return _blocked(report, name, "session lock is busy")
    except _FAILURES as exc:
        return _failed(report, name, str(exc))


def rollback_stack(name: str, *, execute: bool = False, timeout: float = 120) -> dict:
    if not isinstance(execute, bool):
        raise TypeError("execute must be a boolean")
    _validate_timeout(timeout)
    _check_name(name)
    report = _report("rollback", name, execute)
    try:
        runtime, env = _stack_env_and_state(name, execute)
        with (
            session.session_handle(runtime, name, exclusive=execute) as state,
            _observed_report(state, report),
        ):
            if state is None:
                return _failed(report, name, "no session state")
            if state["pending"] is not None:
                return _blocked(
                    report,
                    name,
                    "pending operation must be recovered first",
                    recovery_required=True,
                )
            previous_gen = state["previous"]
            if not previous_gen:
                return _blocked(report, name, "no previous generation")
            record = session.load_generation_record(state["root_fd"], previous_gen)
            if record is None:
                raise archive.ArchiveError("previous generation record missing")
            prior_bundle = session.recorded_bundle(record)
            inner = _apply_common(
                record["resolved_setup"],
                record["store_root"],
                None,
                execute,
                timeout,
                _report("rollback", name, execute),
                held=(state, runtime, env),
                renderer_versions=prior_bundle["renderer_versions"],
            )
            if inner["status"] == "applied":
                inner["status"] = "rolled_back"
            return inner
    except KeyboardInterrupt:
        return _interrupted(report, name)
    except BlockingIOError:
        return _blocked(report, name, "session lock is busy")
    except _FAILURES as exc:
        return _failed(report, name, str(exc))


def stack_status(name: str) -> dict:
    _check_name(name)
    report = _report("status", name, False)
    try:
        runtime = host.runtime_directory()
        env = host.session_environment(runtime)
        with (
            session.session_handle(runtime, name) as state,
            _observed_report(state, report),
        ):
            if state is None:
                return _failed(report, name, "no session state")
            pending = state["pending"]
            if pending is not None:
                report["recovery_required"] = True
            current_gen = state["current"]
            if not current_gen:
                return _failed(report, name, "no current selection")
            record = session.load_generation_record(state["root_fd"], current_gen)
            if record is None:
                return _failed(report, name, "current generation record missing")
            bundle = session.recorded_bundle(record)
            session.verify_registration(runtime, name, bundle)
            report["generation_id"] = current_gen
            report["previous_generation_id"] = state["previous"]
            rows = _unit_rows(runtime, name, bundle, env, current_gen)
            report["units"] = [
                {
                    k: row[k]
                    for k in (
                        "id",
                        "unit",
                        "load_state",
                        "active_state",
                        "sub_state",
                        "owned",
                    )
                }
                for row in rows
            ]
            for row in rows:
                if row["load_state"] != "not-found" and not row["owned"]:
                    return _failed(
                        report,
                        name,
                        f"foreign unit occupies {row['unit']}",
                    )
            report["status"] = "observed"
            return report
    except KeyboardInterrupt:
        return _interrupted(report, name)
    except _FAILURES as exc:
        return _failed(report, name, str(exc))


def stack_logs(name: str, service: str, *, lines: int = 100) -> dict:
    _check_name(name)
    if not isinstance(lines, int) or isinstance(lines, bool) or not 1 <= lines <= 1000:
        _fail("lines must be an integer in 1..1000")
    report = _report("logs", name, False)
    try:
        runtime = host.runtime_directory()
        env = host.session_environment(runtime)
        with (
            session.session_handle(runtime, name) as state,
            _observed_report(state, report),
        ):
            if state is None:
                return _failed(report, name, "no session state")
            if state["pending"] is not None:
                report["recovery_required"] = True
            current_gen = state["current"]
            if not current_gen:
                return _failed(report, name, "no current selection")
            record = session.load_generation_record(state["root_fd"], current_gen)
            bundle = session.recorded_bundle(record)
            session.verify_registration(runtime, name, bundle)
            known = {s["id"]: s["unit"] for s in bundle["services"]}
            if service not in known:
                _fail(f"unknown service id {service}")
            rows = _unit_rows(runtime, name, bundle, env, current_gen)
            row = next(r for r in rows if r["id"] == service)
            if row["load_state"] != "not-found" and not row["owned"]:
                return _failed(report, name, f"foreign unit occupies {row['unit']}")
            report["generation_id"] = current_gen
            rc, out = host.capture(
                [
                    "journalctl",
                    "--user",
                    "-u",
                    known[service],
                    "-n",
                    str(lines),
                    "--no-pager",
                ],
                timeout=30,
                env=env,
            )
            if rc != 0:
                raise host.HostError("journalctl failed")
            report["log"] = out.splitlines()[-lines:]
            report["status"] = "logs_read"
            return report
    except KeyboardInterrupt:
        return _interrupted(report, name)
    except _FAILURES as exc:
        return _failed(report, name, str(exc))


@contextmanager
def locked_session(name: str):
    _check_name(name)
    runtime = host.runtime_directory()
    with session.session_handle(runtime, name) as state:
        if state is None:
            raise archive.ArchiveError("no session state")
        if state["pending"] is not None:
            raise archive.ArchiveError("pending operation must be recovered first")
        record = (
            session.load_generation_record(state["root_fd"], state["current"])
            if state["current"]
            else None
        )
        if record is None:
            raise archive.ArchiveError("no current generation record")
        bundle = session.recorded_bundle(record)
        session.verify_registration(runtime, name, bundle)
        yield None
