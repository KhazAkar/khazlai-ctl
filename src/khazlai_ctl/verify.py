import hashlib
import os
import stat
import subprocess
from pathlib import Path

from .plan import validate_profile


class VerificationError(Exception):
    pass


def _git(source: Path, *args: str, codes: tuple[int, ...] = (0,)) -> str:
    env = {
        key: value for key, value in os.environ.items() if not key.startswith("GIT_")
    }
    env.update(
        {
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_ATTR_NOSYSTEM": "1",
            "GIT_NO_LAZY_FETCH": "1",
            "GIT_TERMINAL_PROMPT": "0",
            "LC_ALL": "C",
        }
    )
    argv = [
        "git",
        "--no-optional-locks",
        "--no-replace-objects",
        "-c",
        "core.fsmonitor=false",
        "-c",
        "core.untrackedCache=false",
        "-c",
        "core.trustctime=true",
        "-c",
        "core.checkStat=default",
        "-c",
        "core.ignoreStat=false",
        "-c",
        f"core.hooksPath={os.devnull}",
        "-c",
        f"core.attributesFile={os.devnull}",
        "-C",
        str(source),
        *args,
    ]
    try:
        result = subprocess.run(
            argv,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=False,
            timeout=10,
            check=False,
            shell=False,
            env=env,
        )
    except subprocess.TimeoutExpired as exc:
        raise VerificationError("Git inspection timed out") from exc
    except OSError as exc:
        raise VerificationError("Git is unavailable or could not run") from exc
    if result.returncode not in codes:
        raise VerificationError(f"git {args[0]} failed (exit {result.returncode})")
    return os.fsdecode(result.stdout)


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise VerificationError(message)


def _blob_hash(path: Path, mode: str) -> str:
    info = path.lstat()
    if mode == "120000":
        _require(
            stat.S_ISLNK(info.st_mode), "tracked file type differs from the pinned tree"
        )
        data = os.readlink(os.fsencode(path))
        return hashlib.sha1(
            f"blob {len(data)}\0".encode() + data, usedforsecurity=False
        ).hexdigest()
    _require(
        stat.S_ISREG(info.st_mode), "tracked file type differs from the pinned tree"
    )
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        _require(
            stat.S_ISREG(info.st_mode), "tracked file type differs from the pinned tree"
        )
        _require(
            bool(info.st_mode & stat.S_IXUSR) == (mode == "100755"),
            "tracked executable mode differs from the pinned tree",
        )
        digest = hashlib.sha1(f"blob {info.st_size}\0".encode(), usedforsecurity=False)
        remaining = info.st_size
        while remaining:
            chunk = stream.read(min(remaining, 1024 * 1024))
            _require(bool(chunk), "tracked file size changed during inspection")
            digest.update(chunk)
            remaining -= len(chunk)
        _require(not stream.read(1), "tracked file size changed during inspection")
    return digest.hexdigest()


def _check_tree(source: Path, tree: str) -> None:
    try:
        for entry in tree.split("\0"):
            if not entry:
                continue
            metadata, separator, filename = entry.partition("\t")
            fields = metadata.split()
            _require(bool(separator) and len(fields) == 3, "invalid pinned tree entry")
            mode, kind, expected = fields
            _require(
                kind == "blob" and mode in ("100644", "100755", "120000"),
                "unsupported pinned tree entry",
            )
            relative = Path(filename)
            _require(
                bool(relative.parts)
                and not relative.is_absolute()
                and ".." not in relative.parts,
                "invalid pinned tree path",
            )
            _require(
                all(not (source / parent).is_symlink() for parent in relative.parents),
                "tracked directory was replaced by a symlink",
            )
            actual = _blob_hash(source / relative, mode)
            _require(actual == expected, "tracked content differs from the pinned tree")
    except OSError as exc:
        raise VerificationError("cannot read tracked source content") from exc


def verify_source(manifest: dict, source_dir: str) -> dict:
    validate_profile(manifest)
    source = Path(source_dir)
    if not source.is_absolute():
        raise ValueError("source dir must be absolute")
    try:
        source = source.resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        raise ValueError("source dir must be an existing directory") from exc
    if not source.is_dir():
        raise ValueError("source dir must be an existing directory")
    report = {
        "schema_version": 1,
        "operation": "verify_source",
        "channel": manifest["channel"],
        "source": dict(manifest["source"]),
        "source_dir": str(source),
        "observed": {"root": None, "commit": None, "tag_commit": None},
        "checks": [],
        "status": "failed",
        "promotes": False,
        "limitations": [
            "local checkout inspection only; upstream provenance and signatures are not verified",
            "point-in-time observation; concurrent edits and future changes are not prevented",
            "toolchain, hardware, build outputs and loader dependencies are not verified",
        ],
    }
    checks = report["checks"]
    observed = report["observed"]
    step = "worktree_root"
    try:
        root = _git(source, "rev-parse", "--show-toplevel").removesuffix("\n")
        observed["root"] = root
        _require(root == str(source), "source dir must be the Git worktree root")
        checks.append(
            {
                "name": step,
                "status": "passed",
                "detail": "Git worktree root matches source dir",
            }
        )

        step = "checkout_features"
        unsupported = _git(
            source,
            "config",
            "--includes",
            "--null",
            "--name-only",
            "--get-regexp",
            r"^(filter\..*\.(clean|smudge|process)|extensions\.partialclone|remote\..*\.promisor|core\.sparsecheckout)$",
            codes=(0, 1),
        )
        _require(
            not unsupported,
            "configured content filters, partial clones and sparse checkouts are unsupported",
        )
        entries = _git(source, "ls-files", "--stage", "-z")
        _require(
            not any(entry.startswith("160000 ") for entry in entries.split("\0")),
            "submodules are unsupported",
        )
        flags = _git(source, "ls-files", "-v", "-z")
        _require(
            all(entry.startswith("H ") for entry in flags.split("\0") if entry),
            "masked or unmerged index entries are unsupported",
        )
        checks.append(
            {
                "name": step,
                "status": "passed",
                "detail": "checkout has no unsupported inspection features",
            }
        )

        step = "head_commit"
        commit = _git(source, "rev-parse", "--verify", "HEAD^{commit}").strip()
        observed["commit"] = commit
        _require(
            commit == manifest["source"]["commit"],
            "HEAD does not match the pinned commit",
        )
        checks.append(
            {
                "name": step,
                "status": "passed",
                "detail": "HEAD matches the pinned commit",
            }
        )

        step = "release_tag"
        if manifest["channel"] == "release":
            tag_commit = _git(
                source,
                "rev-parse",
                "--verify",
                f"refs/tags/{manifest['source']['tag']}^{{commit}}",
            ).strip()
            observed["tag_commit"] = tag_commit
            _require(
                tag_commit == commit,
                "release tag does not resolve to the pinned commit",
            )
            checks.append(
                {
                    "name": step,
                    "status": "passed",
                    "detail": "release tag resolves to the pinned commit",
                }
            )
        else:
            checks.append(
                {
                    "name": step,
                    "status": "skipped",
                    "detail": "nightly profiles do not carry a release tag",
                }
            )

        step = "clean_checkout"
        status = _git(
            source,
            "status",
            "--porcelain=v1",
            "-z",
            "--untracked-files=all",
            "--ignored=matching",
            "--ignore-submodules=none",
        )
        _require(
            not status, "checkout contains staged, unstaged, untracked or ignored files"
        )
        tree = _git(
            source, "ls-tree", "-r", "-z", "--full-tree", manifest["source"]["commit"]
        )
        _check_tree(source, tree)
        checks.append(
            {
                "name": step,
                "status": "passed",
                "detail": "tracked content matches pinned tree; no staged, unstaged, untracked or ignored files",
            }
        )
    except VerificationError as exc:
        checks.append({"name": step, "status": "failed", "detail": str(exc)})
    else:
        report["status"] = "verified"
    return report
