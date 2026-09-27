import hashlib
import os
import stat
from pathlib import Path

from elftools.elf.dynamic import DynamicSegment
from elftools.elf.elffile import ELFFile
from elftools.elf.segments import InterpSegment


class ArtifactError(Exception):
    pass


UNSUPPORTED_TAGS = frozenset(
    {"DT_FILTER", "DT_AUXILIARY", "DT_AUDIT", "DT_DEPAUDIT", "DT_CONFIG"}
)


def _dynamic_metadata(elf, dynamic, loads):
    size = elf.structs.Elf_Dyn.sizeof()
    offset = dynamic.header["p_offset"]
    length = dynamic.header["p_filesz"]
    if length == 0 or length % size:
        raise ArtifactError("invalid PT_DYNAMIC size")
    tags = []
    terminated = False
    for index in range(length // size):
        elf.stream.seek(offset + index * size)
        tag = elf.structs.Elf_Dyn.parse_stream(elf.stream)
        if tag.d_tag == "DT_NULL":
            terminated = True
            break
        if tag.d_tag in UNSUPPORTED_TAGS:
            raise ArtifactError(f"unsupported dynamic tag {tag.d_tag}")
        tags.append((tag.d_tag, tag.d_val))
    if not terminated:
        raise ArtifactError("PT_DYNAMIC has no bounded DT_NULL terminator")
    singletons = {}
    singleton_names = {"DT_STRTAB", "DT_STRSZ", "DT_SONAME", "DT_RPATH", "DT_RUNPATH"}
    for name, value in tags:
        if name in singleton_names:
            if name in singletons:
                raise ArtifactError(f"duplicate {name}")
            singletons[name] = value
    string_names = {"DT_NEEDED", "DT_SONAME", "DT_RPATH", "DT_RUNPATH"}
    if not any(name in string_names for name, _value in tags):
        return [], None, None, None
    if "DT_STRTAB" not in singletons or "DT_STRSZ" not in singletons:
        raise ArtifactError("dynamic strings require DT_STRTAB and DT_STRSZ")
    address = singletons["DT_STRTAB"]
    strsize = singletons["DT_STRSZ"]
    if strsize <= 0:
        raise ArtifactError("invalid dynamic string table size")
    offsets = {
        segment.header["p_offset"] + address - segment.header["p_vaddr"]
        for segment in loads
        if segment.header["p_vaddr"] <= address
        and address + strsize <= segment.header["p_vaddr"] + segment.header["p_filesz"]
    }
    if len(offsets) != 1:
        raise ArtifactError("dynamic string table is not uniquely file-backed")
    elf.stream.seek(offsets.pop())
    table = elf.stream.read(strsize)
    if len(table) != strsize:
        raise ArtifactError("truncated dynamic string table")
    needed = []
    strings = {}
    for name, value in tags:
        if name not in string_names:
            continue
        if not 0 <= value < len(table):
            raise ArtifactError("dynamic string offset exceeds DT_STRSZ")
        end = table.find(b"\0", value)
        if end < 0:
            raise ArtifactError("dynamic string has no bounded terminator")
        text = table[value:end].decode("utf-8")
        if name == "DT_NEEDED":
            if text in needed:
                raise ArtifactError("duplicate DT_NEEDED name")
            needed.append(text)
        else:
            strings[name] = text
    return (
        needed,
        strings.get("DT_SONAME"),
        strings.get("DT_RPATH"),
        strings.get("DT_RUNPATH"),
    )


def _interpreter_name(interp):
    data = interp.data()
    end = data.find(b"\0")
    if end < 0:
        raise ArtifactError("PT_INTERP has no bounded terminator")
    return data[:end].decode("utf-8")


def inspect_elf(path: str, expected_sha256: str) -> dict:
    try:
        canonical = Path(path).resolve(strict=True)
        fd = os.open(canonical, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_mode & (
                stat.S_ISUID | stat.S_ISGID
            ):
                raise ArtifactError("artifact is not an ordinary regular file")
            snapshot = (
                info.st_dev,
                info.st_ino,
                info.st_size,
                info.st_mtime_ns,
                info.st_ctime_ns,
                info.st_mode,
            )
            digest = hashlib.sha256()
            remaining = info.st_size
            while remaining:
                chunk = stream.read(min(remaining, 1024 * 1024))
                if not chunk:
                    raise ArtifactError("artifact changed during inspection")
                digest.update(chunk)
                remaining -= len(chunk)
            if stream.read(1):
                raise ArtifactError("artifact changed during inspection")
            actual = digest.hexdigest()
            if actual != expected_sha256:
                raise ArtifactError(f"SHA-256 mismatch (observed {actual})")
            stream.seek(0)
            elf = ELFFile(stream)
            if str(elf["e_type"]) not in ("ET_EXEC", "ET_DYN"):
                raise ArtifactError("unsupported ELF type")
            dynamic = None
            interp = None
            loads = []
            for segment in elf.iter_segments():
                offset = segment.header["p_offset"]
                filesz = segment.header["p_filesz"]
                if offset < 0 or filesz < 0 or offset + filesz > info.st_size:
                    raise ArtifactError("segment exceeds artifact bounds")
                if segment.header["p_type"] == "PT_LOAD":
                    if segment.header["p_memsz"] < filesz:
                        raise ArtifactError("invalid PT_LOAD memory size")
                    loads.append(segment)
                elif isinstance(segment, DynamicSegment):
                    if dynamic is not None:
                        raise ArtifactError("multiple PT_DYNAMIC segments")
                    dynamic = segment
                elif isinstance(segment, InterpSegment):
                    if interp is not None:
                        raise ArtifactError("multiple PT_INTERP segments")
                    interp = segment
            if not loads:
                raise ArtifactError("no PT_LOAD segment")
            needed, soname, rpath, runpath = (
                _dynamic_metadata(elf, dynamic, loads)
                if dynamic is not None
                else ([], None, None, None)
            )
            interpreter = _interpreter_name(interp) if interp is not None else None
            after = os.fstat(stream.fileno())
            now = (
                after.st_dev,
                after.st_ino,
                after.st_size,
                after.st_mtime_ns,
                after.st_ctime_ns,
                after.st_mode,
            )
            stable = (
                now == snapshot
                and str(Path(path).resolve(strict=True)) == str(canonical)
                and (canonical.stat().st_dev, canonical.stat().st_ino)
                == (info.st_dev, info.st_ino)
            )
            if not stable:
                raise ArtifactError("artifact changed during inspection")
            return {
                "resolved_path": str(canonical),
                "sha256": actual,
                "executable": bool(info.st_mode & 0o111),
                "elf": {
                    "class": elf.elfclass,
                    "little_endian": elf.little_endian,
                    "machine": str(elf["e_machine"]),
                    "type": str(elf["e_type"]),
                    "needed": needed,
                    "soname": soname,
                    "rpath": rpath,
                    "runpath": runpath,
                    "interpreter": interpreter,
                },
            }
    except ArtifactError:
        raise
    except Exception as exc:
        raise ArtifactError("cannot inspect ELF artifact") from exc
