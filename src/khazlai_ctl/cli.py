"""Command line entry points."""

import argparse
import json
import platform
import shlex
import shutil
import sys
import tomllib
from pathlib import Path


def _load_document(path):
    document = Path(path)
    if document.suffix == ".json":
        return json.loads(document.read_text())
    if document.suffix == ".toml":
        return tomllib.loads(document.read_text())
    raise ValueError(f"unsupported profile extension {document.suffix!r}")


def _load_profile(path):
    profile = Path(path)
    manifest = _load_document(profile)
    if profile.suffix != ".toml":
        return manifest
    manifest.setdefault("reference_build", None)
    if manifest.get("channel") == "nightly":
        source = manifest.get("source")
        if isinstance(source, dict):
            source.setdefault("tag", None)
    return manifest


def _plan(args) -> int:
    from . import plan

    try:
        manifest = _load_profile(args.profile)
        report = plan.build_plan(manifest, args.source_dir, args.build_dir)
    except (OSError, ValueError, TypeError) as exc:
        print(f"khazlai: invalid profile: {exc}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(report, sort_keys=True))
        return 0
    print(f"Operation: {report['operation']} ({report['channel']})")
    print(f"Source: {report['source']['repository']} @ {report['source']['commit']}")
    for command in report["commands"]:
        print(f"cwd={command['cwd']} argv={json.dumps(command['argv'])}")
    print("Support status: not evaluated; commands are not executed")
    return 0


def _verify_source(args) -> int:
    from . import verify

    try:
        manifest = _load_profile(args.profile)
        report = verify.verify_source(manifest, args.source_dir)
    except (OSError, ValueError, TypeError) as exc:
        print(f"khazlai: invalid verification input: {exc}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(report, sort_keys=True))
    else:
        print(f"Source checkout: {report['status']}")
        for check in report["checks"]:
            print(f"{check['name']}: {check['status']} - {check['detail']}")
        for limitation in report["limitations"]:
            print(f"Not verified: {limitation}")
        print("Support status: not evaluated; no build or promotion performed")
    return 0 if report["status"] == "verified" else 1


def _verify_artifacts(args) -> int:
    from . import artifacts

    try:
        manifest = _load_document(args.manifest)
        report = artifacts.verify_artifacts(manifest)
    except (OSError, ValueError, TypeError) as exc:
        print(f"khazlai: invalid artifact manifest: {exc}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(report, sort_keys=True))
    else:
        print(f"Artifact set: {report['status']}")
        for error in report["errors"]:
            print(f"{error['path']}: {error['message']}")
        for limitation in report["limitations"]:
            print(f"Not verified: {limitation}")
        print("No runtime verification or promotion performed")
    return 0 if report["status"] == "verified" else 1


def _stage_build(args) -> int:
    from . import stage

    try:
        profile = _load_profile(args.profile)
        expected = (
            _load_document(args.artifact_manifest) if args.artifact_manifest else None
        )
        report = stage.stage_build(
            profile,
            args.source_dir,
            args.stage_dir,
            artifact_manifest=expected,
            execute=args.execute,
            jobs=args.jobs,
            timeout=args.timeout,
        )
    except KeyboardInterrupt:
        print("khazlai: staging interrupted", file=sys.stderr)
        return 130
    except (OSError, ValueError, TypeError) as exc:
        print(f"khazlai: invalid staging input: {exc}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(report, sort_keys=True))
    else:
        mode = "execute requested" if report["execute"] else "preview"
        print(f"Stage: {report['status']} ({mode})")
        source_check = report["source_verification"]
        print(f"Source: {source_check['status'] if source_check else 'not checked'}")
        print(
            f"Snapshot: {'verified' if report['snapshot_verified'] else 'not verified'}"
        )
        artifact = report["artifact_verification"]
        print(f"Artifacts: {artifact['status'] if artifact else 'not checked'}")
        for command in report["commands"]:
            print(
                f"{command['name']}: rc={command['returncode']} log={command['log_path']}"
            )
        for error in report["errors"]:
            print(f"{error['path']}: {error['message']}")
        for limitation in report["limitations"]:
            print(f"Not verified: {limitation}")
        print("No runtime validation or promotion performed")
    if report["status"] == "interrupted":
        return 130
    return (
        0
        if report["status"] in ("planned", "built_unverified", "staged_verified")
        else 1
    )


def _print_stack_transition(transition) -> None:
    scope = transition["scope"]
    print(
        f"Transition: {transition['status']} ({transition['basis']}, "
        f"scope {scope['kind']})"
    )
    if scope["requested_services"]:
        print(f"  requested services: {', '.join(scope['requested_services'])}")
    for change in transition["changes"]:
        fields = ",".join(change["fields"]) or "-"
        print(f"  {change['service']}: {change['change']} ({fields})")
    for host_key in transition["host_changes"]:
        print(f"  host target changed: {host_key}")
    if transition["outside_scope"]:
        print("  outside selected scope: " + ",".join(transition["outside_scope"]))
    if transition["requires_stack_scope"]:
        print("  requires whole-stack scope")
    for impact in transition["availability_impacts"]:
        print(
            f"  availability may change: {impact['service']} "
            f"(depends on {', '.join(impact['changed_dependencies'])})"
        )
    for limitation in transition["limitations"]:
        print(f"  {limitation}")
    print("No switching performed; scope matching is not approval")


def _compare(args) -> int:
    from . import stack_changes

    try:
        report = stack_changes.compare_stack_profiles(
            _load_document(args.current),
            _load_document(args.candidate),
            args.service,
        )
    except (OSError, ValueError, TypeError) as exc:
        print(f"khazlai: invalid comparison input: {exc}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(report, sort_keys=True))
        return 0
    print(f"Stack comparison: {report['name']} ({report['mode']})")
    _print_stack_transition(report["transition"])
    for blocker in report["blockers"]:
        print(f"Blocker: {blocker}")
    print("No units written, processes started or deployment authorized")
    return 0


def _plan_stack(args) -> int:
    from . import stack_plan

    try:
        profile = _load_document(args.profile)
        report = stack_plan.build_stack_plan(profile)
    except (OSError, ValueError, TypeError) as exc:
        print(f"khazlai: invalid stack profile: {exc}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(report, sort_keys=True))
        return 0
    target = report["target"]
    print(f"Stack: {report['name']} ({report['mode']}, {report['status']})")
    print(
        f"Target: {target['os']}/{target['container_runtime']}/"
        f"{target['service_scope']} rocm={target['rocm_version']}"
    )
    for node in report["services"]:
        deps = ",".join(node["dependencies"]) or "-"
        print(
            f"{node['unit']} ({node['component']}, {node['manager']}) "
            f"deps={deps} endpoint={node['endpoint']}"
        )
    for route in report["routes"]:
        print(
            f"Route {route['name']}: {route['via']} -> "
            f"{route['upstream_url']} (model {route['upstream_model']})"
        )
    for warning in report["warnings"]:
        print(f"Warning: {warning['code']}: {warning['detail']}")
    for blocker in report["blockers"]:
        print(f"Blocker: {blocker}")
    for precondition in report["preconditions"]:
        print(f"Precondition: {precondition}")
    print("No units written, processes started or deployment authorized")
    return 0


def _generate(args) -> int:
    from . import generation

    try:
        report = generation.generate_stack(_load_document(args.setup), args.store_root)
    except (OSError, ValueError, TypeError) as exc:
        print(f"khazlai: invalid generate input: {exc}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(report, sort_keys=True))
        return 0 if report["status"] != "blocked" else 1
    print(
        f"Generation: {report['name']} ({report['status']}) "
        f"store={report['store_root']}"
    )
    if report["generation_id"]:
        print(f"  generation: {report['generation_id']}")
    for service in report["services"]:
        print(
            f"  {service['id']}: {service['component']} "
            f"rev={service['revision'][:12]} {service['unit']}"
        )
    for entry in report["files"]:
        print(f"  file: {entry['path']} ({entry['mode']})")
    for blocker in report["blockers"]:
        print(f"  blocker: {blocker}")
    for limitation in report["limitations"]:
        print(f"  {limitation}")
    print("No units written, processes started or deployment authorized")
    return 0 if report["status"] != "blocked" else 1


_ARCHIVE_OK = {
    "planned",
    "staged_configuration",
    "configuration_verified",
    "native_artifacts_verified",
}
_ARCHIVE_RC = {
    "interrupted": 130,
}
_STORE_OK = {
    "planned",
    "published_configuration",
    "store_verified",
}
_LIFECYCLE_OK = {
    "planned",
    "preflight_passed",
    "applied",
    "rolled_back",
    "stopped",
    "recovered",
    "observed",
    "logs_read",
}


def _archive_result(report, as_json):
    print_map = {
        "stage_generation": "Stage",
        "verify_generation": "Verify",
        "publish_generation": "Publish",
        "verify_store": "Verify store",
    }
    if as_json:
        print(json.dumps(report, sort_keys=True))
    else:
        is_store = report["operation"] in {"publish_generation", "verify_store"}
        target = report["store_root"] if is_store else report["stage_dir"]
        print(f"{print_map[report['operation']]}: {target} ({report['status']})")
        if is_store:
            for service in report["services"]:
                print(f"  {service['id']}: {service['action']} {service['revision']}")
        for entry in report["files"]:
            stored = entry["stored_path" if is_store else "blob"]
            print(f"  {entry['path']} -> {stored}")
        flag_keys = (
            (
                "archive_verified",
                "store_verified",
                "generation_published",
                "store_created",
                "writes_files",
            )
            if is_store
            else (
                "configuration_verified",
                "native_artifacts_verified",
                "stage_created",
                "writes_files",
            )
        )
        print("  " + " ".join(f"{key}={report[key]}" for key in flag_keys))
        for item in report.get("native_verification", []):
            print(f"  native {item['service']}: {item['status']}")
            for message in item["errors"]:
                print(f"    error: {message}")
            artifact = item["artifact_verification"]
            if artifact is not None:
                for message in artifact.get("errors", []):
                    print(f"    artifact error: {message}")
        for key in ("initialization_dir", "transaction_dir"):
            if report.get(key):
                print(f"  retained {key}={report[key]}")
        for error in report["errors"]:
            print(f"  error: {error['path']}: {error['message']}")
        for blocker in report["blockers"]:
            print(f"  blocker: {blocker}")
        for limitation in report["limitations"]:
            print(f"  limitation: {limitation}")
        print("No units INSTALLED, processes started or deployment authorized")
    if report["status"] in _ARCHIVE_RC:
        return _ARCHIVE_RC[report["status"]]
    if report["status"] in _STORE_OK:
        return 0
    return 0 if report["status"] in _ARCHIVE_OK else 1


def _stage_generation(args) -> int:
    from . import generation_stage

    try:
        report = generation_stage.stage_generation(
            _load_document(args.setup),
            args.store_root,
            args.stage_dir,
            execute=args.execute,
        )
    except KeyboardInterrupt:
        return 130
    except (OSError, ValueError, TypeError) as exc:
        print(f"khazlai: invalid stage input: {exc}", file=sys.stderr)
        return 2
    return _archive_result(report, args.json)


def _verify_generation(args) -> int:
    from . import generation_stage

    try:
        report = generation_stage.verify_generation(
            _load_document(args.setup),
            args.store_root,
            args.stage_dir,
            verify_native=args.verify_native,
        )
    except KeyboardInterrupt:
        return 130
    except (OSError, ValueError, TypeError) as exc:
        print(f"khazlai: invalid verify input: {exc}", file=sys.stderr)
        return 2
    return _archive_result(report, args.json)


def _publish_generation(args) -> int:
    from . import generation_store

    try:
        report = generation_store.publish_generation(
            _load_document(args.setup),
            args.store_root,
            args.stage_dir,
            execute=args.execute,
        )
    except KeyboardInterrupt:
        return 130
    except (OSError, ValueError, TypeError) as exc:
        print(f"khazlai: invalid publish input: {exc}", file=sys.stderr)
        return 2
    return _archive_result(report, args.json)


def _verify_store(args) -> int:
    from . import generation_store

    try:
        report = generation_store.verify_store(
            _load_document(args.setup), args.store_root
        )
    except KeyboardInterrupt:
        return 130
    except (OSError, ValueError, TypeError) as exc:
        print(f"khazlai: invalid verify input: {exc}", file=sys.stderr)
        return 2
    return _archive_result(report, args.json)


def _lifecycle_args(args, call):
    report = {
        "schema_version": 1,
        "operation": "lifecycle",
        "status": "interrupted",
        "name": getattr(args, "name", None),
        "errors": [],
    }
    try:
        result = call()
    except KeyboardInterrupt:
        report["status"] = "interrupted"
        report["errors"].append({"path": "", "message": "interrupted"})
        if args.json:
            print(json.dumps(report, indent=2, sort_keys=True))
        return 130
    except (OSError, ValueError, TypeError) as exc:
        print(f"khazlai: invalid input: {exc}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(result, indent=2, sort_keys=True))
    else:
        print(f"{result['operation']}: {result['name']} ({result['status']})")
        if result.get("changed_services"):
            print("  changed: " + ", ".join(result["changed_services"]))
        for impact in result.get("availability_impacts", []):
            print(f"  availability: {impact}")
        if result.get("outside_scope"):
            print("  outside requested scope: " + ", ".join(result["outside_scope"]))
        if result.get("recovery_required"):
            print(
                f"  recovery required: preview khazlai recover --name {result['name']}"
            )
        if result.get("activation_scope"):
            print(
                f"  activation scope: {result['activation_scope']}; "
                "API/model/GPU qualification not established"
            )
        for argv in result.get("commands", []):
            print("  plan: " + shlex.join(argv))
        for item in result.get("conditional_commands", []):
            print(
                "  conditional: " + item["condition"] + ": " + shlex.join(item["argv"])
            )
        for row in result.get("units", []):
            print(
                f"  {row['id']}: {row['unit']} "
                f"{row['load_state']}/{row['active_state']}/{row['sub_state']}"
                f" owned={row['owned']}"
            )
        for error in result["errors"]:
            print(f"  error: {error['path']}: {error['message']}")
        for blocker in result["blockers"]:
            print(f"  blocker: {blocker}")
        for line in result.get("log", []):
            print(f"  {line}")
    if result["status"] in _LIFECYCLE_OK:
        return 0
    if result["status"] == "interrupted":
        return 130
    return 1


def _preflight(args) -> int:
    from . import lifecycle

    return _lifecycle_args(
        args,
        lambda: lifecycle.preflight(_load_document(args.setup), args.store_root),
    )


def _apply(args) -> int:
    from . import lifecycle

    return _lifecycle_args(
        args,
        lambda: lifecycle.apply_stack(
            _load_document(args.setup),
            args.store_root,
            services=args.service or None,
            execute=args.execute,
            timeout=args.timeout,
        ),
    )


def _named_call(args, method):
    return _lifecycle_args(
        args,
        lambda: method(
            args.name,
            execute=args.execute,
            timeout=args.timeout,
        ),
    )


def _rollback(args) -> int:
    from . import lifecycle

    return _named_call(args, lifecycle.rollback_stack)


def _stop(args) -> int:
    from . import lifecycle

    return _lifecycle_args(
        args,
        lambda: lifecycle.stop_stack(
            args.name,
            services=args.service or None,
            execute=args.execute,
            timeout=args.timeout,
        ),
    )


def _recover(args) -> int:
    from . import lifecycle

    return _named_call(args, lifecycle.recover_stack)


def _status(args) -> int:
    from . import lifecycle

    return _lifecycle_args(args, lambda: lifecycle.stack_status(args.name))


def _cache_status(args) -> int:
    from . import cache_observation

    return _lifecycle_args(args, lambda: cache_observation.observe_cache(args.name))


def _logs(args) -> int:
    from . import lifecycle

    return _lifecycle_args(
        args,
        lambda: lifecycle.stack_logs(args.name, args.service, lines=args.lines),
    )


def _check_startup(args) -> int:
    from . import startup

    try:
        manifest = _load_document(args.manifest)
        report = startup.check_startup(
            manifest,
            args.stage_dir,
            execute=args.execute,
            timeout=args.timeout,
        )
    except KeyboardInterrupt:
        print("khazlai: startup check interrupted", file=sys.stderr)
        return 130
    except (OSError, ValueError, TypeError) as exc:
        print(f"khazlai: invalid startup input: {exc}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(report, sort_keys=True))
    else:
        mode = "execute requested" if report["execute"] else "preview"
        print(f"Startup: {report['status']} ({mode})")
        gate = report["artifact_verification"]
        print(f"Artifacts: {gate['status'] if gate else 'not checked'}")
        for command in report["commands"]:
            print(
                f"{command['name']}: rc={command['returncode']} "
                f"output={json.dumps(command['output'])}"
            )
        for error in report["errors"]:
            print(f"{error['path']}: {error['message']}")
        for limitation in report["limitations"]:
            print(f"Not verified: {limitation}")
        print("No runtime validation or promotion performed")
    if report["status"] == "interrupted":
        return 130
    return 0 if report["status"] in ("planned", "startup_passed") else 1


def _doctor(args) -> int:
    from . import doctor

    try:
        os_release = platform.freedesktop_os_release()
    except OSError as exc:
        print(f"khazlai: cannot read os-release: {exc}", file=sys.stderr)
        return 1
    report = doctor.build_report(os_release, platform.release(), shutil.which)
    if args.json:
        print(json.dumps(report, sort_keys=True))
        return 0
    print(f"OS: {report['os']['id'] or '?'} {report['os']['version_id'] or '?'}")
    print(f"Kernel: {report['kernel']}")
    for name, path in report["executables"].items():
        print(f"{name}: {path or 'not found'}")
    print("Support status: not evaluated")
    return 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="khazlai")
    sub = parser.add_subparsers(dest="command", required=True)
    doc = sub.add_parser("doctor", help="report host facts")
    doc.add_argument("--json", action="store_true", help="emit machine-readable JSON")
    doc.set_defaults(func=_doctor)
    pln = sub.add_parser("plan", help="print a read-only build plan")
    pln.add_argument("--profile", required=True)
    pln.add_argument("--source-dir", required=True)
    pln.add_argument("--build-dir", required=True)
    pln.add_argument("--json", action="store_true", help="emit machine-readable JSON")
    pln.set_defaults(func=_plan)
    src = sub.add_parser(
        "verify-source", help="verify a pinned local Git checkout without mutation"
    )
    src.add_argument("--profile", required=True)
    src.add_argument("--source-dir", required=True)
    src.add_argument("--json", action="store_true", help="emit machine-readable JSON")
    src.set_defaults(func=_verify_source)
    art = sub.add_parser(
        "verify-artifacts",
        help="verify pinned ELF artifacts and static dependency closure",
    )
    art.add_argument("--manifest", required=True)
    art.add_argument("--json", action="store_true", help="emit machine-readable JSON")
    art.set_defaults(func=_verify_artifacts)
    stg = sub.add_parser(
        "stage-build",
        help="snapshot pinned source into a new stage and optionally build in a sandbox",
    )
    stg.add_argument("--profile", required=True)
    stg.add_argument("--source-dir", required=True)
    stg.add_argument("--stage-dir", required=True)
    stg.add_argument("--artifact-manifest")
    stg.add_argument("--jobs", type=int, default=1)
    stg.add_argument("--timeout", type=int, default=3600)
    stg.add_argument("--execute", action="store_true", help="run the sandboxed build")
    stg.add_argument("--json", action="store_true", help="emit machine-readable JSON")
    stg.set_defaults(func=_stage_build)
    chk = sub.add_parser(
        "check-startup",
        help="re-verify a stage and optionally run fixed --version checks in a sandbox",
    )
    chk.add_argument("--stage-dir", required=True)
    chk.add_argument("--manifest", required=True)
    chk.add_argument("--timeout", type=int, default=30)
    chk.add_argument(
        "--execute", action="store_true", help="run the sandboxed version checks"
    )
    chk.add_argument("--json", action="store_true", help="emit machine-readable JSON")
    chk.set_defaults(func=_check_startup)
    stk = sub.add_parser(
        "plan-stack",
        help="plan a whole-stack deployment from a caller-owned profile (read-only)",
    )
    stk.add_argument("--profile", required=True)
    stk.add_argument("--json", action="store_true", help="emit machine-readable JSON")
    stk.set_defaults(func=_plan_stack)
    cmp_cmd = sub.add_parser(
        "compare",
        help="compare declared stack profiles with optional service scope (read-only)",
    )
    cmp_cmd.add_argument("--current", required=True)
    cmp_cmd.add_argument("--candidate", required=True)
    cmp_cmd.add_argument(
        "--service",
        action="append",
        metavar="ID",
        help="requested service scope; repeat for multiple services; omit for whole stack",
    )
    cmp_cmd.add_argument(
        "--json", action="store_true", help="emit machine-readable JSON"
    )
    cmp_cmd.set_defaults(func=_compare)
    gen = sub.add_parser(
        "generate",
        help="preview generated stack configuration and units (read-only)",
    )
    gen.add_argument("--setup", required=True)
    gen.add_argument("--store-root", required=True)
    gen.add_argument("--json", action="store_true", help="emit machine-readable JSON")
    gen.set_defaults(func=_generate)
    stg = sub.add_parser(
        "stage-generation",
        help="preview or create an inert staged generation archive",
    )
    stg.add_argument("--setup", required=True)
    stg.add_argument("--store-root", required=True)
    stg.add_argument("--stage-dir", required=True)
    stg.add_argument(
        "--execute",
        action="store_true",
        help="create the private stage archive",
    )
    stg.add_argument("--json", action="store_true", help="emit machine-readable JSON")
    stg.set_defaults(func=_stage_generation)
    vgn = sub.add_parser(
        "verify-generation",
        help="read-only verification of a staged generation archive",
    )
    vgn.add_argument("--setup", required=True)
    vgn.add_argument("--store-root", required=True)
    vgn.add_argument("--stage-dir", required=True)
    vgn.add_argument(
        "--verify-native",
        action="store_true",
        help="additionally verify native artifact manifests and ELF pins",
    )
    vgn.add_argument("--json", action="store_true", help="emit machine-readable JSON")
    vgn.set_defaults(func=_verify_generation)
    pub = sub.add_parser(
        "publish-generation",
        help="publish a verified generation archive into a configuration store",
    )
    pub.add_argument("--setup", required=True)
    pub.add_argument("--store-root", required=True)
    pub.add_argument("--stage-dir", required=True)
    pub.add_argument(
        "--execute",
        action="store_true",
        help="publish the generated configuration",
    )
    pub.add_argument("--json", action="store_true", help="emit machine-readable JSON")
    pub.set_defaults(func=_publish_generation)
    vst = sub.add_parser(
        "verify-store",
        help="read-only verification of a published configuration store",
    )
    vst.add_argument("--setup", required=True)
    vst.add_argument("--store-root", required=True)
    vst.add_argument("--json", action="store_true", help="emit machine-readable JSON")
    vst.set_defaults(func=_verify_store)
    pf = sub.add_parser(
        "preflight", help="read-only checks for the trio and optional CPU utilities"
    )
    pf.add_argument("--setup", required=True)
    pf.add_argument("--store-root", required=True)
    pf.add_argument("--json", action="store_true")
    pf.set_defaults(func=_preflight)
    ap = sub.add_parser(
        "apply", help="apply a published generation to the user session"
    )
    ap.add_argument("--setup", required=True)
    ap.add_argument("--store-root", required=True)
    ap.add_argument("--service", action="append", default=[])
    ap.add_argument("--execute", action="store_true")
    ap.add_argument("--timeout", type=float, default=120)
    ap.add_argument("--json", action="store_true")
    ap.set_defaults(func=_apply)
    for verb, target in (
        ("rollback", _rollback),
        ("recover", _recover),
    ):
        cmd = sub.add_parser(verb)
        cmd.add_argument("--name", required=True)
        cmd.add_argument("--execute", action="store_true")
        cmd.add_argument("--timeout", type=float, default=120)
        cmd.add_argument("--json", action="store_true")
        cmd.set_defaults(func=target)
    stp = sub.add_parser("stop")
    stp.add_argument("--name", required=True)
    stp.add_argument("--service", action="append", default=[])
    stp.add_argument("--execute", action="store_true")
    stp.add_argument("--timeout", type=float, default=120)
    stp.add_argument("--json", action="store_true")
    stp.set_defaults(func=_stop)
    st = sub.add_parser("status")
    st.add_argument("--name", required=True)
    st.add_argument("--json", action="store_true")
    st.set_defaults(func=_status)
    cs = sub.add_parser("cache-status")
    cs.add_argument("--name", required=True)
    cs.add_argument("--json", action="store_true")
    cs.set_defaults(func=_cache_status)
    lg = sub.add_parser("logs")
    lg.add_argument("--name", required=True)
    lg.add_argument("--service", required=True)
    lg.add_argument("--lines", type=int, default=100)
    lg.add_argument("--json", action="store_true")
    lg.set_defaults(func=_logs)
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
