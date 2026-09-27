"""Read-only build plan generation. Emits argv arrays, never runs them."""

import posixpath
import re

REPOSITORY = "https://github.com/ggml-org/llama.cpp"
TOP_KEYS = {"schema_version", "kind", "channel", "source", "cmake", "reference_build"}
SOURCE_KEYS = {"repository", "tag", "commit"}
REFERENCE_KEYS = {"system", "llama_server_sha256", "llama_bench_sha256"}
REQUIRED_CMAKE = {
    "GGML_HIP": "ON",
    "GGML_VULKAN": "OFF",
    "GGML_HIP_NO_VMM": "ON",
    "LLAMA_BUILD_SERVER": "ON",
}
FLAG_NAME = re.compile(r"[A-Z][A-Z0-9_]*")
FLAG_VALUE = re.compile(r"[A-Za-z0-9_;.+-]+")
GPU_TARGETS = re.compile(r"gfx[0-9a-z]+(;gfx[0-9a-z]+)*")
COMMIT = re.compile(r"[0-9a-f]{40}")
TAG = re.compile(r"v\d+\.\d+\.\d+")
HEX64 = re.compile(r"[0-9a-f]{64}")


def _check_keys(name, mapping, allowed):
    if not isinstance(mapping, dict) or set(mapping) != allowed:
        raise ValueError(f"{name} keys mismatch")


def validate_profile(manifest):
    if not isinstance(manifest, dict) or set(manifest) != TOP_KEYS:
        raise ValueError("top-level keys mismatch")
    if (
        manifest["schema_version"] != 1
        or not isinstance(manifest["schema_version"], int)
        or isinstance(manifest["schema_version"], bool)
    ):
        raise ValueError("schema_version must be integer 1")
    if manifest["kind"] != "llama_cpp_hip_build":
        raise ValueError("unsupported kind")
    if manifest["channel"] not in ("release", "nightly"):
        raise ValueError("unsupported channel")
    source = manifest["source"]
    _check_keys("source", source, SOURCE_KEYS)
    if source["repository"] != REPOSITORY:
        raise ValueError("unsupported repository")
    if manifest["channel"] == "release":
        if not isinstance(source["tag"], str) or not TAG.fullmatch(source["tag"]):
            raise ValueError("release requires a vX.Y.Z tag")
    elif source["tag"] is not None:
        raise ValueError("nightly must not carry a tag")
    if not isinstance(source["commit"], str) or not COMMIT.fullmatch(source["commit"]):
        raise ValueError("commit must be a 40-hex string")
    cmake = manifest["cmake"]
    if not isinstance(cmake, dict):
        raise TypeError("cmake must be a dict")
    for key, value in REQUIRED_CMAKE.items():
        if cmake.get(key) != value:
            raise ValueError(f"required flag {key} must be {value}")
    if "GPU_TARGETS" not in cmake or not GPU_TARGETS.fullmatch(
        str(cmake["GPU_TARGETS"])
    ):
        raise ValueError("GPU_TARGETS must be gfx targets")
    for key, value in cmake.items():
        if not FLAG_NAME.fullmatch(str(key)):
            raise ValueError(f"unsafe flag name {key!r}")
        if not FLAG_VALUE.fullmatch(str(value)):
            raise ValueError(f"unsafe flag value {value!r}")
    reference = manifest["reference_build"]
    if reference is not None:
        _check_keys("reference_build", reference, REFERENCE_KEYS)
        if not isinstance(reference["system"], str) or not reference["system"]:
            raise ValueError("reference system must be a nonempty string")
        for key in ("llama_server_sha256", "llama_bench_sha256"):
            if not isinstance(reference[key], str) or not HEX64.fullmatch(
                reference[key]
            ):
                raise ValueError(f"{key} must be 64 lowercase hex")


def build_plan(manifest: dict, source_dir: str, build_dir: str) -> dict:
    validate_profile(manifest)
    source = posixpath.normpath(source_dir)
    build = posixpath.normpath(build_dir)
    if not source.startswith("/") or not build.startswith("/"):
        raise ValueError("source and build dirs must be absolute")
    if source == build:
        raise ValueError("source and build dirs must differ")
    options = sorted(manifest["cmake"])
    return {
        "schema_version": 1,
        "operation": "configure_and_build",
        "channel": manifest["channel"],
        "source": manifest["source"],
        "preconditions": [
            "source checkout must be clean and at the pinned commit",
            ("toolchain, GPU compatibility, and output hashes are not verified"),
        ],
        "commands": [
            {
                "cwd": source,
                "argv": [
                    "cmake",
                    "-S",
                    source,
                    "-B",
                    build,
                    *[f"-D{key}={manifest['cmake'][key]}" for key in options],
                ],
            },
            {
                "cwd": source,
                "argv": [
                    "cmake",
                    "--build",
                    build,
                    "--target",
                    "llama-server",
                    "llama-bench",
                ],
            },
        ],
        "reference_build": manifest["reference_build"],
        "status": "unverified",
        "promotes": False,
    }
