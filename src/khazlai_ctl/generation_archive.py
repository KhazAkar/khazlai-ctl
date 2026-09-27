import os
import stat
from contextlib import contextmanager

_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
_READ_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
_WRITE_FLAGS = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC
_CHUNK = 1 << 20


class ArchiveError(Exception):
    pass


def _components(path):
    return [part for part in path.split("/") if part]


def open_dir(path):
    current = os.open("/", _DIR_FLAGS)
    try:
        for part in _components(path):
            nxt = os.open(part, _DIR_FLAGS, dir_fd=current)
            os.close(current)
            current = nxt
    except BaseException:
        os.close(current)
        raise
    return current


def fingerprint(entry):
    return (
        entry.st_dev,
        entry.st_ino,
        entry.st_size,
        entry.st_mtime_ns,
        entry.st_ctime_ns,
        entry.st_mode,
        entry.st_uid,
        entry.st_nlink,
    )


def check_dir(fd, label):
    entry = os.fstat(fd)
    if not stat.S_ISDIR(entry.st_mode):
        raise ArchiveError(f"{label} is not a directory")
    if entry.st_uid != os.geteuid():
        raise ArchiveError(f"{label} is not owned by this user")
    if stat.S_IMODE(entry.st_mode) != 0o700:
        raise ArchiveError(f"{label} has wrong permissions")
    return entry


def mkdir_child(parent_fd, name):
    os.mkdir(name, 0o700, dir_fd=parent_fd)
    fd = os.open(name, _DIR_FLAGS, dir_fd=parent_fd)
    try:
        os.fchmod(fd, 0o700)
    except BaseException:
        os.close(fd)
        raise
    return fd


def write_blob(dir_fd, name, content, *, mode=0o600):
    fd = os.open(name, _WRITE_FLAGS, mode, dir_fd=dir_fd)
    try:
        view = memoryview(content)
        while view:
            written = os.write(fd, view)
            if written <= 0:
                raise ArchiveError("file write made no progress")
            view = view[written:]
        os.fchmod(fd, mode)
        os.fsync(fd)
    finally:
        os.close(fd)


def read_regular(
    dir_fd,
    name,
    *,
    expected_size=None,
    max_size=None,
    private=False,
    owned_mode=None,
):
    entry = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
    if not stat.S_ISREG(entry.st_mode):
        raise ArchiveError(f"{name} is not a regular file")
    if stat.S_IMODE(entry.st_mode) & 0o6000:
        raise ArchiveError(f"{name} has setuid/setgid bits")
    if entry.st_nlink != 1:
        raise ArchiveError(f"{name} has unexpected hardlinks")
    if expected_size is not None and entry.st_size != expected_size:
        raise ArchiveError(f"{name} has unexpected size")
    if max_size is not None and entry.st_size > max_size:
        raise ArchiveError(f"{name} exceeds the size limit")
    if private and (
        entry.st_uid != os.geteuid() or stat.S_IMODE(entry.st_mode) != 0o600
    ):
        raise ArchiveError(f"{name} is not a private file")
    if owned_mode is not None and (
        entry.st_uid != os.geteuid() or stat.S_IMODE(entry.st_mode) != owned_mode
    ):
        raise ArchiveError(f"{name} has wrong ownership or mode")
    before = fingerprint(entry)
    fd = os.open(name, _READ_FLAGS, dir_fd=dir_fd)
    try:
        opened = os.fstat(fd)
        if fingerprint(opened) != before:
            raise ArchiveError(f"{name} changed before open completed")
        if not stat.S_ISREG(opened.st_mode):
            raise ArchiveError(f"{name} is not a regular file")
        limit = entry.st_size
        chunks = []
        remaining = limit
        while remaining > 0:
            chunk = os.read(fd, min(_CHUNK, remaining))
            if not chunk:
                raise ArchiveError(f"{name} truncated during read")
            chunks.append(chunk)
            remaining -= len(chunk)
        if os.read(fd, 1):
            raise ArchiveError(f"{name} grew during read")
        if fingerprint(os.fstat(fd)) != before:
            raise ArchiveError(f"{name} changed during read")
        restat(dir_fd, name, before)
        return b"".join(chunks), before
    finally:
        os.close(fd)


def read_blob(dir_fd, name, expected_size):
    return read_regular(dir_fd, name, expected_size=expected_size, private=True)


def check_names(dir_fd, expected, label):
    found = set()
    with os.scandir(dir_fd) as entries:
        for entry in entries:
            if entry.name not in expected:
                raise ArchiveError(f"unexpected entry in {label}: {entry.name!r}")
            found.add(entry.name)
    if found != expected:
        missing = sorted(expected - found)
        raise ArchiveError(f"missing entries in {label}: {missing!r}")


def restat(dir_fd, name, before):
    after = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
    if fingerprint(after) != before:
        raise ArchiveError(f"{name} changed during verification")


def dir_identity(path):
    fd = open_dir(path)
    try:
        return fingerprint(os.fstat(fd))
    finally:
        os.close(fd)


@contextmanager
def managed_dir(path):
    fd = open_dir(path)
    try:
        yield fd
    finally:
        os.close(fd)
