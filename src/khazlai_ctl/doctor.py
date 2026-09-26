"""Read-only host fact collection. Reports observations only."""

from collections.abc import Callable, Mapping

EXECUTABLES = ("hipcc", "rocminfo", "cmake", "ninja", "podman",
               "docker", "systemctl")


def build_report(os_release: Mapping[str, str], kernel: str,
                 which: Callable[[str], "str | None"]) -> dict:
    return {
        "schema_version": 1,
        "os": {
            "id": os_release.get("ID"),
            "version_id": os_release.get("VERSION_ID"),
        },
        "kernel": kernel,
        "executables": {name: which(name) for name in EXECUTABLES},
    }
