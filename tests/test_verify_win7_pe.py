from __future__ import annotations

import importlib.util
import struct
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def load_verifier():
    path = ROOT / "scripts" / "verify-win7-pe.py"
    spec = importlib.util.spec_from_file_location("verify_win7_pe", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules["verify_win7_pe"] = module
    spec.loader.exec_module(module)
    return module


verifier = load_verifier()


def build_synthetic_pe(
    *,
    os_version: tuple[int, int] = (6, 0),
    subsystem_version: tuple[int, int] = (6, 0),
    payload: bytes = b"",
    import_dll: str | None = None,
    import_func: str | None = None,
) -> bytes:
    """Construct a minimal valid PE32+ image for unit tests."""
    pe_off = 0x80
    coff_off = pe_off + 4
    opt_off = coff_off + 20
    opt_size = 240  # Standard PE32+ OptionalHeader with 16 DataDirectories
    sec_off = opt_off + opt_size
    sec_raw_ptr = 0x400
    sec_vaddr = 0x1000

    sec_data = bytearray(0x400)
    import_rva = 0
    if import_dll:
        # Layout inside .rdata section:
        # 0x000: IMAGE_IMPORT_DESCRIPTOR (20B) + zero terminator (20B)
        # 0x040: thunk table (8B entry + 8B zero terminator)
        # 0x060: DLL name
        # 0x090: Hint (2B) + function name
        dll_rva = sec_vaddr + 0x60
        thunk_rva = sec_vaddr + 0x40
        hint_rva = sec_vaddr + 0x90

        dll_bytes = import_dll.encode("ascii") + b"\x00"
        sec_data[0x60 : 0x60 + len(dll_bytes)] = dll_bytes

        if import_func:
            fn_bytes = b"\x00\x00" + import_func.encode("ascii") + b"\x00"
            sec_data[0x90 : 0x90 + len(fn_bytes)] = fn_bytes
            struct.pack_into("<Q", sec_data, 0x40, hint_rva)

        struct.pack_into("<IIIII", sec_data, 0x00, thunk_rva, 0, 0, dll_rva, thunk_rva)
        import_rva = sec_vaddr

    if payload:
        sec_data[0x100 : 0x100 + len(payload)] = payload

    buf = bytearray(sec_raw_ptr + len(sec_data))
    buf[0:2] = b"MZ"
    struct.pack_into("<I", buf, 0x3C, pe_off)
    buf[pe_off : pe_off + 4] = b"PE\x00\x00"

    # COFF FileHeader: Machine=AMD64, NumberOfSections=1, SizeOfOptionalHeader=240
    struct.pack_into("<HHIIIHH", buf, coff_off, 0x8664, 1, 0, 0, 0, opt_size, 0x0022)

    # PE32+ OptionalHeader
    struct.pack_into("<H", buf, opt_off, verifier.PE32_PLUS_MAGIC)
    struct.pack_into("<HH", buf, opt_off + 40, *os_version)
    struct.pack_into("<HH", buf, opt_off + 48, *subsystem_version)
    struct.pack_into("<I", buf, opt_off + 108, 16)
    if import_rva:
        struct.pack_into("<II", buf, opt_off + 112 + 8, import_rva, 40)

    # Single .rdata section header
    buf[sec_off : sec_off + 8] = b".rdata\x00\x00"
    struct.pack_into("<IIII", buf, sec_off + 8, len(sec_data), sec_vaddr, len(sec_data), sec_raw_ptr)

    buf[sec_raw_ptr:] = sec_data
    return bytes(buf)


class VerifyWin7PETest(unittest.TestCase):
    def test_accepts_patched_win7_binary(self) -> None:
        payload = b"BCryptGenRandom\x00" + "bcrypt.dll".encode("utf-16le")
        pe = build_synthetic_pe(
            os_version=(6, 0),
            subsystem_version=(6, 0),
            payload=payload,
            import_dll="kernel32.dll",
            import_func="LoadLibraryExW",
        )
        info, errors = verifier.verify_binary(pe, check_win7_symbols=True)
        self.assertEqual(info.os_version, (6, 0))
        self.assertEqual(info.subsystem_version, (6, 0))
        self.assertEqual(info.imports, {"kernel32.dll": ["LoadLibraryExW"]})
        self.assertEqual(errors, [])

    def test_accepts_patched_binary_with_prose_process_prng_reference(self) -> None:
        # Regression test: sealdice-core/utils/random/modes.go embeds UI help text
        # mentioning "Windows ProcessPrng API", which must not trigger a false positive
        # when the Go runtime/syscall layers are patched to BCryptGenRandom/bcrypt.dll.
        ui_text = (
            "Linux getrandom(2) 内核 CRNG（必要时回退 /dev/urandom）；Windows ProcessPrng API"
        ).encode("utf-8")
        payload = b"BCryptGenRandom\x00" + "bcrypt.dll".encode("utf-16le") + ui_text
        pe = build_synthetic_pe(
            os_version=(6, 0),
            subsystem_version=(6, 0),
            payload=payload,
            import_dll="KERNEL32.dll",
            import_func="LoadLibraryExW",
        )
        _, errors = verifier.verify_binary(pe, check_win7_symbols=True)
        self.assertEqual(errors, [])

    def test_rejects_win10_pe_header(self) -> None:
        pe = build_synthetic_pe(os_version=(10, 0), subsystem_version=(10, 0))
        _, errors = verifier.verify_binary(pe, check_win7_symbols=False)
        self.assertEqual(len(errors), 2)
        self.assertIn("10.0", errors[0])
        self.assertIn("10.0", errors[1])

    def test_rejects_win8_pe_header(self) -> None:
        pe = build_synthetic_pe(os_version=(6, 2), subsystem_version=(6, 1))
        _, errors = verifier.verify_binary(pe, check_win7_symbols=False)
        self.assertEqual(len(errors), 1)
        self.assertIn("6.2", errors[0])

    def test_rejects_unpatched_process_prng_markers(self) -> None:
        payload = (
            b"internal/syscall/windows.ProcessPrng\x00"
            b"bcryptprimitives.dll\x00"
            + "bcryptprimitives.dll".encode("utf-16le")
        )
        pe = build_synthetic_pe(os_version=(6, 0), subsystem_version=(6, 0), payload=payload)
        _, errors = verifier.verify_binary(pe, check_win7_symbols=True)
        joined = "\n".join(errors)
        self.assertIn("ASCII bcryptprimitives.dll", joined)
        self.assertIn("UTF-16LE bcryptprimitives.dll", joined)
        self.assertIn("Go syscall symbol internal/syscall/windows.ProcessPrng", joined)
        self.assertIn("NUL-terminated ProcessPrng", joined)
        self.assertIn("BCryptGenRandom", joined)

    def test_rejects_go_syscall_process_prng_symbol_without_dll_marker(self) -> None:
        payload = (
            b"BCryptGenRandom\x00"
            + "bcrypt.dll".encode("utf-16le")
            + b"internal/syscall/windows.ProcessPrng!"
        )
        pe = build_synthetic_pe(os_version=(6, 0), subsystem_version=(6, 0), payload=payload)
        _, errors = verifier.verify_binary(pe, check_win7_symbols=True)
        self.assertEqual(len(errors), 1)
        self.assertIn("Go syscall symbol internal/syscall/windows.ProcessPrng", errors[0])

    def test_rejects_nul_terminated_process_prng_marker(self) -> None:
        payload = b"BCryptGenRandom\x00" + "bcrypt.dll".encode("utf-16le") + b"ProcessPrng\x00"
        pe = build_synthetic_pe(os_version=(6, 0), subsystem_version=(6, 0), payload=payload)
        _, errors = verifier.verify_binary(pe, check_win7_symbols=True)
        self.assertEqual(len(errors), 1)
        self.assertIn("NUL-terminated ProcessPrng", errors[0])

    def test_rejects_mixed_case_bcryptprimitives_dll_markers(self) -> None:
        payload = (
            b"BCryptGenRandom\x00"
            + "bcrypt.dll".encode("utf-16le")
            + b"BCryptPrimitives.dll\x00"
            + "BCRYPTPRIMITIVES.DLL".encode("utf-16le")
        )
        pe = build_synthetic_pe(os_version=(6, 0), subsystem_version=(6, 0), payload=payload)
        _, errors = verifier.verify_binary(pe, check_win7_symbols=True)
        self.assertEqual(len(errors), 2)
        joined = "\n".join(errors)
        self.assertIn("ASCII bcryptprimitives.dll", joined)
        self.assertIn("UTF-16LE bcryptprimitives.dll", joined)

    def test_rejects_forbidden_static_import(self) -> None:
        pe = build_synthetic_pe(
            os_version=(6, 0),
            subsystem_version=(6, 0),
            import_dll="bcryptprimitives.dll",
            import_func="ProcessPrng",
        )
        _, errors = verifier.verify_binary(pe, check_win7_symbols=False)
        joined = "\n".join(errors)
        self.assertIn("bcryptprimitives.dll", joined)
        self.assertIn("ProcessPrng", joined)


if __name__ == "__main__":
    unittest.main()
