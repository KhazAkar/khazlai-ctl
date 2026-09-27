import shutil
import subprocess
import tempfile
import time
from pathlib import Path

from . import artifacts
from .artifact_manifest import validate_artifact_manifest
from .build_sandbox import OutputLimitError, run_command, sandbox_base
from .stage import _check_outputs, _input_path
from .stage_snapshot import SnapshotError

STARTUP_OUTPUT_LIMIT = 64 * 1024

SYSTEM_ROOTS = tuple(Path(p) for p in ("/usr", "/bin", "/sbin", "/lib", "/lib64"))


def _visible(path: str, build: Path) -> bool:
    candidate = Path(path)
    return candidate.is_absolute() and any(
        candidate.is_relative_to(root) for root in (*SYSTEM_ROOTS, build)
    )


def check_startup(
    manifest: dict,
    stage_dir: str,
    *,
    execute: bool = False,
    timeout: int = 30,
) -> dict:
    validate_artifact_manifest(manifest)
    if not isinstance(execute, bool):
        raise TypeError("execute must be a boolean")
    if not isinstance(timeout, int) or isinstance(timeout, bool):
        raise TypeError("timeout must be a positive integer")
    if timeout < 1:
        raise ValueError("timeout must be a positive integer")
    stage_text = _input_path("stage dir", stage_dir)
    try:
        stage = Path(stage_text).resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        raise ValueError("stage dir must be an existing directory") from exc
    if not stage.is_dir():
        raise ValueError("stage dir must be an existing directory")
    build = stage / "build"
    if build.is_symlink() or not build.is_dir():
        raise ValueError("stage build directory must be an existing real directory")
    build = build.resolve()
    expected = {str(build / "bin" / name) for name in ("llama-server", "llama-bench")}
    if set(manifest["entrypoints"]) != expected:
        raise ValueError("entrypoints must be the two staged outputs")
    report = {
        "schema_version": 1,
        "operation": "check_startup",
        "stage_dir": str(stage),
        "execute": execute,
        "timeout_seconds": timeout,
        "status": "planned",
        "artifact_verification": None,
        "commands": [],
        "errors": [],
        "startup_verified": False,
        "runtime_verified": False,
        "promotes": False,
        "limitations": [
            "only fixed --version commands are checked; no model load, inference, GPU or service readiness is requested",
            "static pins and process exit do not trace every loaded library or establish upstream authenticity",
            "the selected build tree and distro toolchain are read-only but visible; CPU/RAM are not quota-limited",
            "this is point-in-time startup evidence, not runtime qualification or authorization to promote",
        ],
    }
    gate = artifacts.verify_artifacts(manifest)
    report["artifact_verification"] = gate
    if gate["status"] != "verified":
        report["status"] = "blocked"
        report["errors"].append(
            {"path": str(stage), "message": "artifact verification failed"}
        )
        return report
    try:
        _check_outputs(build)
    except SnapshotError as exc:
        report["status"] = "blocked"
        report["errors"].append({"path": str(stage), "message": str(exc)})
        return report
    except (OSError, RuntimeError):
        report["status"] = "blocked"
        report["errors"].append(
            {
                "path": str(stage),
                "message": "startup output inspection failed",
            }
        )
        return report
    try:
        visible = True
        for item in gate["artifacts"]:
            for path in (item["path"], item["resolved_path"]):
                if not _visible(path, build):
                    visible = False
            interpreter = item["elf"]["interpreter"]
            if interpreter is not None and (
                not _visible(interpreter, build)
                or not _visible(str(Path(interpreter).resolve(strict=True)), build)
            ):
                visible = False
        for directory in manifest["library_path"]:
            if (
                ";" in directory
                or not _visible(directory, build)
                or not Path(directory).is_dir()
                or not _visible(str(Path(directory).resolve(strict=True)), build)
            ):
                visible = False
    except (OSError, RuntimeError):
        report["status"] = "blocked"
        report["errors"].append(
            {
                "path": str(stage),
                "message": "startup path resolution failed",
            }
        )
        return report
    if not visible:
        report["status"] = "blocked"
        report["errors"].append(
            {
                "path": str(stage),
                "message": "startup sandbox supports only the staged build and distro library paths",
            }
        )
        return report
    bwrap = shutil.which("bwrap")
    if not bwrap:
        report["status"] = "blocked"
        report["errors"].append(
            {
                "path": str(stage),
                "message": "required sandbox component is unavailable",
            }
        )
        return report
    try:
        prefix = [
            *sandbox_base(str(Path(bwrap).resolve())),
            "--ro-bind",
            str(build),
            str(build),
        ]
        if manifest["library_path"]:
            prefix += [
                "--setenv",
                "LD_LIBRARY_PATH",
                ":".join(manifest["library_path"]),
            ]
        prefix += ["--chdir", "/tmp", "--"]
        for name in ("llama-server", "llama-bench"):
            report["commands"].append(
                {
                    "name": name,
                    "argv": [
                        *prefix,
                        str(build / "bin" / name),
                        "--version",
                    ],
                    "returncode": None,
                    "output": "",
                    "output_limit_bytes": STARTUP_OUTPUT_LIMIT,
                }
            )
    except (OSError, RuntimeError):
        report["status"] = "blocked"
        report["errors"].append(
            {"path": str(stage), "message": "sandbox planning failed"}
        )
        return report
    if not execute:
        return report
    try:
        with tempfile.TemporaryDirectory(prefix="khazlai-startup-", dir="/tmp") as work:
            deadline = time.monotonic() + timeout
            for command in report["commands"]:
                log = Path(work) / f"{command['name']}.log"
                try:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise subprocess.TimeoutExpired(command["name"], timeout)
                    command["returncode"] = run_command(
                        command["argv"], log, remaining, STARTUP_OUTPUT_LIMIT
                    )
                finally:
                    if log.exists():
                        command["output"] = log.read_bytes().decode(
                            "utf-8", errors="replace"
                        )
                if command["returncode"] != 0:
                    raise SnapshotError(f"{command['name']} --version failed")
        report["status"] = "startup_passed"
        report["startup_verified"] = True
    except KeyboardInterrupt:
        report["status"] = "interrupted"
        report["errors"].append(
            {"path": str(stage), "message": "startup check interrupted"}
        )
    except subprocess.TimeoutExpired:
        report["status"] = "timed_out"
        report["errors"].append(
            {
                "path": str(stage),
                "message": "startup check exceeded its timeout budget",
            }
        )
    except OutputLimitError:
        report["status"] = "output_limited"
        report["errors"].append(
            {"path": str(stage), "message": "startup output exceeded cap"}
        )
    except SnapshotError as exc:
        report["status"] = "failed"
        report["errors"].append({"path": str(stage), "message": str(exc)})
    except (OSError, RuntimeError):
        report["status"] = "failed"
        report["errors"].append({"path": str(stage), "message": "startup check failed"})
    return report
