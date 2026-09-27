import os
from collections.abc import Callable


class StoreError(Exception):
    pass


RenameFn = Callable[[int, str, int, str], None]


def load_rename_noreplace() -> RenameFn:
    import ctypes

    libc = ctypes.CDLL(None, use_errno=True)
    try:
        call = libc.renameat2
    except AttributeError as exc:
        raise StoreError("renameat2 unavailable") from exc
    call.argtypes = [
        ctypes.c_int,
        ctypes.c_char_p,
        ctypes.c_int,
        ctypes.c_char_p,
        ctypes.c_uint,
    ]
    call.restype = ctypes.c_int

    def rename(source_fd, source_name, destination_fd, destination_name):
        if (
            call(
                source_fd,
                os.fsencode(source_name),
                destination_fd,
                os.fsencode(destination_name),
                1,
            )
            != 0
        ):
            code = ctypes.get_errno()
            raise OSError(code, os.strerror(code))

    return rename
