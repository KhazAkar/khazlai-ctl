import fcntl
import json
import os
import re
import stat
import uuid
from contextlib import ExitStack, contextmanager

from . import generation_archive as archive
from . import store_integrity as integrity
from . import store_layout as layout
from .stack_schema import _path
from .store_io import load_rename_noreplace
from .unit_text import BIFROST_SERVICE_OVERRIDE

MARKER_NAME = ".khazlai-session.json"
LOCK_NAME = ".lock"
PENDING_NAME = "pending.json"
GENERATION_KIND = "khazlai-session-generation"
PENDING_KIND = "khazlai_pending"
NAMESPACE = "khazlai"
SELECTION_LINKS = (".current", ".previous")
TEMP_SELECTION = (".current-new", ".previous-new")
GATEWAY_DROPIN = BIFROST_SERVICE_OVERRIDE
_HEX64 = re.compile(r"[0-9a-f]{64}\Z")
_TMP_SUFFIX = re.compile(r"\.tmp-[0-9a-f]{32}\Z")


def generation_name(bundle):
    return bundle["generation_id"]


def check_generation_id(generation_id):
    if not isinstance(generation_id, str) or not _HEX64.fullmatch(generation_id):
        raise archive.ArchiveError("invalid generation id")


def unit_files(bundle):
    content = {f["path"]: f["content"] for f in bundle["files"]}
    files = {}
    for service in bundle["services"]:
        filename = service["definition"].rsplit("/", 1)[-1]
        files[filename] = content[service["definition"]]
        if service["component"] in ("bifrost", "localai", "valkey"):
            files[service["unit"] + ".safety.conf"] = service["service_override"]
    target = f"khazlai-{bundle['name']}.target"
    target_path = next(
        f["path"] for f in bundle["files"] if f["path"].endswith(".target")
    )
    files[target] = content[target_path]
    return files


def recorded_bundle(record):
    from .generation import LEGACY_RENDERER_VERSIONS, generate_stack

    version = record.get("schema_version")
    if type(version) is not int or version not in (1, 2):
        raise archive.ArchiveError("unsupported session generation record version")
    if version == 1:
        components = {
            service["component"] for service in record["resolved_setup"]["services"]
        }
        renderers = {
            key: LEGACY_RENDERER_VERSIONS[key] for key in {"generation", *components}
        }
    else:
        renderers = record.get("renderer_versions")
        if not isinstance(renderers, dict):
            raise archive.ArchiveError("recorded renderer versions missing")
    return generate_stack(
        record["resolved_setup"], record["store_root"], renderer_versions=renderers
    )


def record_bytes(bundle, *, schema_version=2):
    from .generation import LEGACY_RENDERER_VERSIONS, select_renderer_versions

    if type(schema_version) is not int or schema_version not in (1, 2):
        raise archive.ArchiveError("unsupported session record schema version")
    raw_versions = bundle.get("renderer_versions")
    if not isinstance(raw_versions, dict):
        raise archive.ArchiveError("invalid bundle renderer versions")
    components = {entry["component"] for entry in bundle["services"]}
    try:
        renderers = select_renderer_versions(components, raw_versions)
    except (ValueError, TypeError) as exc:
        raise archive.ArchiveError("invalid bundle renderer versions") from exc
    record = {
        "kind": GENERATION_KIND,
        "schema_version": schema_version,
        "generation_id": bundle["generation_id"],
        "store_root": bundle["store_root"],
        "resolved_setup": bundle["resolved_setup"],
        "service_revisions": {s["id"]: s["revision"] for s in bundle["services"]},
    }
    if schema_version == 2:
        record["renderer_versions"] = renderers
    else:
        legacy = {
            key: LEGACY_RENDERER_VERSIONS[key] for key in {"generation", *components}
        }
        if renderers != legacy:
            raise archive.ArchiveError("bundle does not match legacy renderer versions")
    return layout.canonical(record)


def marker_bytes(name, store_root):
    return layout.canonical(
        {
            "kind": "khazlai_session_deployment",
            "schema_version": 1,
            "stack": name,
            "store_root": store_root,
            "uid": os.geteuid(),
        }
    )


def pending_bytes(document):
    return layout.canonical(document)


def _pending_schema(document):
    if not isinstance(document, dict):
        raise archive.ArchiveError("pending record is not a document")
    expected = {
        "kind": str,
        "schema_version": int,
        "old": (str, type(None)),
        "old_previous": (str, type(None)),
        "new": str,
        "touched": list,
        "prior_active": list,
        "new_links": list,
    }
    if set(document) != set(expected):
        raise archive.ArchiveError("pending record keys mismatch")
    for key, types in expected.items():
        if not isinstance(document[key], types) or isinstance(document[key], bool):
            raise archive.ArchiveError(f"pending.{key} has wrong type")
    if document["kind"] != PENDING_KIND or document["schema_version"] != 1:
        raise archive.ArchiveError("pending record kind mismatch")
    for key in ("old", "old_previous", "new"):
        value = document[key]
        if value is not None and not _HEX64.fullmatch(value):
            raise archive.ArchiveError("pending generation id invalid")
    for key in ("touched", "prior_active"):
        if not all(
            isinstance(s, str) and re.fullmatch(r"[a-z0-9][a-z0-9-]*", s)
            for s in document[key]
        ):
            raise archive.ArchiveError("pending service id invalid")
        if len(set(document[key])) != len(document[key]):
            raise archive.ArchiveError("pending service ids duplicated")
    for filename in document["new_links"]:
        if (
            not isinstance(filename, str)
            or "/" in filename
            or filename.startswith(".")
            or not filename.endswith((".service", ".container", ".target", ".conf"))
        ):
            raise archive.ArchiveError("pending link name invalid")
    if len(set(document["new_links"])) != len(document["new_links"]):
        raise archive.ArchiveError("pending link names duplicated")
    return document


def read_pending(dir_fd):
    try:
        data, _ = archive.read_regular(
            dir_fd, PENDING_NAME, max_size=1 << 20, owned_mode=0o600
        )
    except FileNotFoundError:
        return None
    try:
        document = json.loads(data)
    except (ValueError, UnicodeDecodeError) as exc:
        raise archive.ArchiveError("pending record malformed") from exc
    return _pending_schema(document)


def publish_pending(dir_fd, document):
    _pending_schema(document)
    try:
        os.stat(PENDING_NAME, dir_fd=dir_fd, follow_symlinks=False)
    except FileNotFoundError:
        pass
    else:
        raise archive.ArchiveError("pending record already exists")
    temp = PENDING_NAME + ".tmp-" + uuid.uuid4().hex
    archive.write_blob(dir_fd, temp, pending_bytes(document))
    load_rename_noreplace()(dir_fd, temp, dir_fd, PENDING_NAME)
    os.fsync(dir_fd)


def clear_pending(dir_fd, expected):
    data, fingerprint = archive.read_regular(
        dir_fd, PENDING_NAME, max_size=1 << 20, owned_mode=0o600
    )
    if json.loads(data) != expected:
        raise archive.ArchiveError("pending record changed before completion")
    archive.restat(dir_fd, PENDING_NAME, fingerprint)
    os.unlink(PENDING_NAME, dir_fd=dir_fd)
    os.fsync(dir_fd)


def _check_selection_link(dir_fd, name):
    try:
        entry = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
    except FileNotFoundError:
        return None
    if not stat.S_ISLNK(entry.st_mode) or entry.st_uid != os.geteuid():
        raise archive.ArchiveError(f"{name} is not an owned link")
    target = os.readlink(name, dir_fd=dir_fd)
    if (
        not target.startswith("generations/")
        or not _HEX64.fullmatch(target.rsplit("/", 1)[-1])
        or target.count("/") != 1
    ):
        raise archive.ArchiveError(f"{name} target invalid")
    return target.rsplit("/", 1)[-1]


def selection(root_fd):
    return (
        _check_selection_link(root_fd, ".current"),
        _check_selection_link(root_fd, ".previous"),
    )


def switch_selection(root_fd, link, generation_id):
    if link not in SELECTION_LINKS:
        raise archive.ArchiveError("unknown selection link")
    before = _check_selection_link(root_fd, link)
    if generation_id is not None:
        check_generation_id(generation_id)
    temp = "." + link.lstrip(".") + "-new"
    leftover = _check_selection_link(root_fd, temp)
    if leftover is not None:
        pending = read_pending(root_fd)
        if pending is None or leftover not in {
            pending["old"],
            pending["new"],
            pending["old_previous"],
        }:
            raise archive.ArchiveError("unrecognized temporary selection")
        os.unlink(temp, dir_fd=root_fd)
    if generation_id is None:
        if before is not None:
            os.unlink(link, dir_fd=root_fd)
            os.fsync(root_fd)
        return
    if before == generation_id:
        return
    os.symlink(f"generations/{generation_id}", temp, dir_fd=root_fd)
    temporary = archive.fingerprint(
        os.stat(temp, dir_fd=root_fd, follow_symlinks=False)
    )
    try:
        if _check_selection_link(root_fd, link) != before:
            raise archive.ArchiveError("selection changed before replacement")
        os.rename(temp, link, src_dir_fd=root_fd, dst_dir_fd=root_fd)
        os.fsync(root_fd)
    finally:
        try:
            archive.restat(root_fd, temp, temporary)
        except FileNotFoundError:
            pass
        else:
            os.unlink(temp, dir_fd=root_fd)


def _allowed_root_name(name):
    if name in {
        MARKER_NAME,
        LOCK_NAME,
        PENDING_NAME,
        "generations",
        ".current",
        ".previous",
    }:
        return True
    return name in TEMP_SELECTION or (
        name.startswith(PENDING_NAME + ".tmp-") and _TMP_SUFFIX.search(name)
    )


def inspect_session_root(root_fd):
    entry = archive.check_dir(root_fd, "session root")
    names = set()
    with os.scandir(root_fd) as scan:
        for item in scan:
            if not _allowed_root_name(item.name):
                raise archive.ArchiveError(f"unexpected session entry {item.name}")
            names.add(item.name)
            if item.name in TEMP_SELECTION:
                _check_selection_link(root_fd, item.name)
    if names.intersection(TEMP_SELECTION) and PENDING_NAME not in names:
        raise archive.ArchiveError("temporary selection without recovery journal")
    return archive.fingerprint(entry)


def marker_document(root_fd):
    data, _ = archive.read_regular(
        root_fd, MARKER_NAME, max_size=4096, owned_mode=0o600
    )
    try:
        doc = json.loads(data)
    except (ValueError, UnicodeDecodeError) as exc:
        raise archive.ArchiveError("session marker malformed") from exc
    if (
        not isinstance(doc, dict)
        or doc.get("kind") != "khazlai_session_deployment"
        or doc.get("schema_version") != 1
        or not isinstance(doc.get("stack"), str)
        or not isinstance(doc.get("store_root"), str)
        or doc.get("uid") != os.geteuid()
    ):
        raise archive.ArchiveError("session marker mismatch")
    try:
        _path(doc["store_root"], "recorded store root")
    except (ValueError, TypeError) as exc:
        raise archive.ArchiveError("session store path invalid") from exc
    if data != marker_bytes(doc["stack"], doc["store_root"]):
        raise archive.ArchiveError("session marker fields differ")
    return doc


def verify_marker(root_fd, name, store_root):
    doc = marker_document(root_fd)
    if doc["stack"] != name:
        raise archive.ArchiveError("session marker stack mismatch")
    if store_root is not None and doc["store_root"] != store_root:
        raise archive.ArchiveError("session marker store mismatch")
    return doc["store_root"]


def _ns_dir(root_fd, parts, create=False, mkdir_mode=0o700):
    device = os.fstat(root_fd).st_dev
    held = []
    current = root_fd
    try:
        for part in parts:
            try:
                entry = os.stat(part, dir_fd=current, follow_symlinks=False)
            except FileNotFoundError:
                if not create:
                    for fd in held:
                        os.close(fd)
                    return None
                os.mkdir(part, mkdir_mode, dir_fd=current)
                entry = os.stat(part, dir_fd=current, follow_symlinks=False)
            if not stat.S_ISDIR(entry.st_mode):
                raise archive.ArchiveError(f"{part} is not a directory")
            if entry.st_uid != os.geteuid():
                raise archive.ArchiveError(f"{part} has wrong owner")
            if stat.S_IMODE(entry.st_mode) & 0o022:
                raise archive.ArchiveError(f"{part} is group/world writable")
            if entry.st_dev != device:
                raise archive.ArchiveError(f"{part} crosses filesystems")
            fd = os.open(part, archive._DIR_FLAGS, dir_fd=current)
            held.append(fd)
            if archive.fingerprint(os.fstat(fd)) != archive.fingerprint(entry):
                raise archive.ArchiveError(f"{part} changed during open")
            current = fd
        leaf = held.pop()
        for fd in held:
            os.close(fd)
        return leaf
    except BaseException:
        for fd in held:
            os.close(fd)
        raise


def _lock_fd(root_fd, exclusive):
    entry = os.stat(LOCK_NAME, dir_fd=root_fd, follow_symlinks=False)
    if not stat.S_ISREG(entry.st_mode):
        raise archive.ArchiveError(".lock is not a regular file")
    if stat.S_IMODE(entry.st_mode) != 0o600:
        raise archive.ArchiveError(".lock has wrong mode")
    if entry.st_nlink != 1:
        raise archive.ArchiveError(".lock has extra links")
    fd = os.open(LOCK_NAME, archive._READ_FLAGS, dir_fd=root_fd)
    if archive.fingerprint(os.fstat(fd)) != archive.fingerprint(entry):
        os.close(fd)
        raise archive.ArchiveError(".lock changed during open")
    try:
        if entry.st_uid != os.geteuid():
            raise archive.ArchiveError(".lock has wrong owner")
        fcntl.flock(
            fd,
            (fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH) | fcntl.LOCK_NB,
        )
    except BaseException:
        os.close(fd)
        raise
    return fd


def _bootstrap_session(ns_fd, name, store_root, rename):
    temp = ".session-" + uuid.uuid4().hex
    os.mkdir(temp, 0o700, dir_fd=ns_fd)
    tfd = os.open(temp, archive._DIR_FLAGS, dir_fd=ns_fd)
    try:
        os.fchmod(tfd, 0o700)
        child = archive.mkdir_child(tfd, "generations")
        os.fsync(child)
        os.close(child)
        archive.write_blob(tfd, LOCK_NAME, b"")
        archive.write_blob(tfd, MARKER_NAME, marker_bytes(name, store_root))
        os.fsync(tfd)
        rename(ns_fd, temp, ns_fd, name)
        os.fsync(ns_fd)
    finally:
        os.close(tfd)


@contextmanager
def session_handle(
    runtime,
    name,
    *,
    store_root=None,
    create=False,
    exclusive=False,
    rename=None,
):
    with ExitStack() as held:
        runtime_fd = archive.open_dir(runtime)
        held.callback(os.close, runtime_fd)
        runtime_identity = integrity.directory_identity(os.fstat(runtime_fd))
        ns = held.enter_context(
            integrity.checked_directory(runtime_fd, (NAMESPACE,), create=create)
        )
        if ns is None:
            yield None
            return
        try:
            os.stat(name, dir_fd=ns, follow_symlinks=False)
        except FileNotFoundError:
            if not create:
                yield None
                return
            _bootstrap_session(ns, name, store_root, rename)
        root_fd = held.enter_context(integrity.checked_directory(ns, (name,)))
        archive.check_dir(root_fd, "session root")
        inspect_session_root(root_fd)
        resolved_store = verify_marker(root_fd, name, store_root)
        lock_fd = _lock_fd(root_fd, exclusive)
        held.callback(os.close, lock_fd)
        pending = read_pending(root_fd)
        current, previous = selection(root_fd)
        state = {
            "runtime": runtime,
            "name": name,
            "runtime_identity": runtime_identity,
            "root_identity": integrity.directory_identity(os.fstat(root_fd)),
            "lock_identity": archive.fingerprint(os.fstat(lock_fd)),
            "runtime_fd": runtime_fd,
            "root_fd": root_fd,
            "lock_fd": lock_fd,
            "store_root": resolved_store,
            "pending": pending,
            "current": current,
            "previous": previous,
        }
        try:
            yield state
        finally:
            verify_handle(state)


def verify_handle(state):
    runtime_fd = archive.open_dir(state["runtime"])
    try:
        if (
            integrity.directory_identity(os.fstat(runtime_fd))
            != state["runtime_identity"]
        ):
            raise archive.ArchiveError("runtime directory binding changed")
        with integrity.checked_directory(
            runtime_fd, (NAMESPACE, state["name"])
        ) as root:
            if (
                root is None
                or integrity.directory_identity(os.fstat(root))
                != state["root_identity"]
            ):
                raise archive.ArchiveError("session directory binding changed")
            verify_marker(root, state["name"], state["store_root"])
            archive.restat(root, LOCK_NAME, state["lock_identity"])
            inspect_session_root(root)
    finally:
        os.close(runtime_fd)


def session_link_paths(runtime, name, bundle):
    systemd_dir = f"{runtime}/systemd/user"
    containers_dir = f"{runtime}/containers/systemd"
    links = {}
    target_name = f"khazlai-{name}.target"
    for service in bundle["services"]:
        filename = service["definition"].rsplit("/", 1)[-1]
        if service["component"] in ("bifrost", "localai", "valkey"):
            links[f"{containers_dir}/{filename}"] = filename
            links[f"{systemd_dir}/{service['unit']}.d/zz-khazlai.conf"] = (
                service["unit"] + ".safety.conf"
            )
        else:
            links[f"{systemd_dir}/{filename}"] = filename
    links[f"{systemd_dir}/{target_name}"] = target_name
    return links


def link_target(runtime, name, filename):
    return f"{runtime}/{NAMESPACE}/{name}/.current/{filename}"


def _registration_dirs(runtime_fd):
    systemd = _ns_dir(runtime_fd, ("systemd", "user"), True)
    containers = _ns_dir(runtime_fd, ("containers", "systemd"), True)
    return systemd, containers


def verify_registration(runtime, name, bundle):
    links = session_link_paths(runtime, name, bundle)
    for link_path, filename in sorted(links.items()):
        parent, _, leaf = link_path.rpartition("/")
        parent_fd = archive.open_dir(parent)
        try:
            entry = os.stat(leaf, dir_fd=parent_fd, follow_symlinks=False)
            if not stat.S_ISLNK(entry.st_mode) or entry.st_uid != os.geteuid():
                raise archive.ArchiveError(f"foreign registration entry {link_path}")
            if os.readlink(leaf, dir_fd=parent_fd) != link_target(
                runtime, name, filename
            ):
                raise archive.ArchiveError(f"registration link drifted: {link_path}")
            parent_entry = os.fstat(parent_fd)
            if parent_entry.st_uid != os.geteuid() or parent_entry.st_mode & 0o022:
                raise archive.ArchiveError("registration parent ownership differs")
            if integrity.directory_identity(
                os.stat(parent, follow_symlinks=False)
            ) != integrity.directory_identity(parent_entry):
                raise archive.ArchiveError("registration parent binding changed")
        finally:
            os.close(parent_fd)


def create_links(runtime, name, bundle, first):
    links = session_link_paths(runtime, name, bundle)
    runtime_fd = archive.open_dir(runtime)
    try:
        with ExitStack() as held:
            created = []
            for link_path, filename in sorted(links.items()):
                parts = link_path.removeprefix(runtime + "/").split("/")[:-1]
                parent = _ns_dir(runtime_fd, parts, True)
                held.callback(os.close, parent)
                leaf = link_path.rsplit("/", 1)[-1]
                target = link_target(runtime, name, filename)
                try:
                    os.symlink(target, leaf, dir_fd=parent)
                    os.fsync(parent)
                    created.append(filename)
                except FileExistsError:
                    entry = os.stat(leaf, dir_fd=parent, follow_symlinks=False)
                    if (
                        first
                        or not stat.S_ISLNK(entry.st_mode)
                        or entry.st_uid != os.geteuid()
                        or os.readlink(leaf, dir_fd=parent) != target
                    ):
                        raise archive.ArchiveError(
                            f"foreign registration link: {link_path}"
                        )
            return sorted(created)
    finally:
        os.close(runtime_fd)


def remove_owned_links(runtime, name, bundle, filenames):
    links = session_link_paths(runtime, name, bundle)
    allowed = {
        filename: link_target(runtime, name, filename) for filename in links.values()
    }
    for filename in filenames:
        if filename not in allowed:
            raise archive.ArchiveError(f"unknown registration name {filename}")
        parent_path = next(
            path.rsplit("/", 1)[0] for path, fname in links.items() if fname == filename
        )
        leaf = next(
            path.rsplit("/", 1)[-1]
            for path, fname in links.items()
            if fname == filename
        )
        try:
            parent = archive.open_dir(parent_path)
        except FileNotFoundError:
            continue
        try:
            try:
                entry = os.stat(leaf, dir_fd=parent, follow_symlinks=False)
            except FileNotFoundError:
                continue
            if (
                stat.S_ISLNK(entry.st_mode)
                and entry.st_uid == os.geteuid()
                and os.readlink(leaf, dir_fd=parent) == allowed[filename]
            ):
                os.unlink(leaf, dir_fd=parent)
                os.fsync(parent)
            else:
                raise archive.ArchiveError(f"foreign registration link: {filename}")
        finally:
            os.close(parent)


def prepare_generation(root_fd, bundle, rename):
    files = unit_files(bundle)
    expected = {
        **{k: v.encode("utf-8") for k, v in files.items()},
        "record.json": record_bytes(bundle),
    }
    generation_id = bundle["generation_id"]
    check_generation_id(generation_id)
    with integrity.checked_directory(root_fd, ("generations",), create=True) as parent:
        with integrity.checked_directory(
            root_fd, ("generations", generation_id)
        ) as existing:
            if existing is not None:
                record = load_generation_record(root_fd, generation_id)
                expected["record.json"] = record_bytes(
                    bundle, schema_version=record["schema_version"]
                )
                names = set(expected)
                archive.check_names(existing, names, "generation")
                for filename, content in expected.items():
                    mode = 0o600 if filename == "record.json" else 0o644
                    data, _ = archive.read_regular(
                        existing,
                        filename,
                        expected_size=len(content),
                        owned_mode=mode,
                    )
                    if data != content:
                        raise archive.ArchiveError(
                            "existing generation content differs"
                        )
                return False
        temp = ".txn-" + uuid.uuid4().hex
        os.mkdir(temp, 0o700, dir_fd=parent)
        tfd = os.open(temp, archive._DIR_FLAGS, dir_fd=parent)
        try:
            os.fchmod(tfd, 0o700)
            for filename in sorted(expected):
                archive.write_blob(
                    tfd,
                    filename,
                    expected[filename],
                    mode=0o600 if filename == "record.json" else 0o644,
                )
            os.fsync(tfd)
            rename(parent, temp, parent, generation_id)
            os.fsync(parent)
            return True
        finally:
            os.close(tfd)


def load_generation_record(root_fd, generation_id):
    check_generation_id(generation_id)
    with integrity.checked_directory(root_fd, ("generations", generation_id)) as leaf:
        if leaf is None:
            raise archive.ArchiveError("generation record missing")
        data, _ = archive.read_regular(
            leaf, "record.json", max_size=1 << 20, owned_mode=0o600
        )
        try:
            record = json.loads(data)
        except (ValueError, UnicodeDecodeError) as exc:
            raise archive.ArchiveError("generation record malformed") from exc
        if (
            not isinstance(record, dict)
            or record.get("kind") != GENERATION_KIND
            or record.get("generation_id") != generation_id
        ):
            raise archive.ArchiveError("generation record mismatch")
        marker = marker_document(root_fd)
        try:
            bundle = recorded_bundle(record)
        except (ValueError, TypeError, KeyError) as exc:
            raise archive.ArchiveError("generation setup malformed") from exc
        if (
            bundle["name"] != marker["stack"]
            or record["store_root"] != marker["store_root"]
        ):
            raise archive.ArchiveError("generation does not belong to session")
        if bundle["status"] != "generated_unverified":
            raise archive.ArchiveError("recorded generation no longer supported")
        if data != record_bytes(bundle, schema_version=record["schema_version"]):
            raise archive.ArchiveError("generation record bytes differ")
        expected = {
            **{
                name: content.encode("utf-8")
                for name, content in unit_files(bundle).items()
            },
            "record.json": data,
        }
        archive.check_names(leaf, set(expected), "generation")
        proofs = {}
        for name, content in expected.items():
            actual, proofs[name] = archive.read_regular(
                leaf,
                name,
                expected_size=len(content),
                owned_mode=0o600 if name == "record.json" else 0o644,
            )
            if actual != content:
                raise archive.ArchiveError(f"generation definition drifted: {name}")
        for name, fingerprint in proofs.items():
            archive.restat(leaf, name, fingerprint)
        return record
