import hashlib
import os
import struct
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from khazlai_ctl import elf_reader

BASE = 0x400000
DT_NEEDED = 1
DT_STRTAB = 5
DT_STRSZ = 10
DT_SONAME = 14
DT_RPATH = 15
DT_RUNPATH = 29
DT_NULL = 0
DT_CONFIG = 0x6FFFFEFA
DT_DEPAUDIT = 0x6FFFFEFB
DT_AUDIT = 0x6FFFFEFC
DT_AUXILIARY = 0x7FFFFFFD
DT_FILTER = 0x7FFFFFFF


def build_elf(
    needed=(),
    soname=None,
    runpath=None,
    rpath=None,
    interpreter=None,
    machine=62,
    etype=3,
    extra_tags=(),
    dynamic_segments=1,
    interp_segments=1,
):
    strtab = b"\0"
    offsets = {}

    def intern(value):
        nonlocal strtab
        if value not in offsets:
            offsets[value] = len(strtab)
            strtab += value.encode() + b"\0"
        return offsets[value]

    entries = []
    for name in needed:
        entries.append((DT_NEEDED, intern(name)))
    if soname is not None:
        entries.append((DT_SONAME, intern(soname)))
    if rpath is not None:
        entries.append((DT_RPATH, intern(rpath)))
    if runpath is not None:
        entries.append((DT_RUNPATH, intern(runpath)))
    for tag, value in extra_tags:
        entries.append((tag, intern(value) if isinstance(value, str) else value))
    entries.append((DT_NULL, 0))
    phnum = 1 + dynamic_segments + (interp_segments if interpreter is not None else 0)
    interp_bytes = interpreter.encode() + b"\0" if interpreter is not None else b""
    interp_off = 64 + 56 * phnum
    strtab_off = interp_off + len(interp_bytes)
    dyn_off = strtab_off + len(strtab)
    dynamic = (
        struct.pack("<qQ", DT_STRTAB, BASE + strtab_off)
        + struct.pack("<qQ", DT_STRSZ, len(strtab))
        + b"".join(struct.pack("<qQ", tag, value) for tag, value in entries)
    )
    total = dyn_off + len(dynamic)
    phdrs = [struct.pack("<IIQQQQQQ", 1, 5, 0, BASE, BASE, total, total, 0x1000)]
    for _ in range(dynamic_segments):
        phdrs.append(
            struct.pack(
                "<IIQQQQQQ",
                2,
                6,
                dyn_off,
                BASE + dyn_off,
                BASE + dyn_off,
                len(dynamic),
                len(dynamic),
                8,
            )
        )
    for _ in range(interp_segments if interpreter is not None else 0):
        phdrs.append(
            struct.pack(
                "<IIQQQQQQ",
                3,
                4,
                interp_off,
                BASE + interp_off,
                BASE + interp_off,
                len(interp_bytes),
                len(interp_bytes),
                1,
            )
        )
    ident = b"\x7fELF" + bytes([2, 1, 1, 0, 0]) + b"\0" * 7
    header = struct.pack(
        "<16sHHIQQQIHHHHHH",
        ident,
        etype,
        machine,
        1,
        0,
        64,
        0,
        0,
        64,
        56,
        phnum,
        64,
        0,
        0,
    )
    return header + b"".join(phdrs) + interp_bytes + strtab + dynamic


def pin(directory, name, mode=0o644, **elf_kwargs):
    data = build_elf(**elf_kwargs)
    path = Path(directory) / name
    path.write_bytes(data)
    path.chmod(mode)
    return {"path": str(path), "sha256": hashlib.sha256(data).hexdigest()}


def make_dir(test):
    tmp = tempfile.TemporaryDirectory()
    test.addCleanup(tmp.cleanup)
    path = Path(tmp.name) / "artifacts with spaces"
    path.mkdir()
    return path


def phdr_field_off(data, p_type, field_off):
    phnum = struct.unpack_from("<H", data, 56)[0]
    for index in range(phnum):
        offset = 64 + 56 * index
        if struct.unpack_from("<I", data, offset)[0] == p_type:
            return offset + field_off
    raise AssertionError("missing program header")


def dyn_entry_off(data, index):
    return struct.unpack_from("<Q", data, phdr_field_off(data, 2, 8))[0] + 16 * index


def write_pinned_bytes(test, data):
    directory = make_dir(test)
    path = directory / "object.so"
    path.write_bytes(data)
    return str(path), hashlib.sha256(bytes(data)).hexdigest()


class InspectElfTests(unittest.TestCase):
    def test_reports_parsed_elf_fields(self):
        directory = make_dir(self)
        record = pin(
            directory,
            "server",
            mode=0o755,
            needed=("libfoo.so", "libc.so.6"),
            soname="libfoo.so.1",
            runpath="$ORIGIN/../lib",
            interpreter="/lib64/ld-linux.so.2",
            etype=2,
        )
        result = elf_reader.inspect_elf(record["path"], record["sha256"])
        self.assertEqual(
            sorted(result),
            ["elf", "executable", "resolved_path", "sha256"],
        )
        self.assertEqual(result["resolved_path"], record["path"])
        self.assertEqual(result["sha256"], record["sha256"])
        self.assertTrue(result["executable"])
        self.assertEqual(
            result["elf"],
            {
                "class": 64,
                "little_endian": True,
                "machine": "EM_X86_64",
                "type": "ET_EXEC",
                "needed": ["libfoo.so", "libc.so.6"],
                "soname": "libfoo.so.1",
                "rpath": None,
                "runpath": "$ORIGIN/../lib",
                "interpreter": "/lib64/ld-linux.so.2",
            },
        )

    def test_sha256_mismatch_fails_before_parsing(self):
        directory = make_dir(self)
        record = pin(directory, "server", mode=0o755)
        with (
            mock.patch.object(elf_reader, "ELFFile") as parser,
            self.assertRaises(elf_reader.ArtifactError) as ctx,
        ):
            elf_reader.inspect_elf(record["path"], "0" * 64)
        parser.assert_not_called()
        self.assertIn("SHA-256 mismatch", str(ctx.exception))
        self.assertIn(record["sha256"], str(ctx.exception))

    def test_malformed_and_truncated_elf_fail_controlled(self):
        directory = make_dir(self)
        for name, data in (
            ("garbage", b"not an elf at all"),
            ("truncated", build_elf()[:80]),
        ):
            with self.subTest(name=name):
                path = directory / name
                path.write_bytes(data)
                with self.assertRaises(elf_reader.ArtifactError) as ctx:
                    elf_reader.inspect_elf(str(path), hashlib.sha256(data).hexdigest())
                self.assertEqual(str(ctx.exception), "cannot inspect ELF artifact")

    def test_non_regular_and_setuid_files_rejected(self):
        directory = make_dir(self)
        fifo = directory / "fifo"
        os.mkfifo(fifo)
        setuid = pin(directory, "setuid", mode=0o4755)
        for path in (str(directory), str(fifo), setuid["path"]):
            with self.subTest(path=path), self.assertRaises(elf_reader.ArtifactError):
                elf_reader.inspect_elf(path, "0" * 64)

    def test_unsupported_elf_type_rejected(self):
        directory = make_dir(self)
        record = pin(directory, "object", etype=1)
        with self.assertRaises(elf_reader.ArtifactError) as ctx:
            elf_reader.inspect_elf(record["path"], record["sha256"])
        self.assertEqual(str(ctx.exception), "unsupported ELF type")

    def test_duplicate_segments_and_tags_rejected(self):
        directory = make_dir(self)
        cases = (
            ("dyn2", {"dynamic_segments": 2}, "multiple PT_DYNAMIC"),
            (
                "interp2",
                {"interpreter": "/ld.so", "interp_segments": 2},
                "multiple PT_INTERP",
            ),
            (
                "soname2",
                {"soname": "a.so", "extra_tags": ((DT_SONAME, "b.so"),)},
                "duplicate DT_SONAME",
            ),
            (
                "runpath2",
                {
                    "runpath": "/a",
                    "extra_tags": ((DT_RUNPATH, "/b"),),
                },
                "duplicate DT_RUNPATH",
            ),
            (
                "needed2",
                {"needed": ("libx.so", "libx.so")},
                "duplicate DT_NEEDED",
            ),
        )
        for name, kwargs, detail in cases:
            with self.subTest(name=name):
                record = pin(directory, name, **kwargs)
                with self.assertRaises(elf_reader.ArtifactError) as ctx:
                    elf_reader.inspect_elf(record["path"], record["sha256"])
                self.assertIn(detail, str(ctx.exception))

    def test_audit_filter_config_tags_rejected(self):
        directory = make_dir(self)
        for tag in (DT_AUDIT, DT_DEPAUDIT, DT_CONFIG, DT_AUXILIARY, DT_FILTER):
            with self.subTest(tag=tag):
                record = pin(directory, f"tag{tag}", extra_tags=((tag, 0),))
                with self.assertRaises(elf_reader.ArtifactError) as ctx:
                    elf_reader.inspect_elf(record["path"], record["sha256"])
                self.assertIn("unsupported dynamic tag", str(ctx.exception))

    def test_segment_out_of_bounds_rejected(self):
        directory = make_dir(self)
        data = bytearray(build_elf())
        struct.pack_into("<Q", data, 64 + 32, len(data) + 64)
        path = directory / "oob"
        path.write_bytes(data)
        with self.assertRaises(elf_reader.ArtifactError) as ctx:
            elf_reader.inspect_elf(str(path), hashlib.sha256(bytes(data)).hexdigest())
        self.assertEqual(str(ctx.exception), "segment exceeds artifact bounds")

    def test_dynamic_parsing_never_scans_beyond_segment(self):
        data = bytearray(build_elf(needed=("libx.so",)))
        offset = phdr_field_off(data, 2, 32)
        size = struct.unpack_from("<Q", data, offset)[0]
        struct.pack_into("<Q", data, offset, size - 16)
        path, digest = write_pinned_bytes(self, bytes(data))
        with self.assertRaises(elf_reader.ArtifactError) as ctx:
            elf_reader.inspect_elf(path, digest)
        self.assertIn("DT_NULL", str(ctx.exception))

    def test_dynamic_string_table_bounds_are_enforced(self):
        data = bytearray(build_elf(needed=("libx.so",)))
        struct.pack_into("<Q", data, dyn_entry_off(data, 1) + 8, 5)
        path, digest = write_pinned_bytes(self, bytes(data))
        with self.assertRaises(elf_reader.ArtifactError) as ctx:
            elf_reader.inspect_elf(path, digest)
        self.assertIn("bounded", str(ctx.exception))
        data = bytearray(build_elf(needed=("libx.so",)))
        struct.pack_into("<q", data, dyn_entry_off(data, 1), 21)
        path, digest = write_pinned_bytes(self, bytes(data))
        with self.assertRaises(elf_reader.ArtifactError) as ctx:
            elf_reader.inspect_elf(path, digest)
        self.assertIn("DT_STRTAB and DT_STRSZ", str(ctx.exception))
        data = build_elf(needed=("libx.so",), extra_tags=((DT_STRSZ, 9),))
        path, digest = write_pinned_bytes(self, data)
        with self.assertRaises(elf_reader.ArtifactError) as ctx:
            elf_reader.inspect_elf(path, digest)
        self.assertIn("duplicate DT_STRSZ", str(ctx.exception))
        data = bytearray(build_elf(needed=("libx.so",)))
        struct.pack_into("<Q", data, dyn_entry_off(data, 0) + 8, BASE + 0x8000)
        path, digest = write_pinned_bytes(self, bytes(data))
        with self.assertRaises(elf_reader.ArtifactError) as ctx:
            elf_reader.inspect_elf(path, digest)
        self.assertIn("uniquely file-backed", str(ctx.exception))

    def test_interpreter_terminator_must_be_bounded(self):
        data = bytearray(build_elf(interpreter="/ld.so", etype=2))
        offset = phdr_field_off(data, 3, 32)
        size = struct.unpack_from("<Q", data, offset)[0]
        struct.pack_into("<Q", data, offset, size - 1)
        path, digest = write_pinned_bytes(self, bytes(data))
        with self.assertRaises(elf_reader.ArtifactError) as ctx:
            elf_reader.inspect_elf(path, digest)
        self.assertIn("bounded terminator", str(ctx.exception))

    def test_misleading_section_table_cannot_override_dynamic_data(self):
        data = bytearray(build_elf(needed=("libreal.so",)))
        dyn_off = struct.unpack_from("<Q", data, phdr_field_off(data, 2, 8))[0]
        dyn_len = struct.unpack_from("<Q", data, phdr_field_off(data, 2, 32))[0]
        fake = b"\0libfake.so\0"
        fake_off = len(data)
        shoff = fake_off + len(fake)
        sections = b"".join(
            [
                struct.pack("<IIQQQQIIQQ", 0, 0, 0, 0, 0, 0, 0, 0, 0, 0),
                struct.pack("<IIQQQQIIQQ", 0, 6, 2, 0, dyn_off, dyn_len, 2, 0, 8, 16),
                struct.pack("<IIQQQQIIQQ", 0, 3, 0, 0, fake_off, len(fake), 0, 0, 1, 0),
            ]
        )
        data += fake + sections
        struct.pack_into("<Q", data, 40, shoff)
        struct.pack_into("<H", data, 58, 64)
        struct.pack_into("<H", data, 60, 3)
        path, digest = write_pinned_bytes(self, bytes(data))
        result = elf_reader.inspect_elf(path, digest)
        self.assertEqual(result["elf"]["needed"], ["libreal.so"])

    def test_nonaligned_dynamic_size_and_bad_load_memsz_fail(self):
        data = bytearray(build_elf(needed=("libx.so",)))
        offset = phdr_field_off(data, 2, 32)
        size = struct.unpack_from("<Q", data, offset)[0]
        struct.pack_into("<Q", data, offset, size - 1)
        path, digest = write_pinned_bytes(self, bytes(data))
        with self.assertRaises(elf_reader.ArtifactError) as ctx:
            elf_reader.inspect_elf(path, digest)
        self.assertIn("PT_DYNAMIC", str(ctx.exception))
        data = bytearray(build_elf())
        offset = phdr_field_off(data, 1, 40)
        memsz = struct.unpack_from("<Q", data, offset)[0]
        struct.pack_into("<Q", data, offset, memsz - 1)
        path, digest = write_pinned_bytes(self, bytes(data))
        with self.assertRaises(elf_reader.ArtifactError) as ctx:
            elf_reader.inspect_elf(path, digest)
        self.assertIn("PT_LOAD", str(ctx.exception))

    def test_change_during_inspection_fails(self):
        directory = make_dir(self)
        record = pin(directory, "server", mode=0o755)
        real_fstat = os.fstat
        calls = []

        def shifted(fd, *args, **kwargs):
            calls.append(fd)
            result = real_fstat(fd, *args, **kwargs)
            if len(calls) == 1:
                return result
            fields = list(result)
            fields[1] += 1
            return os.stat_result(fields)

        with (
            mock.patch("os.fstat", side_effect=shifted),
            self.assertRaises(elf_reader.ArtifactError) as ctx,
        ):
            elf_reader.inspect_elf(record["path"], record["sha256"])
        self.assertEqual(str(ctx.exception), "artifact changed during inspection")


if __name__ == "__main__":
    unittest.main()
