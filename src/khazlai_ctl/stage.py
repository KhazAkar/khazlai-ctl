import json
import os
import posixpath
import shutil
import stat
import subprocess
import time
from pathlib import Path

from . import artifacts, plan
from .artifact_manifest import validate_artifact_manifest
from .build_sandbox import (
    BUILD_OUTPUT_LIMIT,
    OutputLimitError,
    run_build_command,
    sandbox_prefix,
)
from .stage_snapshot import SnapshotError, hash_regular_file, snapshot_source
from .verify import VerificationError, verify_source

LIMITATIONS = [
    "build isolation is not a VM or CPU/RAM resource quota; the host toolchain is not pinned",
    "snapshot excludes Git metadata; Git-dependent version discovery may be unavailable",
    "observed output hashes are not trusted pins; reference-build hashes are not portable expectations",
    "static verification is not runtime qualification or authorization to promote",
]

_OUTPUTS = ("llama-server", "llama-bench")


def _input_path(name, value):
    if not (
        isinstance(value, str)
        and value.startswith("/")
        and value == posixpath.normpath(value)
        and not any(char in value for char in ("\0", "\n", "\r"))
    ):
        raise ValueError(f"{name} must be an absolute normalized path")
    return value


def _save_report(report, stage):
    temporary = stage / ".report.json.tmp"
    with open(temporary, "x") as stream:
        json.dump(report, stream, sort_keys=True, indent=2)
    os.replace(temporary, stage / "report.json")


def _check_outputs(build_dir: Path) -> None:
    for name in _OUTPUTS:
        output = build_dir / "bin" / name
        info = output.lstat()
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
            raise SnapshotError("build output is not a regular file")
        if not info.st_mode & 0o111:
            raise SnapshotError("build output is not executable")
        if not output.resolve().is_relative_to(build_dir.resolve()):
            raise SnapshotError("build output escapes the build directory")


def stage_build(
    profile: dict,
    source_dir: str,
    stage_dir: str,
    *,
    artifact_manifest: dict | None = None,
    execute: bool = False,
    jobs: int = 1,
    timeout: int = 3600,
) -> dict:
    plan.validate_profile(profile)
    if not isinstance(execute, bool):
        raise TypeError("execute must be a boolean")
    if not isinstance(jobs, int) or isinstance(jobs, bool):
        raise TypeError("jobs must be a positive integer")
    if jobs < 1:
        raise ValueError("jobs must be a positive integer")
    if not isinstance(timeout, int) or isinstance(timeout, bool):
        raise TypeError("timeout must be a positive integer")
    if timeout < 1:
        raise ValueError("timeout must be a positive integer")
    source_text = _input_path("source dir", source_dir)
    stage_text = _input_path("stage dir", stage_dir)
    try:
        source = Path(source_text).resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        raise ValueError("source dir must be an existing directory") from exc
    if not source.is_dir():
        raise ValueError("source dir must be an existing directory")
    final = Path(stage_text).name
    if not final or final in (".", ".."):
        raise ValueError("stage dir must name a new child")
    try:
        parent = Path(stage_text).parent.resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        raise ValueError("stage dir parent must be an existing directory") from exc
    if not parent.is_dir():
        raise ValueError("stage dir parent must be an existing directory")
    stage_path = parent / final
    if os.path.lexists(stage_path):
        raise ValueError("stage dir must not exist")
    if (
        source == stage_path
        or source in stage_path.parents
        or stage_path in source.parents
    ):
        raise ValueError("source and stage directories must not overlap")
    if artifact_manifest is not None:
        validate_artifact_manifest(artifact_manifest)
        expected = {str(stage_path / "build" / "bin" / name) for name in _OUTPUTS}
        if set(artifact_manifest["entrypoints"]) != expected:
            raise ValueError(
                "artifact manifest entrypoints must name the staged outputs"
            )
    blueprint = plan.build_plan(profile, "/source", "/build")
    planned = []
    for index, command in enumerate(blueprint["commands"]):
        argv = ["/usr/bin/cmake", *command["argv"][1:]]
        name = "configure" if index == 0 else "build"
        if name == "build":
            argv += ["--parallel", str(jobs)]
        planned.append((name, argv))
    report = {
        "schema_version": 1,
        "operation": "stage_build",
        "source_dir": str(source),
        "stage_dir": str(stage_path),
        "status": "planned",
        "execute": execute,
        "stage_created": False,
        "jobs": jobs,
        "timeout_seconds": timeout,
        "source_verification": None,
        "snapshot_verified": False,
        "artifact_verification": None,
        "observed_outputs": [],
        "commands": [],
        "errors": [],
        "runtime_verified": False,
        "promotes": False,
        "limitations": list(LIMITATIONS),
    }
    report["source_verification"] = verify_source(profile, str(source))
    if report["source_verification"]["status"] != "verified":
        report["status"] = "blocked"
        report["errors"].append(
            {"path": str(source), "message": "source verification failed"}
        )
        return report
    bwrap = shutil.which("bwrap")
    if not bwrap or not os.access("/usr/bin/cmake", os.X_OK):
        report["status"] = "blocked"
        report["errors"].append(
            {
                "path": str(stage_path),
                "message": "required sandbox component is unavailable",
            }
        )
        return report
    try:
        bwrap = str(Path(bwrap).resolve())
        for name, argv in planned:
            report["commands"].append(
                {
                    "name": name,
                    "argv": [
                        *sandbox_prefix(
                            bwrap, stage_path / "source", stage_path / "build"
                        ),
                        *argv,
                    ],
                    "log_path": str(stage_path / "logs" / f"{name}.log"),
                    "returncode": None,
                    "output_limit_bytes": BUILD_OUTPUT_LIMIT,
                }
            )
    except (OSError, RuntimeError):
        report["status"] = "blocked"
        report["errors"].append(
            {"path": str(stage_path), "message": "sandbox planning failed"}
        )
        return report
    if not execute:
        return report
    try:
        stage_path.mkdir(mode=0o700, parents=False, exist_ok=False)
        report["stage_created"] = True
        (stage_path / "build").mkdir(mode=0o700)
        (stage_path / "logs").mkdir(mode=0o700)
        with open(stage_path / "profile.json", "x") as stream:
            json.dump(profile, stream, sort_keys=True, indent=2)
        if artifact_manifest is not None:
            with open(stage_path / "expected-artifacts.json", "x") as stream:
                json.dump(artifact_manifest, stream, sort_keys=True, indent=2)
        report["status"] = "staging"
        _save_report(report, stage_path)
        snapshot_source(profile, source, stage_path / "source")
        report["snapshot_verified"] = True
        report["status"] = "building"
        _save_report(report, stage_path)
        deadline = time.monotonic() + timeout
        for command in report["commands"]:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise subprocess.TimeoutExpired(command["name"], remaining)
            command["returncode"] = run_build_command(
                command["argv"], Path(command["log_path"]), remaining
            )
            if command["returncode"] != 0:
                raise SnapshotError(f"{command['name']} failed")
        _check_outputs(stage_path / "build")
        if artifact_manifest is not None:
            result = artifacts.verify_artifacts(artifact_manifest)
            report["artifact_verification"] = result
            if result["status"] != "verified":
                raise SnapshotError("artifact verification failed")
            report["status"] = "staged_verified"
        else:
            for name in _OUTPUTS:
                output = stage_path / "build" / "bin" / name
                report["observed_outputs"].append(
                    {
                        "path": str(output),
                        "sha256": hash_regular_file(output),
                        "trusted": False,
                    }
                )
            report["status"] = "built_unverified"
    except KeyboardInterrupt:
        report["status"] = "interrupted"
        report["errors"].append(
            {"path": str(stage_path), "message": "staging interrupted"}
        )
    except subprocess.TimeoutExpired:
        report["status"] = "timed_out"
        report["errors"].append(
            {
                "path": str(stage_path),
                "message": "build exceeded its timeout budget",
            }
        )
    except (VerificationError, SnapshotError, OutputLimitError) as exc:
        report["status"] = "failed"
        report["errors"].append({"path": str(stage_path), "message": str(exc)})
    except (OSError, RuntimeError):
        report["status"] = "failed"
        report["errors"].append({"path": str(stage_path), "message": "staging failed"})
    finally:
        if report["stage_created"]:
            try:
                _save_report(report, stage_path)
            except OSError:
                report["status"] = "failed"
                report["errors"].append(
                    {
                        "path": str(stage_path),
                        "message": "could not persist stage report",
                    }
                )
    return report
