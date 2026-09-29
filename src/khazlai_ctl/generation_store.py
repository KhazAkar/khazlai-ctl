import errno
import os
import stat
import uuid
from contextlib import ExitStack

from . import generation_archive as archive
from . import generation_stage
from . import store_integrity as integrity
from . import store_layout as layout
from .generation import generate_stack
from .generation_checks import _utf8
from .stack_schema import _fail, _path
from .store_io import StoreError, load_rename_noreplace

STORE_LIMITATIONS = [
    "Configuration store publishes inert definitions only; nothing is registered, activated or cut over.",
    "Templates are not discovered as systemd or Quadlet units; explicit promotion is not implemented.",
    "Payloads, models, secrets, SELinux labels, GPU readiness and runtime behaviour remain unqualified.",
    "Typed settings are carried verbatim; their runtime effect and tuning remain unmeasured.",
    "The cooperative advisory lock is a point-in-time guarantee; same-UID or hostile-root actors and later edits are not prevented.",
    "Retained transaction workspaces are never cleaned automatically; retry reuses only fully verified objects.",
    "Per-directory atomicity only; a multi-service switch is not an atomic cutover.",
    "No history renderer, GC or deletion; older renderings are not forward-compatible evidence.",
]

_FAILURES = (
    OSError,
    ValueError,
    TypeError,
    RuntimeError,
    archive.ArchiveError,
    StoreError,
)


def _report(operation, store_root, stage_dir, bundle, execute):
    published = bundle["status"] == "generated_unverified"
    return {
        "schema_version": 1,
        "operation": operation,
        "status": "pending",
        "name": bundle["name"] if published else None,
        "store_root": store_root,
        "generation_id": bundle["generation_id"],
        "execute": execute,
        "stage_dir": stage_dir,
        "archive_verified": False,
        "store_verified": False,
        "store_created": False,
        "writes_files": False,
        "generation_published": False,
        "initialization_dir": None,
        "transaction_dir": None,
        "services": [],
        "created_revisions": [],
        "reused_revisions": [],
        "catalog_path": layout.catalog_path(bundle) if published else None,
        "files": layout.stored_index(bundle) if published else [],
        "errors": [],
        "blockers": list(bundle["blockers"]),
        "runtime_verified": False,
        "payloads_verified": False,
        "deployment_ready": False,
        "promotes": False,
        "selection_changed": False,
        "limitations": list(STORE_LIMITATIONS),
    }


def _blocked(report, path, message):
    report["status"] = "blocked"
    report["errors"].append({"path": path, "message": message})
    return report


def _failed(report, path, message):
    report["status"] = "failed"
    report["errors"].append({"path": path, "message": message})
    return report


def _interrupted(report, label):
    report["status"] = "interrupted"
    report["errors"].append({"path": label, "message": "interrupted"})
    report["store_verified"] = False
    return report


def _split(path):
    parent, _, leaf = path.rpartition("/")
    return parent or "/", leaf


def _check_overlap(store_root, stage_dir, references):
    if stage_dir is not None and (
        store_root == stage_dir
        or store_root.startswith(stage_dir + "/")
        or stage_dir.startswith(store_root + "/")
    ):
        _fail("store_root overlaps stage_dir")
    for ref in references:
        if (
            store_root == ref
            or store_root.startswith(ref + "/")
            or ref.startswith(store_root + "/")
        ):
            _fail("store_root overlaps a declared reference path")


def _open_existing_root(parent_fd, leaf):
    before = os.stat(leaf, dir_fd=parent_fd, follow_symlinks=False)
    if not stat.S_ISDIR(before.st_mode):
        raise archive.ArchiveError("store root is not a directory")
    fd = os.open(leaf, archive._DIR_FLAGS, dir_fd=parent_fd)
    try:
        if archive.fingerprint(os.fstat(fd)) != archive.fingerprint(before):
            raise archive.ArchiveError("store root changed on open")
        archive.check_dir(fd, "store root")
    except BaseException:
        os.close(fd)
        raise
    return fd


def _actions_for(bundle):
    return [
        {
            "id": service["id"],
            "revision": service["revision"],
            "path": layout.revision_dir(bundle, service),
            "action": "create",
        }
        for service in sorted(bundle["services"], key=lambda i: i["id"])
    ]


def _bootstrap(parent_fd, parent_path, leaf, rename, report):
    temp = ".khazlai-store-" + uuid.uuid4().hex
    os.mkdir(temp, 0o700, dir_fd=parent_fd)
    report["writes_files"] = True
    report["initialization_dir"] = (
        parent_path + "/" + temp if parent_path != "/" else "/" + temp
    )
    tfd = os.open(temp, archive._DIR_FLAGS, dir_fd=parent_fd)
    try:
        os.fchmod(tfd, 0o700)
        archive.check_dir(tfd, "initialization dir")
        for ns in (layout.TRANSACTIONS, "services", "stacks"):
            child = archive.mkdir_child(tfd, ns)
            try:
                os.fsync(child)
            finally:
                os.close(child)
        archive.write_blob(tfd, layout.LOCK_NAME, b"")
        archive.write_blob(tfd, layout.MARKER_NAME, layout.MARKER_BYTES)
        os.fsync(tfd)
        rename(parent_fd, temp, parent_fd, leaf)
        report["store_created"] = True
        report["initialization_dir"] = None
        os.fsync(parent_fd)
        if archive.dir_identity(report["store_root"]) != archive.fingerprint(
            os.fstat(tfd)
        ):
            raise archive.ArchiveError("store root path rebound during bootstrap")
    finally:
        os.close(tfd)


def _write_group(dir_fd, expected):
    files, directories = integrity.group_children(expected)
    for name in sorted(files):
        content, mode = files[name]
        archive.write_blob(dir_fd, name, content, mode=mode)
    for name in sorted(directories):
        with integrity.checked_directory(dir_fd, (name,), create=True) as child:
            _write_group(child, directories[name])
    os.fsync(dir_fd)


def _execute_publish(
    report,
    bundle,
    stage_dir,
    manifest_bytes,
    blobs,
    root_fd,
    rename,
    actions,
):
    groups, (_stack_parts, stack_expected) = integrity.expected_groups(bundle)
    with integrity.checked_directory(root_fd, (layout.TRANSACTIONS,)) as txn_parent:
        if txn_parent is None:
            raise archive.ArchiveError("transactions dir missing")
        txn_name = uuid.uuid4().hex
        os.mkdir(txn_name, 0o700, dir_fd=txn_parent)
        report["writes_files"] = True
        report["transaction_dir"] = report["store_root"] + "/.transactions/" + txn_name
        txn_fd = os.open(txn_name, archive._DIR_FLAGS, dir_fd=txn_parent)
        try:
            os.fchmod(txn_fd, 0o700)
            archive.check_dir(txn_fd, "transaction workspace")
            archive.write_blob(txn_fd, "source-archive.json", manifest_bytes)
            os.fsync(txn_fd)
            os.fsync(txn_parent)
            for service in sorted(bundle["services"], key=lambda item: item["id"]):
                action = next(a for a in actions if a["id"] == service["id"])
                if action["action"] != "create":
                    continue
                expected = groups[service["id"]][1]
                with ExitStack() as group_stack:
                    group = archive.mkdir_child(txn_fd, "service-" + service["id"])
                    group_stack.callback(os.close, group)
                    _write_group(group, expected)
                    proofs = []
                    group_name = "service-" + service["id"]
                    if not integrity.check_group(
                        root_fd,
                        (".transactions", txn_name, group_name),
                        expected,
                        proofs,
                    ):
                        raise archive.ArchiveError("prepared revision group missing")
                    dest_parts = (
                        "services",
                        bundle["name"],
                        service["id"],
                    )
                    with integrity.checked_directory(
                        root_fd, dest_parts, create=True
                    ) as dest:
                        rename(
                            txn_fd,
                            group_name,
                            dest,
                            service["revision"],
                        )
                        report["created_revisions"].append(
                            {
                                "id": service["id"],
                                "revision": service["revision"],
                            }
                        )
                        os.fsync(dest)
                        os.fsync(txn_fd)
            service_proofs = []
            for service in bundle["services"]:
                parts, expected = groups[service["id"]]
                if not integrity.check_group(root_fd, parts, expected, service_proofs):
                    raise archive.ArchiveError("published revision failed verification")
            integrity.recheck_proofs(root_fd, service_proofs)
            with ExitStack() as stack_res:
                stack_group = archive.mkdir_child(txn_fd, "stack")
                stack_res.callback(os.close, stack_group)
                _write_group(stack_group, stack_expected)
                proofs = []
                if not integrity.check_group(
                    root_fd,
                    (".transactions", txn_name, "stack"),
                    stack_expected,
                    proofs,
                ):
                    raise archive.ArchiveError("prepared stack group missing")
                with integrity.checked_directory(
                    root_fd,
                    ("stacks", bundle["name"]),
                    create=True,
                ) as dest:
                    integrity.recheck_proofs(root_fd, service_proofs + proofs)
                    generation_stage._verify_archive(stage_dir, manifest_bytes, blobs)
                    rename(
                        txn_fd,
                        "stack",
                        dest,
                        bundle["generation_id"],
                    )
                    report["generation_published"] = True
                    os.fsync(dest)
                    os.fsync(txn_fd)
        finally:
            os.close(txn_fd)


def _leaf_present(parent_fd, leaf):
    try:
        os.stat(leaf, dir_fd=parent_fd, follow_symlinks=False)
        return True
    except FileNotFoundError:
        return False


def publish_generation(
    setup: dict, store_root: str, stage_dir: str, *, execute: bool = False
) -> dict:
    if not isinstance(execute, bool):
        raise TypeError("execute must be a boolean")
    _path(store_root, "store_root")
    _path(stage_dir, "stage_dir")
    _utf8(store_root, "store_root")
    _utf8(stage_dir, "stage_dir")
    report = None
    try:
        bundle = generate_stack(setup, store_root)
        report = _report("publish_generation", store_root, stage_dir, bundle, execute)
        if bundle["status"] != "generated_unverified":
            report["status"] = "blocked"
            return report
        normalized = generation_stage._normalized_setup(bundle)
        references = generation_stage._reference_paths(normalized)
        _check_overlap(store_root, stage_dir, references)
        generation_stage._check_overlap(stage_dir, store_root, references)
        manifest_bytes, _ = generation_stage._expected_manifest(bundle)
        blobs = generation_stage._blobs(bundle)
        rename = None
        if execute:
            try:
                rename = load_rename_noreplace()
            except StoreError as exc:
                return _blocked(report, store_root, str(exc))
        try:
            generation_stage._verify_archive(stage_dir, manifest_bytes, blobs)
        except _FAILURES as exc:
            return _failed(report, stage_dir, str(exc))
        report["archive_verified"] = True
        parent, leaf = _split(store_root)
        try:
            with archive.managed_dir(parent) as parent_fd:
                if not _leaf_present(parent_fd, leaf):
                    if not execute:
                        report["status"] = "planned"
                        report["services"] = _actions_for(bundle)
                        return report
                    try:
                        _bootstrap(parent_fd, parent, leaf, rename, report)
                    except OSError as exc:
                        if exc.errno == errno.EEXIST:
                            return _blocked(
                                report,
                                store_root,
                                "store root appeared during bootstrap",
                            )
                        raise
                root_fd = _open_existing_root(parent_fd, leaf)
                try:
                    leaf_fp = archive.fingerprint(
                        os.stat(
                            leaf,
                            dir_fd=parent_fd,
                            follow_symlinks=False,
                        )
                    )
                    root_fp = archive.fingerprint(os.fstat(root_fd))
                    if leaf_fp != root_fp:
                        raise archive.ArchiveError("store root identity changed")
                    integrity.inspect_root(root_fd)
                    lock_fd, lock_fp = integrity.lock_root(root_fd, execute)
                    try:
                        integrity.inspect_root(root_fd)
                        actions, catalog_ok = integrity.inspect_all(root_fd, bundle)
                        report["services"] = actions
                        report["reused_revisions"] = [
                            {
                                "id": a["id"],
                                "revision": a["revision"],
                            }
                            for a in actions
                            if a["action"] == "reuse"
                        ]
                        integrity.finish_locked(
                            store_root, root_fd, root_fp, lock_fd, lock_fp
                        )
                        if catalog_ok:
                            report["generation_published"] = True
                            report["store_verified"] = True
                            report["status"] = (
                                "published_configuration" if execute else "planned"
                            )
                            return report
                        if not execute:
                            report["status"] = "planned"
                            return report
                        _execute_publish(
                            report,
                            bundle,
                            stage_dir,
                            manifest_bytes,
                            blobs,
                            root_fd,
                            rename,
                            actions,
                        )
                        final_actions, catalog_ok = integrity.inspect_all(
                            root_fd, bundle
                        )
                        if not catalog_ok or any(
                            action["action"] != "reuse" for action in final_actions
                        ):
                            raise archive.ArchiveError(
                                "published store selection is incomplete"
                            )
                        integrity.finish_locked(
                            store_root,
                            root_fd,
                            root_fp,
                            lock_fd,
                            lock_fp,
                        )
                        report["store_verified"] = True
                        report["status"] = "published_configuration"
                        return report
                    finally:
                        os.close(lock_fd)
                finally:
                    os.close(root_fd)
        except BlockingIOError:
            return _blocked(report, store_root, "store lock is busy")
        except archive.ArchiveError as exc:
            return _failed(report, store_root, str(exc))
        except OSError as exc:
            return _failed(report, store_root, str(exc))
    except KeyboardInterrupt:
        if report is None:
            raise
        return _interrupted(report, store_root)


def verify_store(setup: dict, store_root: str, *, renderer_versions=None) -> dict:
    _path(store_root, "store_root")
    _utf8(store_root, "store_root")
    report = None
    try:
        bundle = generate_stack(setup, store_root, renderer_versions=renderer_versions)
        report = _report("verify_store", store_root, None, bundle, False)
        if bundle["status"] != "generated_unverified":
            report["status"] = "blocked"
            return report
        normalized = generation_stage._normalized_setup(bundle)
        for ref in generation_stage._reference_paths(normalized):
            if (
                store_root == ref
                or store_root.startswith(ref + "/")
                or ref.startswith(store_root + "/")
            ):
                _fail("store_root overlaps a declared reference path")
        parent, leaf = _split(store_root)
        try:
            with archive.managed_dir(parent) as parent_fd:
                try:
                    root_fd = _open_existing_root(parent_fd, leaf)
                except FileNotFoundError:
                    return _failed(report, store_root, "store root missing")
                try:
                    leaf_fp = archive.fingerprint(
                        os.stat(
                            leaf,
                            dir_fd=parent_fd,
                            follow_symlinks=False,
                        )
                    )
                    root_fp = archive.fingerprint(os.fstat(root_fd))
                    if leaf_fp != root_fp:
                        raise archive.ArchiveError("store root identity changed")
                    integrity.inspect_root(root_fd)
                    lock_fd, lock_fp = integrity.lock_root(root_fd, False)
                    try:
                        actions, catalog_ok = integrity.inspect_all(root_fd, bundle)
                        report["services"] = actions
                        report["reused_revisions"] = [
                            {
                                "id": a["id"],
                                "revision": a["revision"],
                            }
                            for a in actions
                            if a["action"] == "reuse"
                        ]
                        if not catalog_ok or any(
                            a["action"] == "create" for a in actions
                        ):
                            return _failed(
                                report,
                                store_root,
                                "store content drifted",
                            )
                        integrity.finish_locked(
                            store_root,
                            root_fd,
                            root_fp,
                            lock_fd,
                            lock_fp,
                        )
                        report["store_verified"] = True
                        report["generation_published"] = True
                        report["status"] = "store_verified"
                        return report
                    finally:
                        os.close(lock_fd)
                except BlockingIOError:
                    return _blocked(report, store_root, "store lock is busy")
                except (archive.ArchiveError, OSError) as exc:
                    return _failed(report, store_root, str(exc))
                finally:
                    os.close(root_fd)
        except FileNotFoundError:
            return _failed(report, store_root, "store root missing")
        except (archive.ArchiveError, OSError) as exc:
            return _failed(report, store_root, str(exc))
    except KeyboardInterrupt:
        if report is None:
            raise
        return _interrupted(report, store_root)
