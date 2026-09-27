import hashlib
import os
import stat
from pathlib import Path

from .verify import _check_tree, _git


class SnapshotError(Exception):
    pass


def _require(condition, message):
    if not condition:
        raise SnapshotError(message)


def _tree_entries(tree):
    entries = []
    for entry in tree.split("\0"):
        if not entry:
            continue
        metadata, separator, filename = entry.partition("\t")
        fields = metadata.split()
        _require(
            bool(separator) and len(fields) == 3,
            "invalid pinned tree entry",
        )
        mode, kind, _hash = fields
        _require(
            kind == "blob" and mode in ("100644", "100755", "120000"),
            "unsupported pinned tree entry",
        )
        relative = Path(filename)
        _require(
            bool(relative.parts)
            and not relative.is_absolute()
            and ".." not in relative.parts
            and ".git" not in relative.parts,
            "invalid pinned tree path",
        )
        entries.append((relative, mode))
    return entries


def _ensure_parents(destination, relative):
    current = destination
    for component in relative.parent.parts:
        current = current / component
        _require(
            not current.is_symlink(),
            "tracked directory was replaced by a symlink",
        )
        current.mkdir(mode=0o700, exist_ok=True)
        _require(current.is_dir(), "tracked parent is not a directory")


def _copy_file(source, relative, mode, destination):
    out = destination / relative
    fd = os.open(source / relative, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        _require(
            stat.S_ISREG(info.st_mode),
            "tracked file type differs from the pinned tree",
        )
        _require(
            bool(info.st_mode & stat.S_IXUSR) == (mode == "100755"),
            "tracked executable mode differs from the pinned tree",
        )
        remaining = info.st_size
        with open(out, "xb") as target:
            while remaining:
                chunk = stream.read(min(remaining, 1024 * 1024))
                _require(bool(chunk), "tracked file size changed during snapshot")
                target.write(chunk)
                remaining -= len(chunk)
            _require(not stream.read(1), "tracked file size changed during snapshot")
    out.chmod(0o755 if mode == "100755" else 0o644)


def _copy_link(source, relative, destination):
    info = (source / relative).lstat()
    _require(
        stat.S_ISLNK(info.st_mode),
        "tracked file type differs from the pinned tree",
    )
    target = os.readlink(os.fsencode(source / relative))
    _require(
        not os.path.isabs(os.fsdecode(target)),
        "absolute symlink targets are unsupported",
    )
    os.symlink(target, destination / relative)


def snapshot_source(profile: dict, source: Path, destination: Path) -> None:
    tree = _git(
        source,
        "ls-tree",
        "-r",
        "-z",
        "--full-tree",
        profile["source"]["commit"],
    )
    entries = _tree_entries(tree)
    for relative, _mode in entries:
        for parent in relative.parents:
            _require(
                not (source / parent).is_symlink(),
                "tracked directory was replaced by a symlink",
            )
    destination.mkdir(mode=0o700, parents=False, exist_ok=False)
    links = []
    for relative, mode in entries:
        _ensure_parents(destination, relative)
        if mode == "120000":
            _copy_link(source, relative, destination)
            links.append(relative)
        else:
            _copy_file(source, relative, mode, destination)
    root = destination.resolve()
    for relative in links:
        resolved = (destination / relative).resolve(strict=True)
        _require(
            resolved.is_relative_to(root),
            "symlink escapes the snapshot root",
        )
    _check_tree(destination, tree)


def hash_regular_file(path: Path) -> str:
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        _require(stat.S_ISREG(info.st_mode), "build output is not a regular file")
        digest = hashlib.sha256()
        remaining = info.st_size
        while remaining:
            chunk = stream.read(min(remaining, 1024 * 1024))
            _require(bool(chunk), "build output changed during inspection")
            digest.update(chunk)
            remaining -= len(chunk)
        _require(not stream.read(1), "build output changed during inspection")
        after = os.fstat(stream.fileno())
        _require(
            (
                after.st_dev,
                after.st_ino,
                after.st_size,
                after.st_mtime_ns,
                after.st_ctime_ns,
                after.st_mode,
            )
            == (
                info.st_dev,
                info.st_ino,
                info.st_size,
                info.st_mtime_ns,
                info.st_ctime_ns,
                info.st_mode,
            ),
            "build output changed during inspection",
        )
    stat_result = path.stat()
    _require(
        (stat_result.st_dev, stat_result.st_ino) == (info.st_dev, info.st_ino),
        "build output changed during inspection",
    )
    return digest.hexdigest()
