import os
import selectors
import signal
import subprocess
import time
from pathlib import Path

BUILD_OUTPUT_LIMIT = 16 * 1024 * 1024


class OutputLimitError(Exception):
    pass


def _kill_child_group(process: subprocess.Popen) -> None:
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    process.wait()


def sandbox_base(bwrap: str) -> list[str]:
    if not Path("/usr").is_dir():
        raise RuntimeError("/usr must be a directory for the sandbox toolchain")
    argv = [
        bwrap,
        "--unshare-user",
        "--unshare-pid",
        "--unshare-net",
        "--unshare-ipc",
        "--unshare-uts",
        "--disable-userns",
        "--assert-userns-disabled",
        "--cap-drop",
        "ALL",
        "--die-with-parent",
        "--new-session",
        "--clearenv",
        "--ro-bind",
        "/usr",
        "/usr",
    ]
    for directory in ("/bin", "/sbin", "/lib", "/lib64"):
        path = Path(directory)
        if path.is_symlink():
            argv += ["--symlink", os.readlink(path), directory]
        elif path.is_dir():
            argv += ["--ro-bind", directory, directory]
    argv += ["--dir", "/etc"]
    if Path("/etc/ld.so.cache").is_file():
        argv += ["--ro-bind", "/etc/ld.so.cache", "/etc/ld.so.cache"]
    if Path("/etc/alternatives").is_dir():
        argv += ["--ro-bind", "/etc/alternatives", "/etc/alternatives"]
    argv += [
        "--proc",
        "/proc",
        "--dev",
        "/dev",
        "--tmpfs",
        "/tmp",
        "--dir",
        "/tmp/home",
        "--dir",
        "/tmp/cache",
        "--setenv",
        "PATH",
        "/usr/bin:/bin",
        "--setenv",
        "HOME",
        "/tmp/home",
        "--setenv",
        "TMPDIR",
        "/tmp",
        "--setenv",
        "XDG_CACHE_HOME",
        "/tmp/cache",
        "--setenv",
        "LC_ALL",
        "C",
        "--setenv",
        "TZ",
        "UTC",
        "--setenv",
        "CCACHE_DISABLE",
        "1",
    ]
    return argv


def sandbox_prefix(bwrap: str, source: Path, build: Path) -> list[str]:
    return [
        *sandbox_base(bwrap),
        "--ro-bind",
        str(source),
        "/source",
        "--bind",
        str(build),
        "/build",
        "--chdir",
        "/source",
        "--",
    ]


def run_command(
    argv: list[str], log_path: Path, timeout: float, output_limit: int
) -> int:
    if timeout <= 0 or output_limit <= 0:
        raise ValueError("positive timeout and output limit required")
    deadline = time.monotonic() + timeout
    with open(log_path, "xb") as log:
        process = subprocess.Popen(
            argv,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            shell=False,
            start_new_session=True,
            close_fds=True,
            cwd="/",
            bufsize=0,
            env={"PATH": "/usr/bin:/bin", "LC_ALL": "C"},
        )
        try:
            assert process.stdout is not None
            written = 0
            with process.stdout, selectors.DefaultSelector() as selector:
                os.set_blocking(process.stdout.fileno(), False)
                selector.register(process.stdout, selectors.EVENT_READ)
                while True:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise subprocess.TimeoutExpired(argv, timeout)
                    if not selector.select(remaining):
                        continue
                    try:
                        chunk = os.read(
                            process.stdout.fileno(),
                            min(65536, output_limit - written + 1),
                        )
                    except BlockingIOError:
                        continue
                    if not chunk:
                        break
                    allowed = output_limit - written
                    log.write(chunk[:allowed])
                    if len(chunk) > allowed:
                        raise OutputLimitError(
                            f"subprocess output exceeded {output_limit}-byte limit"
                        )
                    written += len(chunk)
            return process.wait(timeout=max(0.0, deadline - time.monotonic()))
        except BaseException:
            _kill_child_group(process)
            raise


def run_build_command(argv: list[str], log_path: Path, timeout: float) -> int:
    return run_command(argv, log_path, timeout, BUILD_OUTPUT_LIMIT)
