import os
import stat
from contextlib import ExitStack, contextmanager

from . import generation_archive as archive
from . import store_layout as layout


def directory_identity(entry):
    return (entry.st_dev, entry.st_ino, entry.st_mode, entry.st_uid)


@contextmanager
def checked_directory(root_fd, parts, *, create=False):
    with ExitStack() as held:
        current = root_fd
        bindings = []
        device = os.fstat(root_fd).st_dev
        for name in parts:
            try:
                before = os.stat(name, dir_fd=current, follow_symlinks=False)
            except FileNotFoundError:
                if not create:
                    current = None
                    break
                child = archive.mkdir_child(current, name)
                held.callback(os.close, child)
                os.fsync(child)
                os.fsync(current)
                before = os.fstat(child)
            else:
                child = os.open(name, archive._DIR_FLAGS, dir_fd=current)
                held.callback(os.close, child)
                if archive.fingerprint(os.fstat(child)) != archive.fingerprint(before):
                    raise archive.ArchiveError("directory changed during open")
            entry = archive.check_dir(child, name)
            if entry.st_dev != device:
                raise archive.ArchiveError("store path crosses filesystems")
            bindings.append((current, name, child, directory_identity(entry)))
            current = child
        yield current
        for parent, name, child, identity in bindings:
            if (
                directory_identity(os.stat(name, dir_fd=parent, follow_symlinks=False))
                != identity
            ):
                raise archive.ArchiveError("store directory binding changed")
            if directory_identity(archive.check_dir(child, name)) != identity:
                raise archive.ArchiveError("opened store directory changed")


def expected_groups(bundle):
    grouped = layout.revision_files(bundle)
    groups = {}
    for service in bundle["services"]:
        revision_prefix = (
            f"services/{bundle['name']}/{service['id']}/{service['revision']}/"
        )
        expected = {}
        for entry in grouped.get(service["id"], []):
            if entry["rel"].startswith(revision_prefix):
                expected[entry["name"]] = (
                    entry["content"].encode("utf-8"),
                    int(entry["mode"], 8),
                )
        groups[service["id"]] = (
            (
                "services",
                bundle["name"],
                service["id"],
                service["revision"],
            ),
            expected,
        )
    stack_parts = (
        "stacks",
        bundle["name"],
        bundle["generation_id"],
    )
    stack_expected = {
        entry["name"]: (entry["content"].encode("utf-8"), int(entry["mode"], 8))
        for entry in layout.stack_files(bundle)
    }
    stack_expected[layout.CATALOG_NAME] = (layout.catalog_bytes(bundle), 0o600)
    return groups, (stack_parts, stack_expected)


def _read_expected(dir_fd, name, content, mode):
    data, fp = archive.read_regular(
        dir_fd, name, expected_size=len(content), owned_mode=mode
    )
    if data != content:
        raise archive.ArchiveError(f"{name} content mismatch")
    return fp


def group_children(expected):
    files = {}
    directories = {}
    for path, value in expected.items():
        parts = path.split("/")
        if any(part in ("", ".", "..") for part in parts):
            raise archive.ArchiveError("invalid relative store path")
        name, separator, rest = path.partition("/")
        if separator:
            directories.setdefault(name, {})[rest] = value
        else:
            files[name] = value
    if files.keys() & directories.keys():
        raise archive.ArchiveError("store file/directory collision")
    return files, directories


def check_group(root_fd, parts, expected, proofs):
    files, directories = group_children(expected)
    with checked_directory(root_fd, parts) as leaf:
        if leaf is None:
            return False
        before = archive.fingerprint(os.fstat(leaf))
        names = set(files) | set(directories)
        archive.check_names(leaf, names, "store group")
        file_fps = {}
        for name in sorted(files):
            content, mode = files[name]
            file_fps[name] = _read_expected(leaf, name, content, mode)
        for name in sorted(directories):
            if not check_group(root_fd, (*parts, name), directories[name], proofs):
                raise archive.ArchiveError("nested store directory missing")
            file_fps[name] = archive.fingerprint(
                os.stat(name, dir_fd=leaf, follow_symlinks=False)
            )
        for name, fp in file_fps.items():
            archive.restat(leaf, name, fp)
        archive.check_names(leaf, names, "store group")
        if archive.fingerprint(os.fstat(leaf)) != before:
            raise archive.ArchiveError("store directory changed")
    proofs.append((tuple(parts), before, file_fps))
    return True


def recheck_proofs(root_fd, proofs):
    for parts, dir_fp, file_fps in proofs:
        with checked_directory(root_fd, list(parts)) as leaf:
            if leaf is None:
                raise archive.ArchiveError("verified store path disappeared")
            if archive.fingerprint(os.fstat(leaf)) != dir_fp:
                raise archive.ArchiveError("store directory changed")
            archive.check_names(leaf, set(file_fps), "store group")
            for name, fp in file_fps.items():
                archive.restat(leaf, name, fp)


def inspect_all(root_fd, bundle):
    groups, (stack_parts, stack_expected) = expected_groups(bundle)
    proofs = []
    actions = []
    missing = []
    for service in sorted(bundle["services"], key=lambda item: item["id"]):
        parts, expected = groups[service["id"]]
        complete = check_group(root_fd, parts, expected, proofs)
        action = "reuse" if complete else "create"
        if not complete:
            missing.append(service["id"])
        actions.append(
            {
                "id": service["id"],
                "revision": service["revision"],
                "path": layout.revision_dir(bundle, service),
                "action": action,
            }
        )
    catalog_ok = check_group(root_fd, stack_parts, stack_expected, proofs)
    if catalog_ok and missing:
        raise archive.ArchiveError(
            "catalog exists but revisions are missing: " + ", ".join(missing)
        )
    recheck_proofs(root_fd, proofs)
    return actions, catalog_ok


def inspect_root(root_fd):
    root_fp = archive.fingerprint(os.fstat(root_fd))
    archive.check_dir(root_fd, "store root")
    archive.check_names(root_fd, layout.ROOT_NAMES, "store root")
    data, _ = archive.read_regular(
        root_fd,
        layout.MARKER_NAME,
        expected_size=len(layout.MARKER_BYTES),
        owned_mode=0o600,
    )
    if data != layout.MARKER_BYTES:
        raise archive.ArchiveError("store marker mismatch")
    for name in (layout.TRANSACTIONS, "services", "stacks"):
        with checked_directory(root_fd, (name,)) as child:
            if child is None:
                raise archive.ArchiveError(f"{name} missing")
    return root_fp


def lock_root(root_fd, exclusive):
    entry = os.stat(layout.LOCK_NAME, dir_fd=root_fd, follow_symlinks=False)
    if not stat.S_ISREG(entry.st_mode):
        raise archive.ArchiveError(".lock is not a regular file")
    before = archive.fingerprint(entry)
    fd = os.open(layout.LOCK_NAME, archive._READ_FLAGS, dir_fd=root_fd)
    try:
        opened = os.fstat(fd)
        if archive.fingerprint(opened) != before:
            raise archive.ArchiveError(".lock changed before open")
        if opened.st_uid != os.geteuid():
            raise archive.ArchiveError(".lock has wrong owner")
        if stat.S_IMODE(opened.st_mode) != 0o600:
            raise archive.ArchiveError(".lock has wrong mode")
        if opened.st_nlink != 1 or opened.st_size != 0:
            raise archive.ArchiveError(".lock has wrong shape")
        import fcntl

        fcntl.flock(
            fd,
            (fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH) | fcntl.LOCK_NB,
        )
        return fd, before
    except BaseException:
        os.close(fd)
        raise


def finish_locked(store_root, root_fd, root_fp, lock_fd, lock_fp):
    archive.restat(root_fd, layout.LOCK_NAME, lock_fp)
    if archive.fingerprint(os.fstat(lock_fd)) != lock_fp:
        raise archive.ArchiveError(".lock changed")
    inspect_root(root_fd)
    if archive.fingerprint(os.fstat(root_fd)) != root_fp:
        raise archive.ArchiveError("store root changed")
    again = archive.open_dir(store_root)
    try:
        if archive.fingerprint(os.fstat(again)) != root_fp:
            raise archive.ArchiveError("store root path rebound")
    finally:
        os.close(again)
