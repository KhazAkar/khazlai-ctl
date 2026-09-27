import posixpath
import re
from pathlib import Path

from .artifact_manifest import validate_artifact_manifest
from .elf_reader import ArtifactError, inspect_elf

_NAME = re.compile(r"[A-Za-z0-9_+.~-]+")
_ORIGIN = re.compile(r"\$(?:\{ORIGIN\}|ORIGIN(?![A-Za-z0-9_]))")


def _require(condition, message):
    if not condition:
        raise ArtifactError(message)


def _runpath(item: dict) -> list:
    elf = item["elf"]
    _require(
        elf["rpath"] is None,
        "DT_RPATH is unsupported; use DT_RUNPATH or explicit library_path",
    )
    if elf["runpath"] is None:
        return []
    origin = str(Path(item["resolved_path"]).parent)
    result = []
    for component in elf["runpath"].split(":"):
        expanded = _ORIGIN.sub(lambda _match: origin, component)
        _require(
            bool(component)
            and expanded.startswith("/")
            and "$" not in expanded
            and not any(c in expanded for c in ("\0", "\n", "\r")),
            "unsupported or relative DT_RUNPATH component",
        )
        result.append(posixpath.normpath(expanded))
    return result


def _compatible(consumer: dict, dependency: dict) -> None:
    _require(
        dependency["elf"]["type"] == "ET_DYN",
        "dependency is not a shared ELF object",
    )
    _require(
        all(
            consumer["elf"][key] == dependency["elf"][key]
            for key in ("class", "little_endian", "machine")
        ),
        "dependency ELF architecture does not match its consumer",
    )


def _pinned(path: Path, pinned: dict) -> dict:
    resolved = str(Path(path).resolve(strict=True))
    _require(resolved in pinned, "dependency resolves to an unpinned file")
    item = pinned[resolved]
    _require(
        Path(path).parent.resolve() == Path(resolved).parent,
        "cross-directory library symlinks are unsupported",
    )
    return item


def _resolve(name: str, directories: list, pinned: dict) -> dict:
    _require(
        isinstance(name, str)
        and bool(_NAME.fullmatch(name))
        and name not in (".", ".."),
        "unsupported DT_NEEDED name",
    )
    for directory in directories:
        _require(
            not (Path(directory) / "glibc-hwcaps").exists(),
            "hardware-capability library directories are unsupported",
        )
        candidate = Path(directory) / name
        try:
            return _pinned(candidate, pinned)
        except FileNotFoundError:
            continue
    raise ArtifactError(f"unresolved dependency: {name}")


def verify_artifacts(manifest: dict) -> dict:
    validate_artifact_manifest(manifest)
    report = {
        "schema_version": 1,
        "operation": "verify_artifacts",
        "resolution_policy": "explicit_library_path_then_object_runpath",
        "entrypoints": list(manifest["entrypoints"]),
        "library_path": list(manifest["library_path"]),
        "artifacts": [],
        "errors": [],
        "status": "failed",
        "runtime_verified": False,
        "promotes": False,
        "limitations": [
            "static dependency closure under the declared search policy only; no binary or loader is executed",
            "host loader cache, default directories, preloads, hardware-capability selection, dlopen and symbol-version compatibility are not verified",
            "hash pins do not establish source-build provenance, upstream authenticity or hardware support",
            "point-in-time observation; concurrent edits and future changes are not prevented",
        ],
    }
    pinned: dict[str, dict] = {}
    by_path: dict[str, dict] = {}
    selected: dict[str, str] = {}
    sonames: dict[str, str] = {}
    current = None
    try:
        for record in manifest["files"]:
            current = record["path"]
            item: dict = {
                **record,
                **inspect_elf(record["path"], record["sha256"]),
                "dependencies": [],
                "interpreter_path": None,
            }
            _require(
                item["resolved_path"] not in pinned,
                "duplicate canonical artifact path",
            )
            pinned[item["resolved_path"]] = item
            by_path[item["path"]] = item
            report["artifacts"].append(item)
        for entrypoint in manifest["entrypoints"]:
            current = entrypoint
            _require(
                by_path[entrypoint]["executable"],
                "entrypoint is not executable",
            )
        for item in report["artifacts"]:
            current = item["path"]
            soname = item["elf"]["soname"]
            if soname is not None:
                _require(
                    bool(_NAME.fullmatch(soname)) and soname not in (".", ".."),
                    "unsupported DT_SONAME",
                )
                owner = sonames.setdefault(soname, item["resolved_path"])
                _require(
                    owner == item["resolved_path"],
                    "ambiguous SONAME on different files",
                )
        for item in report["artifacts"]:
            current = item["path"]
            directories = [*manifest["library_path"], *_runpath(item)]
            for needed in item["elf"]["needed"]:
                dep = _resolve(needed, directories, pinned)
                _compatible(item, dep)
                _require(
                    needed not in sonames or sonames[needed] == dep["resolved_path"],
                    "dependency name conflicts with a pinned SONAME",
                )
                chosen = selected.setdefault(needed, dep["resolved_path"])
                _require(
                    chosen == dep["resolved_path"],
                    "conflicting resolutions for a dependency name",
                )
                item["dependencies"].append(
                    {"needed": needed, "path": dep["resolved_path"]}
                )
            interp = item["elf"]["interpreter"]
            if interp is not None:
                _require(
                    interp.startswith("/")
                    and interp == posixpath.normpath(interp)
                    and not any(c in interp for c in ("\0", "\n", "\r", ":", "$")),
                    "unsupported PT_INTERP path",
                )
                target = Path(interp)
                resolved = str(target.resolve(strict=True))
                _require(
                    resolved in pinned,
                    "interpreter resolves to an unpinned file",
                )
                dep = pinned[resolved]
                if dep["elf"]["rpath"] is not None or dep["elf"]["runpath"] is not None:
                    _require(
                        target.parent.resolve() == Path(resolved).parent,
                        "cross-directory interpreter symlinks are unsupported",
                    )
                _compatible(item, dep)
                item["interpreter_path"] = resolved
        report["status"] = "verified"
    except ArtifactError as exc:
        report["errors"].append({"path": current, "message": str(exc)})
    except (OSError, RuntimeError):
        report["errors"].append(
            {
                "path": current,
                "message": "cannot inspect declared artifact or dependency",
            }
        )
    return report
