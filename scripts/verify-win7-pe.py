#!/usr/bin/env python3
"""Verify that a Windows PE executable preserves Windows 7 compatibility."""

from __future__ import annotations

import argparse
import re
import struct
import sys
from dataclasses import dataclass
from pathlib import Path

PE32_MAGIC = 0x10B
PE32_PLUS_MAGIC = 0x20B

FORBIDDEN_IMPORT_DLLS = {"bcryptprimitives.dll"}
FORBIDDEN_IMPORT_FUNCS = {"ProcessPrng"}


def _utf16le_ascii_pattern(text: str) -> re.Pattern[bytes]:
    return re.compile(
        b"".join(re.escape(ch.encode("ascii")) + b"\x00" for ch in text),
        re.IGNORECASE,
    )


# Match concrete runtime/syscall/DLL markers rather than bare b"ProcessPrng",
# which false-positives on UI/documentation strings such as "Windows ProcessPrng API".
FORBIDDEN_BYTE_MARKERS: tuple[tuple[str, re.Pattern[bytes]], ...] = (
    ("ASCII bcryptprimitives.dll", re.compile(rb"bcryptprimitives\.dll", re.IGNORECASE)),
    ("UTF-16LE bcryptprimitives.dll", _utf16le_ascii_pattern("bcryptprimitives.dll")),
    (
        "Go syscall symbol internal/syscall/windows.ProcessPrng",
        re.compile(rb"internal/syscall/windows\.ProcessPrng"),
    ),
    ("NUL-terminated ProcessPrng", re.compile(rb"ProcessPrng\x00")),
)

REQUIRED_PATCHED_MARKERS = (
    ("ASCII BCryptGenRandom", b"BCryptGenRandom"),
    ("UTF-16LE bcrypt.dll", "bcrypt.dll".encode("utf-16le")),
)


@dataclass(frozen=True)
class PEInfo:
    magic: int
    os_version: tuple[int, int]
    subsystem_version: tuple[int, int]
    imports: dict[str, list[str]]

    @property
    def pe_format(self) -> str:
        return "PE32+" if self.magic == PE32_PLUS_MAGIC else "PE32"


def _read_c_string(data: bytes, offset: int) -> str:
    if offset < 0 or offset >= len(data):
        return ""
    end = data.find(b"\x00", offset)
    if end == -1:
        end = len(data)
    return data[offset:end].decode("ascii", errors="replace")


def _parse_sections(data: bytes, sec_off: int, count: int) -> list[tuple[int, int, int, int]]:
    sections: list[tuple[int, int, int, int]] = []
    for idx in range(count):
        off = sec_off + idx * 40
        if off + 40 > len(data):
            raise ValueError("Truncated PE section table")
        vsize, vaddr, raw_size, raw_ptr = struct.unpack_from("<IIII", data, off + 8)
        sections.append((vaddr, vsize, raw_ptr, raw_size))
    return sections


def _rva_to_offset(rva: int, sections: list[tuple[int, int, int, int]]) -> int | None:
    if rva == 0:
        return None
    for vaddr, vsize, raw_ptr, raw_size in sections:
        span = max(vsize, raw_size)
        if vaddr <= rva < vaddr + span:
            delta = rva - vaddr
            if delta < raw_size:
                return raw_ptr + delta
            return None
    return None


def _parse_imports(
    data: bytes,
    magic: int,
    import_rva: int,
    sections: list[tuple[int, int, int, int]],
) -> dict[str, list[str]]:
    imports: dict[str, list[str]] = {}
    desc_off = _rva_to_offset(import_rva, sections)
    if desc_off is None:
        return imports

    is_pe64 = magic == PE32_PLUS_MAGIC
    thunk_fmt = "<Q" if is_pe64 else "<I"
    thunk_size = 8 if is_pe64 else 4
    ordinal_flag = 1 << 63 if is_pe64 else 1 << 31

    while desc_off + 20 <= len(data):
        orig_first_thunk, _, _, name_rva, first_thunk = struct.unpack_from("<IIIII", data, desc_off)
        desc_off += 20
        if orig_first_thunk == 0 and name_rva == 0 and first_thunk == 0:
            break

        name_off = _rva_to_offset(name_rva, sections)
        if name_off is None:
            continue
        dll_name = _read_c_string(data, name_off)
        funcs: list[str] = []

        thunk_rva = orig_first_thunk or first_thunk
        thunk_off = _rva_to_offset(thunk_rva, sections)
        if thunk_off is not None:
            while thunk_off + thunk_size <= len(data):
                thunk_val = struct.unpack_from(thunk_fmt, data, thunk_off)[0]
                thunk_off += thunk_size
                if thunk_val == 0:
                    break
                if thunk_val & ordinal_flag:
                    continue
                hint_name_off = _rva_to_offset(int(thunk_val), sections)
                if hint_name_off is not None and hint_name_off + 2 < len(data):
                    funcs.append(_read_c_string(data, hint_name_off + 2))

        imports.setdefault(dll_name, []).extend(funcs)

    return imports


def parse_pe(data: bytes) -> PEInfo:
    if len(data) < 0x40 or data[:2] != b"MZ":
        raise ValueError("File is not a valid PE executable (missing MZ header)")

    pe_off = struct.unpack_from("<I", data, 0x3C)[0]
    if pe_off + 24 > len(data) or data[pe_off : pe_off + 4] != b"PE\x00\x00":
        raise ValueError("Invalid PE signature")

    coff_off = pe_off + 4
    num_sections = struct.unpack_from("<H", data, coff_off + 2)[0]
    opt_header_size = struct.unpack_from("<H", data, coff_off + 16)[0]
    opt_off = coff_off + 20
    if opt_off + opt_header_size > len(data) or opt_header_size < 52:
        raise ValueError("Truncated PE Optional Header")

    magic = struct.unpack_from("<H", data, opt_off)[0]
    if magic not in (PE32_MAGIC, PE32_PLUS_MAGIC):
        raise ValueError(f"Unsupported PE Optional Header magic: 0x{magic:x}")

    os_version = struct.unpack_from("<HH", data, opt_off + 40)
    subsystem_version = struct.unpack_from("<HH", data, opt_off + 48)

    rva_count_off = opt_off + (108 if magic == PE32_PLUS_MAGIC else 92)
    dd_off = rva_count_off + 4
    imports: dict[str, list[str]] = {}
    if dd_off + 16 <= opt_off + opt_header_size:
        num_rva_and_sizes = struct.unpack_from("<I", data, rva_count_off)[0]
        if num_rva_and_sizes >= 2:
            import_rva, _ = struct.unpack_from("<II", data, dd_off + 8)
            if import_rva != 0:
                sections = _parse_sections(data, opt_off + opt_header_size, num_sections)
                imports = _parse_imports(data, magic, import_rva, sections)

    return PEInfo(
        magic=magic,
        os_version=os_version,
        subsystem_version=subsystem_version,
        imports=imports,
    )


def verify_binary(
    data: bytes,
    *,
    max_version: tuple[int, int] = (6, 1),
    check_win7_symbols: bool = False,
) -> tuple[PEInfo, list[str]]:
    info = parse_pe(data)
    errors: list[str] = []

    if info.os_version > max_version:
        errors.append(
            f"PE MajorOperatingSystemVersion/MinorOperatingSystemVersion is "
            f"{info.os_version[0]}.{info.os_version[1]}, exceeds Win7 limit "
            f"{max_version[0]}.{max_version[1]}"
        )
    if info.subsystem_version > max_version:
        errors.append(
            f"PE MajorSubsystemVersion/MinorSubsystemVersion is "
            f"{info.subsystem_version[0]}.{info.subsystem_version[1]}, exceeds Win7 limit "
            f"{max_version[0]}.{max_version[1]}"
        )

    for dll, funcs in info.imports.items():
        if dll.lower() in FORBIDDEN_IMPORT_DLLS:
            errors.append(f"Static PE import table references forbidden DLL: {dll}")
        for func in funcs:
            if func in FORBIDDEN_IMPORT_FUNCS:
                errors.append(f"Static PE import table references forbidden symbol: {dll}!{func}")

    if check_win7_symbols:
        for label, pattern in FORBIDDEN_BYTE_MARKERS:
            if pattern.search(data):
                errors.append(f"Unpatched Go Win8+/Win10+ marker found in binary: {label}")
        for label, needle in REQUIRED_PATCHED_MARKERS:
            if needle not in data:
                errors.append(f"Expected patched Win7 RNG marker missing from binary: {label}")

    return info, errors


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Verify Windows PE headers and Win7 Go patch symbols."
    )
    parser.add_argument("binary", type=Path, help="Path to the Windows .exe binary")
    parser.add_argument(
        "--max-os-major",
        type=int,
        default=6,
        help="Maximum allowed PE OS/Subsystem major version (default: 6)",
    )
    parser.add_argument(
        "--max-os-minor",
        type=int,
        default=1,
        help="Maximum allowed PE OS/Subsystem minor version (default: 1)",
    )
    parser.add_argument(
        "--check-win7-symbols",
        action="store_true",
        help="Also scan uncompressed binary bytes for patched BCryptGenRandom and absence of ProcessPrng/bcryptprimitives.dll",
    )
    args = parser.parse_args(argv)

    data = args.binary.read_bytes()
    info, errors = verify_binary(
        data,
        max_version=(args.max_os_major, args.max_os_minor),
        check_win7_symbols=args.check_win7_symbols,
    )

    dll_list = ", ".join(sorted(info.imports)) if info.imports else "(none)"
    print(
        f"{args.binary}: {info.pe_format} "
        f"OS={info.os_version[0]}.{info.os_version[1]} "
        f"Subsystem={info.subsystem_version[0]}.{info.subsystem_version[1]} "
        f"StaticImports=[{dll_list}]"
    )
    if errors:
        for err in errors:
            print(f"ERROR: {err}", file=sys.stderr)
        return 1

    print("OK: Windows 7 PE compatibility checks passed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
