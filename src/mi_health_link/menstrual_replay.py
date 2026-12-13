"""Offline ARM64 Unicorn replay of Xiaomi Health's native menstrual/ovulation model.

Loads ``lib/arm64-v8a/libmi-algo-menstrual.so`` read-only from a user-specified local
APK, verifies its fixed SHA-256 digest, and emulates the ARM64 binary in an isolated
Unicorn sandbox with mocked libc/libm and all external I/O disabled.
"""

from __future__ import annotations

import functools
import hashlib
import hmac
import io
import math
import os
import re
import struct
import threading
import zipfile
from collections import defaultdict
from collections.abc import Sequence
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

APK_ENV_VAR = "MI_HEALTH_MENSTRUAL_APK"
CORE_SO_APK_MEMBER = "lib/arm64-v8a/libmi-algo-menstrual.so"
EXPECTED_CORE_SO_SHA256 = (
    "ac3742ffebc45a46bd72346c2924c38ed7b3f32ad422cf927e2d5277638721c8"
)
DEFAULT_TZ_SECONDS = 28800  # Asia/Shanghai (UTC+8)

# Native limits verified against libmi-algo-menstrual.so (MiAlgoMenstrual-0.2.10)
MAX_FEATURE_COUNT = 255  # load_features indexes feature_list with uint8_t
MAX_FEATURE_BYTES = 0xFFFF  # FeatureList.lengths is uint16_t[]
MAX_HISTORY_COUNT = 255  # set_info_history counts are uint8_t

# AArch64 ELF relocation types
_R_AARCH64_GLOB_DAT = 1025
_R_AARCH64_JUMP_SLOT = 1026
_R_AARCH64_RELATIVE = 1027

# ELF segment permission flags
_PF_X = 0x1
_PF_W = 0x2
_PF_R = 0x4

# Isolated guest virtual memory layout
_LIB_BASE = 0x0010_0000
_STUB_BASE = 0x0020_0000
_STUB_SIZE = 0x0000_2000
_CALLBACK_ADDR = _STUB_BASE + 0x1E00
_HALT_ADDR = _STUB_BASE + 0x1F00
_TLS_BASE = 0x0030_0000
_TLS_SIZE = 0x0000_1000
_TM_BUF_ADDR = _TLS_BASE + 0x100
_STACK_BASE = 0x0040_0000
_STACK_SIZE = 0x0010_0000
_HEAP_BASE = 0x0100_0000
_HEAP_SIZE = 0x0100_0000  # 16 MiB

_ARM64_RET = b"\xc0\x03\x5f\xd6"
_ARM64_NOP = b"\x1f\x20\x03\xd5"
_STACK_CANARY = 0x5A17_CAFE_BEEF_4201
_DEFAULT_MAX_INSNS = 200_000_000

_PRINTF_TOKEN_RE = re.compile(r"%(?:%|[-+ #0]*\d*(?:\.\d+)?(?:hh|h|ll|l|z)?[diuoxXfFeEgGaAcsp])")

_SO_CACHE_LOCK = threading.Lock()
_SO_CACHE: dict[tuple[str, int, int], bytes] = {}


def _page_down(addr: int) -> int:
    return addr & ~0xFFF


def _page_up(addr: int) -> int:
    return (addr + 0xFFF) & ~0xFFF


def _u64_to_f64(bits: int) -> float:
    return struct.unpack("<d", struct.pack("<Q", bits & 0xFFFFFFFFFFFFFFFF))[0]


def _f64_to_u64(val: float) -> int:
    return struct.unpack("<Q", struct.pack("<d", float(val)))[0]


def _u32_to_f32(bits: int) -> float:
    return struct.unpack("<f", struct.pack("<I", bits & 0xFFFFFFFF))[0]


def _f32_to_u32(val: float) -> int:
    try:
        return struct.unpack("<I", struct.pack("<f", float(val)))[0]
    except OverflowError:
        return struct.unpack("<I", struct.pack("<f", math.copysign(math.inf, val)))[0]


def _to_signed_i32(val: int) -> int:
    val &= 0xFFFFFFFF
    return val - 0x100000000 if val & 0x80000000 else val


def _validate_u32(name: str, value: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{name} must be an int, got {type(value).__name__}")
    if not (0 <= value <= 0xFFFFFFFF):
        raise ValueError(f"{name} must be a uint32 Unix timestamp in seconds, got {value}")
    return value


def _validate_u8_positive(name: str, value: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{name} must be an int, got {type(value).__name__}")
    if not (1 <= value <= 255):
        raise ValueError(f"{name} must be in 1..255, got {value}")
    return value


def resolve_apk_path(apk_path: str | os.PathLike[str] | None = None) -> Path | None:
    """Resolve the local APK path from explicit argument or MI_HEALTH_MENSTRUAL_APK.

    Returns ``None`` when neither is configured; users must explicitly supply
    their own legally obtained Mi Fitness APK.
    """
    if apk_path is not None:
        cleaned = os.fspath(apk_path).strip()
        if cleaned:
            return Path(cleaned)
    env_val = os.environ.get(APK_ENV_VAR, "").strip()
    if env_val:
        return Path(env_val)
    return None


def load_verified_core_so(apk_path: str | os.PathLike[str] | None = None) -> bytes:
    """Read ``libmi-algo-menstrual.so`` read-only from the user-supplied APK and verify SHA-256."""
    path = resolve_apk_path(apk_path)
    if path is None:
        raise FileNotFoundError(
            f"No APK configured; set {APK_ENV_VAR} or pass apk_path with your own "
            "legally obtained Mi Fitness APK"
        )
    try:
        resolved = path.resolve(strict=True)
        stat = resolved.stat()
    except FileNotFoundError as exc:
        raise FileNotFoundError(
            f"APK not found at {path!s}; set {APK_ENV_VAR} or pass apk_path"
        ) from exc

    cache_key = (str(resolved), stat.st_mtime_ns, stat.st_size)
    with _SO_CACHE_LOCK:
        cached = _SO_CACHE.get(cache_key)
    if cached is not None:
        return cached

    with zipfile.ZipFile(resolved, "r") as zf:
        try:
            so_bytes = zf.read(CORE_SO_APK_MEMBER)
        except KeyError as exc:
            raise FileNotFoundError(
                f"APK {resolved!s} does not contain {CORE_SO_APK_MEMBER}"
            ) from exc

    actual_sha256 = hashlib.sha256(so_bytes).hexdigest()
    if not hmac.compare_digest(actual_sha256, EXPECTED_CORE_SO_SHA256):
        raise ValueError(
            f"SHA-256 mismatch for {CORE_SO_APK_MEMBER} in {resolved!s}: "
            f"expected {EXPECTED_CORE_SO_SHA256}, got {actual_sha256}"
        )

    with _SO_CACHE_LOCK:
        _SO_CACHE[cache_key] = so_bytes
    return so_bytes


class _MenstrualArm64Sandbox:
    """Isolated ARM64 Unicorn emulator for libmi-algo-menstrual.so (no external I/O)."""

    def __init__(
        self,
        so_bytes: bytes,
        *,
        tz_seconds: int = DEFAULT_TZ_SECONDS,
        capture_logs: bool = False,
    ) -> None:
        try:
            from elftools.elf.elffile import ELFFile
            from unicorn import (
                UC_ARCH_ARM64,
                UC_HOOK_CODE,
                UC_HOOK_INTR,
                UC_MODE_ARM,
                UC_PROT_EXEC,
                UC_PROT_READ,
                UC_PROT_WRITE,
                Uc,
            )
            from unicorn import arm64_const as c
        except ImportError as exc:
            raise ImportError(
                "menstrual_replay requires 'unicorn' and 'pyelftools' to emulate "
                "libmi-algo-menstrual.so offline"
            ) from exc

        actual_sha256 = hashlib.sha256(so_bytes).hexdigest()
        if not hmac.compare_digest(actual_sha256, EXPECTED_CORE_SO_SHA256):
            raise ValueError(
                f"SHA-256 mismatch for core library bytes: "
                f"expected {EXPECTED_CORE_SO_SHA256}, got {actual_sha256}"
            )

        self._c = c
        self._ELFFile = ELFFile
        self._UC_PROT_READ = UC_PROT_READ
        self._UC_PROT_WRITE = UC_PROT_WRITE
        self._UC_PROT_EXEC = UC_PROT_EXEC
        self._save_regs = (
            [getattr(c, f"UC_ARM64_REG_X{i}") for i in range(29)]
            + [c.UC_ARM64_REG_FP, c.UC_ARM64_REG_LR, c.UC_ARM64_REG_SP]
            + [getattr(c, f"UC_ARM64_REG_Q{i}") for i in range(32)]
        )

        self.tz_seconds = tz_seconds
        self.tz = timezone(timedelta(seconds=tz_seconds))
        self.capture_logs = capture_logs
        self.logs: list[str] = []
        self.callback_states: list[int] = []

        self.uc = Uc(UC_ARCH_ARM64, UC_MODE_ARM)

        # Enable ARM64 floating-point / ASIMD instructions (FPEN = 0b11)
        cpacr = self.uc.reg_read(c.UC_ARM64_REG_CPACR_EL1)
        self.uc.reg_write(c.UC_ARM64_REG_CPACR_EL1, cpacr | (0x3 << 20))

        # Stub & halt page (RX only)
        self.uc.mem_map(_STUB_BASE, _STUB_SIZE, UC_PROT_READ | UC_PROT_EXEC)
        self.uc.mem_write(_CALLBACK_ADDR, _ARM64_RET)
        self.uc.mem_write(_HALT_ADDR, _ARM64_NOP)

        # TLS page (RW only) with stack canary at +40 and static struct tm buffer
        self.uc.mem_map(_TLS_BASE, _TLS_SIZE, UC_PROT_READ | UC_PROT_WRITE)
        self.uc.mem_write(_TLS_BASE + 40, struct.pack("<Q", _STACK_CANARY))
        self.uc.reg_write(c.UC_ARM64_REG_TPIDR_EL0, _TLS_BASE)

        # Stack (RW only)
        self.uc.mem_map(_STACK_BASE, _STACK_SIZE, UC_PROT_READ | UC_PROT_WRITE)
        self.uc.reg_write(c.UC_ARM64_REG_SP, _STACK_BASE + _STACK_SIZE - 0x100)

        # Heap (RW only) with simple 16-byte-aligned size-bucketed free list
        self.uc.mem_map(_HEAP_BASE, _HEAP_SIZE, UC_PROT_READ | UC_PROT_WRITE)
        self._heap_cursor = _HEAP_BASE
        self._alloc_sizes: dict[int, int] = {}
        self._free_buckets: dict[int, list[int]] = defaultdict(list)

        self.exports: dict[str, int] = {}
        self._stub_to_name: dict[int, str] = {}
        self._name_to_stub: dict[str, int] = {}
        self._next_stub = _STUB_BASE

        self._pending_qsort: tuple[int, int, int, int, int] | None = None
        self._fatal_error: str | None = None

        self._load_elf(so_bytes)

        self.uc.hook_add(
            UC_HOOK_CODE,
            self._on_stub_code,
            begin=_STUB_BASE,
            end=_STUB_BASE + _STUB_SIZE - 1,
        )
        self.uc.hook_add(UC_HOOK_INTR, self._on_intr)

    def _alloc_stub(self, name: str) -> int:
        if name in self._name_to_stub:
            return self._name_to_stub[name]
        addr = self._next_stub
        if addr + 4 >= _CALLBACK_ADDR:
            raise RuntimeError("External symbol stub table exhausted")
        self._next_stub += 4
        self.uc.mem_write(addr, _ARM64_RET)
        self._name_to_stub[name] = addr
        self._stub_to_name[addr] = name
        return addr

    def _elf_flags_to_uc_prot(self, p_flags: int) -> int:
        prot = 0
        if p_flags & _PF_R:
            prot |= self._UC_PROT_READ
        if p_flags & _PF_W:
            prot |= self._UC_PROT_WRITE
        if p_flags & _PF_X:
            prot |= self._UC_PROT_EXEC
        return prot

    def _load_elf(self, so_bytes: bytes) -> None:
        elf = self._ELFFile(io.BytesIO(so_bytes))
        if elf.header["e_machine"] != "EM_AARCH64":
            raise ValueError(f"Expected EM_AARCH64 ELF, got {elf.header['e_machine']}")

        load_segs = [s for s in elf.iter_segments() if s["p_type"] == "PT_LOAD"]
        if not load_segs:
            raise ValueError("ELF contains no PT_LOAD segments")

        # Compute exact per-page permissions across PT_LOAD segments (W^X preserved)
        page_prots: dict[int, int] = {}
        for seg in load_segs:
            start = _page_down(seg["p_vaddr"])
            end = _page_up(seg["p_vaddr"] + seg["p_memsz"])
            prot = self._elf_flags_to_uc_prot(seg["p_flags"])
            for page in range(start, end, 0x1000):
                page_prots[page] = page_prots.get(page, 0) | prot

        # Coalesce contiguous pages with identical permissions
        sorted_pages = sorted(page_prots.items())
        run_start, run_prot = sorted_pages[0]
        run_end = run_start + 0x1000
        for page, prot in sorted_pages[1:]:
            if page == run_end and prot == run_prot:
                run_end += 0x1000
            else:
                self.uc.mem_map(_LIB_BASE + run_start, run_end - run_start, run_prot)
                run_start, run_prot, run_end = page, prot, page + 0x1000
        self.uc.mem_map(_LIB_BASE + run_start, run_end - run_start, run_prot)

        for seg in load_segs:
            data = seg.data()
            if data:
                self.uc.mem_write(_LIB_BASE + seg["p_vaddr"], data)

        dynsym = elf.get_section_by_name(".dynsym")
        if dynsym is None:
            raise ValueError("ELF missing .dynsym section")

        for sym in dynsym.iter_symbols():
            if sym.name and sym["st_shndx"] != "SHN_UNDEF" and sym["st_value"] != 0:
                self.exports[sym.name] = _LIB_BASE + sym["st_value"]

        for sec in elf.iter_sections():
            if sec["sh_type"] != "SHT_RELA":
                continue
            for rel in sec.iter_relocations():
                r_type = rel["r_info_type"]
                r_offset = rel["r_offset"]
                r_addend = rel["r_addend"]
                target_va = _LIB_BASE + r_offset

                if r_type == _R_AARCH64_RELATIVE:
                    val = (_LIB_BASE + r_addend) & 0xFFFFFFFFFFFFFFFF
                    self.uc.mem_write(target_va, struct.pack("<Q", val))
                elif r_type in (_R_AARCH64_GLOB_DAT, _R_AARCH64_JUMP_SLOT):
                    sym = dynsym.get_symbol(rel["r_info_sym"])
                    if sym["st_shndx"] == "SHN_UNDEF":
                        sym_addr = self._alloc_stub(sym.name)
                    else:
                        sym_addr = _LIB_BASE + sym["st_value"]
                    val = (sym_addr + r_addend) & 0xFFFFFFFFFFFFFFFF
                    self.uc.mem_write(target_va, struct.pack("<Q", val))
                else:
                    raise RuntimeError(f"Unsupported AArch64 relocation type: {r_type}")

    def malloc(self, size: int) -> int:
        if size < 0 or size > _HEAP_SIZE:
            return 0
        aligned = max(16, (size + 15) & ~15)
        bucket = self._free_buckets.get(aligned)
        if bucket:
            ptr = bucket.pop()
            self._alloc_sizes[ptr] = aligned
            return ptr
        if self._heap_cursor + aligned > _HEAP_BASE + _HEAP_SIZE:
            return 0
        ptr = self._heap_cursor
        self._heap_cursor += aligned
        self._alloc_sizes[ptr] = aligned
        return ptr

    def free(self, ptr: int) -> None:
        if ptr == 0:
            return
        aligned = self._alloc_sizes.pop(ptr, None)
        if aligned is not None:
            self._free_buckets[aligned].append(ptr)

    def _read_cstr(self, ptr: int, max_len: int = 512) -> str:
        if ptr == 0:
            return "(null)"
        out = bytearray()
        for off in range(0, max_len, 64):
            try:
                chunk = bytes(self.uc.mem_read(ptr + off, 64))
            except Exception:
                break
            nul = chunk.find(0)
            if nul != -1:
                out.extend(chunk[:nul])
                break
            out.extend(chunk)
        return out.decode("utf-8", errors="replace")

    def _format_android_log(self, fmt: str) -> str:
        c = self._c
        gp_regs = [
            self.uc.reg_read(getattr(c, f"UC_ARM64_REG_X{i}")) for i in range(3, 8)
        ]
        fp_regs = [
            _u64_to_f64(self.uc.reg_read(getattr(c, f"UC_ARM64_REG_D{i}")))
            for i in range(8)
        ]
        sp = self.uc.reg_read(c.UC_ARM64_REG_SP)
        gp_idx = 0
        fp_idx = 0
        stack_idx = 0

        def next_int() -> int:
            nonlocal gp_idx, stack_idx
            if gp_idx < len(gp_regs):
                val = gp_regs[gp_idx]
                gp_idx += 1
                return val
            val = struct.unpack(
                "<Q", bytes(self.uc.mem_read(sp + stack_idx * 8, 8))
            )[0]
            stack_idx += 1
            return val

        def next_float() -> float:
            nonlocal fp_idx, stack_idx
            if fp_idx < len(fp_regs):
                val = fp_regs[fp_idx]
                fp_idx += 1
                return val
            val = struct.unpack(
                "<d", bytes(self.uc.mem_read(sp + stack_idx * 8, 8))
            )[0]
            stack_idx += 1
            return val

        def repl(match: re.Match[str]) -> str:
            tok = match.group(0)
            if tok == "%%":
                return "%"
            spec = tok[-1]
            try:
                if spec in ("d", "i"):
                    raw = next_int()
                    val = raw - (1 << 64) if ("l" in tok and raw & (1 << 63)) else _to_signed_i32(raw)
                    return str(val)
                if spec == "u":
                    raw = next_int()
                    return str(raw if "l" in tok else (raw & 0xFFFFFFFF))
                if spec in ("x", "X"):
                    raw = next_int()
                    val = raw if "l" in tok else (raw & 0xFFFFFFFF)
                    return format(val, spec)
                if spec == "p":
                    return f"0x{next_int():x}"
                if spec in ("f", "F", "e", "E", "g", "G"):
                    return f"{next_float():.6g}" if spec in ("g", "G") else f"{next_float():.6f}"
                if spec == "s":
                    return self._read_cstr(next_int())
                if spec == "c":
                    return chr(next_int() & 0xFF)
            except Exception:
                return tok
            return tok

        return _PRINTF_TOKEN_RE.sub(repl, fmt)

    def _on_intr(self, uc: Any, intno: int, _user_data: object) -> None:
        pc = uc.reg_read(self._c.UC_ARM64_REG_PC)
        self._fatal_error = f"Blocked guest interrupt/syscall {intno} at 0x{pc:x}"
        uc.emu_stop()

    def _on_stub_code(
        self, uc: Any, address: int, _size: int, _user_data: object
    ) -> None:
        c = self._c
        if address == _HALT_ADDR:
            uc.emu_stop()
            return
        if address == _CALLBACK_ADDR:
            state = uc.reg_read(c.UC_ARM64_REG_X0) & 0xFF
            self.callback_states.append(state)
            return

        name = self._stub_to_name.get(address)
        if name is None:
            return

        if name == "malloc":
            size = uc.reg_read(c.UC_ARM64_REG_X0)
            uc.reg_write(c.UC_ARM64_REG_X0, self.malloc(size))
        elif name == "free":
            ptr = uc.reg_read(c.UC_ARM64_REG_X0)
            self.free(ptr)
        elif name == "memset":
            dst = uc.reg_read(c.UC_ARM64_REG_X0)
            val = uc.reg_read(c.UC_ARM64_REG_X1) & 0xFF
            n = uc.reg_read(c.UC_ARM64_REG_X2)
            if n > 0:
                uc.mem_write(dst, bytes([val]) * n)
            uc.reg_write(c.UC_ARM64_REG_X0, dst)
        elif name in ("memcpy", "memmove"):
            dst = uc.reg_read(c.UC_ARM64_REG_X0)
            src = uc.reg_read(c.UC_ARM64_REG_X1)
            n = uc.reg_read(c.UC_ARM64_REG_X2)
            if n > 0:
                data = bytes(uc.mem_read(src, n))
                uc.mem_write(dst, data)
            uc.reg_write(c.UC_ARM64_REG_X0, dst)
        elif name == "localtime":
            timep = uc.reg_read(c.UC_ARM64_REG_X0)
            ts = struct.unpack("<q", bytes(uc.mem_read(timep, 8)))[0]
            try:
                dt = datetime.fromtimestamp(ts, tz=self.tz)
            except (OverflowError, OSError, ValueError):
                uc.reg_write(c.UC_ARM64_REG_X0, 0)
                return
            tm_wday = (dt.weekday() + 1) % 7
            tm_yday = dt.timetuple().tm_yday - 1
            packed = struct.pack(
                "<iiiiiiiii4xqQ",
                dt.second,
                dt.minute,
                dt.hour,
                dt.day,
                dt.month - 1,
                dt.year - 1900,
                tm_wday,
                tm_yday,
                0,
                self.tz_seconds,
                0,
            )
            uc.mem_write(_TM_BUF_ADDR, packed)
            uc.reg_write(c.UC_ARM64_REG_X0, _TM_BUF_ADDR)
        elif name == "mktime":
            tm_ptr = uc.reg_read(c.UC_ARM64_REG_X0)
            sec, minute, hour, mday, mon, year = struct.unpack(
                "<iiiiii", bytes(uc.mem_read(tm_ptr, 24))
            )
            try:
                total_months = (year + 1900) * 12 + mon
                norm_year, norm_mon0 = divmod(total_months, 12)
                dt = datetime(norm_year, norm_mon0 + 1, 1, tzinfo=self.tz) + timedelta(
                    days=mday - 1, hours=hour, minutes=minute, seconds=sec
                )
                ts = int(dt.timestamp())
            except (OverflowError, OSError, ValueError):
                uc.reg_write(c.UC_ARM64_REG_X0, 0xFFFFFFFFFFFFFFFF)
                return
            tm_wday = (dt.weekday() + 1) % 7
            tm_yday = dt.timetuple().tm_yday - 1
            packed = struct.pack(
                "<iiiiiiiii4xqQ",
                dt.second,
                dt.minute,
                dt.hour,
                dt.day,
                dt.month - 1,
                dt.year - 1900,
                tm_wday,
                tm_yday,
                0,
                self.tz_seconds,
                0,
            )
            uc.mem_write(tm_ptr, packed)
            uc.reg_write(c.UC_ARM64_REG_X0, ts & 0xFFFFFFFFFFFFFFFF)
        elif name == "pow":
            x = _u64_to_f64(uc.reg_read(c.UC_ARM64_REG_D0))
            y = _u64_to_f64(uc.reg_read(c.UC_ARM64_REG_D1))
            if math.isnan(x) or math.isnan(y):
                res = math.nan
            elif x == 0.0 and y < 0.0:
                res = math.inf
            else:
                try:
                    res = math.pow(x, y)
                except OverflowError:
                    res = math.inf
                except ValueError:
                    res = math.nan
            uc.reg_write(c.UC_ARM64_REG_D0, _f64_to_u64(res))
        elif name == "log":
            x = _u64_to_f64(uc.reg_read(c.UC_ARM64_REG_D0))
            if math.isnan(x) or x < 0.0:
                res = math.nan
            elif x == 0.0:
                res = -math.inf
            elif math.isinf(x):
                res = math.inf
            else:
                res = math.log(x)
            uc.reg_write(c.UC_ARM64_REG_D0, _f64_to_u64(res))
        elif name == "exp":
            x = _u64_to_f64(uc.reg_read(c.UC_ARM64_REG_D0))
            if math.isnan(x):
                res = math.nan
            else:
                try:
                    res = math.exp(x)
                except OverflowError:
                    res = math.inf if x > 0 else 0.0
            uc.reg_write(c.UC_ARM64_REG_D0, _f64_to_u64(res))
        elif name == "sinf":
            x = _u32_to_f32(uc.reg_read(c.UC_ARM64_REG_S0))
            res = math.nan if (math.isnan(x) or math.isinf(x)) else math.sin(x)
            uc.reg_write(c.UC_ARM64_REG_S0, _f32_to_u32(res))
        elif name == "cosf":
            x = _u32_to_f32(uc.reg_read(c.UC_ARM64_REG_S0))
            res = math.nan if (math.isnan(x) or math.isinf(x)) else math.cos(x)
            uc.reg_write(c.UC_ARM64_REG_S0, _f32_to_u32(res))
        elif name == "atanf":
            x = _u32_to_f32(uc.reg_read(c.UC_ARM64_REG_S0))
            res = math.nan if math.isnan(x) else math.atan(x)
            uc.reg_write(c.UC_ARM64_REG_S0, _f32_to_u32(res))
        elif name == "qsort":
            base = uc.reg_read(c.UC_ARM64_REG_X0)
            nmemb = uc.reg_read(c.UC_ARM64_REG_X1)
            size = uc.reg_read(c.UC_ARM64_REG_X2)
            compar = uc.reg_read(c.UC_ARM64_REG_X3)
            lr = uc.reg_read(c.UC_ARM64_REG_LR)
            self._pending_qsort = (base, nmemb, size, compar, lr)
            uc.emu_stop()
        elif name == "__android_log_print":
            if self.capture_logs:
                tag = self._read_cstr(uc.reg_read(c.UC_ARM64_REG_X1))
                fmt = self._read_cstr(uc.reg_read(c.UC_ARM64_REG_X2))
                self.logs.append(f"[{tag}] {self._format_android_log(fmt)}")
            uc.reg_write(c.UC_ARM64_REG_X0, 0)
        elif name in (
            "printf",
            "putchar",
            "clock",
            "__cxa_finalize",
            "__cxa_atexit",
            "__register_atfork",
        ):
            # External I/O disabled; no-op returning 0
            uc.reg_write(c.UC_ARM64_REG_X0, 0)
        elif name == "vsnprintf":
            buf = uc.reg_read(c.UC_ARM64_REG_X0)
            sz = uc.reg_read(c.UC_ARM64_REG_X1)
            if buf and sz > 0:
                uc.mem_write(buf, b"\x00")
            uc.reg_write(c.UC_ARM64_REG_X0, 0)
        elif name in ("exit", "__stack_chk_fail"):
            self._fatal_error = f"Native library aborted via {name}"
            uc.emu_stop()
        else:
            self._fatal_error = f"Unhandled external symbol: {name}"
            uc.emu_stop()

    def _run_qsort(self, base: int, nmemb: int, size: int, compar: int) -> None:
        if nmemb <= 1 or size == 0:
            return
        raw = bytes(self.uc.mem_read(base, nmemb * size))
        elems = [raw[i * size : (i + 1) * size] for i in range(nmemb)]

        saved = {r: self.uc.reg_read(r) for r in self._save_regs}
        scratch_a = self.malloc(size)
        scratch_b = self.malloc(size)
        if not scratch_a or not scratch_b:
            raise RuntimeError("Out of emulated heap memory during qsort")
        try:

            def cmp_fn(a: bytes, b: bytes) -> int:
                self.uc.mem_write(scratch_a, a)
                self.uc.mem_write(scratch_b, b)
                return _to_signed_i32(self.call(compar, scratch_a, scratch_b))

            elems.sort(key=functools.cmp_to_key(cmp_fn))
            self.uc.mem_write(base, b"".join(elems))
        finally:
            self.free(scratch_a)
            self.free(scratch_b)
            for reg, val in saved.items():
                self.uc.reg_write(reg, val)

    def call(
        self, addr: int, *args: int, max_insns: int = _DEFAULT_MAX_INSNS
    ) -> int:
        c = self._c
        if len(args) > 8:
            raise ValueError("ARM64 register call supports at most 8 arguments")
        for idx, val in enumerate(args):
            self.uc.reg_write(
                getattr(c, f"UC_ARM64_REG_X{idx}"), val & 0xFFFFFFFFFFFFFFFF
            )
        self.uc.reg_write(c.UC_ARM64_REG_LR, _HALT_ADDR)

        pc = addr
        while True:
            self._pending_qsort = None
            self._fatal_error = None
            self.uc.emu_start(pc, _HALT_ADDR, count=max_insns)
            if self._fatal_error is not None:
                raise RuntimeError(self._fatal_error)
            if self._pending_qsort is not None:
                base, nmemb, size, compar, ret_pc = self._pending_qsort
                self._pending_qsort = None
                self._run_qsort(base, nmemb, size, compar)
                pc = ret_pc
                continue
            cur_pc = self.uc.reg_read(c.UC_ARM64_REG_PC)
            if cur_pc != _HALT_ADDR:
                raise RuntimeError(
                    f"Emulation halted before return at 0x{cur_pc:x} "
                    f"(instruction limit {max_insns} exceeded?)"
                )
            return self.uc.reg_read(c.UC_ARM64_REG_X0)


def _unpack_basal_temp_info(raw: bytes) -> dict[str, Any]:
    cur_date, base_temp, baseline, diff_temp, status = struct.unpack("<I4xfffi", raw)
    return {
        "currentDate": int(cur_date),
        "baseTemp": float(base_temp),
        "baseline": float(baseline),
        "diffTemp": float(diff_temp),
        "status": int(status),
    }


def _unpack_menstrual_cycle_info(raw: bytes) -> tuple[int, list[dict[str, int]]]:
    cur_date = struct.unpack_from("<I", raw, 0)[0]
    mcycle = int(raw[80])
    tcycle = int(raw[81])
    status = struct.unpack_from("<i", raw, 84)[0]

    rows: list[dict[str, int]] = []
    for row_id, offset in ((0, 8), (1, 32), (2, 56)):
        start_ts, end_ts, ovul_ts = struct.unpack_from("<I4xI4xI", raw, offset)
        rows.append(
            {
                "id": row_id,
                "startTime": int(start_ts),
                "endTime": int(end_ts),
                "ovulationTime": int(ovul_ts),
                "cursePeriod": mcycle,
                "menstrualPeriod": tcycle,
                "status": int(status),
            }
        )
    return int(cur_date), rows


def _run_native_replay(
    features: Sequence[bytes],
    starts: Sequence[int],
    ends: Sequence[int],
    cycle_days: int,
    period_days: int,
    next_start: int,
    next_end: int,
    next_ovulation: int,
    as_of: int,
    tz_seconds: int = DEFAULT_TZ_SECONDS,
    *,
    apk_path: str | os.PathLike[str] | None = None,
    trend_times: Sequence[int] | None = None,
    capture_logs: bool = False,
) -> dict[str, Any]:
    if isinstance(tz_seconds, bool) or not isinstance(tz_seconds, int):
        raise TypeError(f"tz_seconds must be an int, got {type(tz_seconds).__name__}")
    if not (-86400 < tz_seconds < 86400):
        raise ValueError(f"tz_seconds must be strictly between -86400 and 86400, got {tz_seconds}")

    cycle_days = _validate_u8_positive("cycle_days", cycle_days)
    period_days = _validate_u8_positive("period_days", period_days)
    next_start = _validate_u32("next_start", next_start)
    next_end = _validate_u32("next_end", next_end)
    next_ovulation = _validate_u32("next_ovulation", next_ovulation)
    as_of = _validate_u32("as_of", as_of)

    feature_blobs: list[bytes] = []
    for idx, feat in enumerate(features):
        if not isinstance(feat, (bytes, bytearray, memoryview)):
            raise TypeError(f"features[{idx}] must be bytes-like, got {type(feat).__name__}")
        blob = bytes(feat)
        if len(blob) > MAX_FEATURE_BYTES:
            raise ValueError(
                f"features[{idx}] length {len(blob)} exceeds native uint16 limit {MAX_FEATURE_BYTES}"
            )
        feature_blobs.append(blob)

    if len(feature_blobs) > MAX_FEATURE_COUNT:
        raise ValueError(
            f"features count {len(feature_blobs)} exceeds native uint8 feature_index limit "
            f"{MAX_FEATURE_COUNT} (Android queries a 60-day window)"
        )

    start_list = [_validate_u32(f"starts[{i}]", v) for i, v in enumerate(starts)]
    end_list = [_validate_u32(f"ends[{i}]", v) for i, v in enumerate(ends)]
    if len(start_list) > MAX_HISTORY_COUNT:
        raise ValueError(f"starts count {len(start_list)} exceeds native uint8 limit {MAX_HISTORY_COUNT}")
    if len(end_list) > MAX_HISTORY_COUNT:
        raise ValueError(f"ends count {len(end_list)} exceeds native uint8 limit {MAX_HISTORY_COUNT}")

    if trend_times is not None:
        query_times = [_validate_u32(f"trend_times[{i}]", v) for i, v in enumerate(trend_times)]
    else:
        query_times = []

    so_bytes = load_verified_core_so(apk_path)
    sandbox = _MenstrualArm64Sandbox(
        so_bytes, tz_seconds=tz_seconds, capture_logs=capture_logs
    )

    ctx = sandbox.call(sandbox.exports["mi_algo_mentrual_init"])
    if ctx == 0:
        raise RuntimeError("mi_algo_mentrual_init returned NULL")

    tz_byte = tz_seconds & 0xFF
    try:
        reg_rc = _to_signed_i32(
            sandbox.call(
                sandbox.exports["mi_algo_mscycle_report_reg"],
                ctx,
                _CALLBACK_ADDR,
            )
        )
        if reg_rc != 0:
            raise RuntimeError(f"mi_algo_mscycle_report_reg failed with rc={reg_rc}")

        # 1. FeatureList { uint8_t **data; uint16_t *lengths; int32_t count; }
        n_feat = len(feature_blobs)
        ptrs_buf = sandbox.malloc(max(1, n_feat) * 8)
        lens_buf = sandbox.malloc(max(1, n_feat) * 2)
        for i, blob in enumerate(feature_blobs):
            f_ptr = sandbox.malloc(max(1, len(blob)))
            if blob:
                sandbox.uc.mem_write(f_ptr, blob)
            sandbox.uc.mem_write(ptrs_buf + i * 8, struct.pack("<Q", f_ptr))
            sandbox.uc.mem_write(lens_buf + i * 2, struct.pack("<H", len(blob)))

        flist_ptr = sandbox.malloc(24)
        sandbox.uc.mem_write(flist_ptr, struct.pack("<QQi4x", ptrs_buf, lens_buf, n_feat))
        set_feat_rc = _to_signed_i32(
            sandbox.call(
                sandbox.exports["mi_algo_menstrual_set_feature_list"],
                ctx,
                flist_ptr,
            )
        )
        if set_feat_rc != 0:
            raise RuntimeError(
                f"mi_algo_menstrual_set_feature_list failed with rc={set_feat_rc}"
            )

        # 2. Populate basal temperature series via mi_algo_menstrual_get_basaltemp
        day_buf = sandbox.malloc(8)
        temp_info_buf = sandbox.malloc(24)
        basal_temps: list[dict[str, Any]] = []
        basaltemp_rc = 0
        targets = query_times if query_times else [as_of]
        for ts in targets:
            sandbox.uc.mem_write(day_buf, struct.pack("<IB3x", ts, tz_byte))
            sandbox.uc.mem_write(temp_info_buf, b"\x00" * 24)
            basaltemp_rc = _to_signed_i32(
                sandbox.call(
                    sandbox.exports["mi_algo_menstrual_get_basaltemp"],
                    ctx,
                    day_buf,
                    temp_info_buf,
                )
            )
            if basaltemp_rc != 0:
                raise RuntimeError(
                    f"mi_algo_menstrual_get_basaltemp failed with rc={basaltemp_rc}"
                )
            basal_temps.append(
                _unpack_basal_temp_info(bytes(sandbox.uc.mem_read(temp_info_buf, 24)))
            )

        # 3. Historical cycle settings:
        # JNI MenstrualSettingRequest maps:
        #   userMenstrualCycle (w1 / mcycle / cursePeriod) = period_days (bleeding length)
        #   userMenstrualDuration (w2 / tcycle / menstrualPeriod) = cycle_days (cycle length)
        starts_ptr = 0
        if start_list:
            starts_ptr = sandbox.malloc(len(start_list) * 4)
            sandbox.uc.mem_write(
                starts_ptr, struct.pack(f"<{len(start_list)}I", *start_list)
            )
        ends_ptr = 0
        if end_list:
            ends_ptr = sandbox.malloc(len(end_list) * 4)
            sandbox.uc.mem_write(
                ends_ptr, struct.pack(f"<{len(end_list)}I", *end_list)
            )
        hist_rc = _to_signed_i32(
            sandbox.call(
                sandbox.exports["mi_algo_menstrual_set_info_history"],
                ctx,
                period_days,
                cycle_days,
                starts_ptr,
                len(start_list),
                ends_ptr,
                len(end_list),
            )
        )
        if hist_rc != 0:
            raise RuntimeError(
                f"mi_algo_menstrual_set_info_history failed with rc={hist_rc}"
            )

        # 4. Predict cycles via mi_algo_menstrual_get_cycle
        day_cur = sandbox.malloc(8)
        day_ns = sandbox.malloc(8)
        day_ne = sandbox.malloc(8)
        day_no = sandbox.malloc(8)
        for ptr, ts in (
            (day_cur, as_of),
            (day_ns, next_start),
            (day_ne, next_end),
            (day_no, next_ovulation),
        ):
            sandbox.uc.mem_write(ptr, struct.pack("<IB3x", ts, tz_byte))

        out_info_buf = sandbox.malloc(88)
        sandbox.uc.mem_write(out_info_buf, b"\x00" * 88)
        cycle_rc = _to_signed_i32(
            sandbox.call(
                sandbox.exports["mi_algo_menstrual_get_cycle"],
                ctx,
                day_cur,
                day_ns,
                day_ne,
                day_no,
                out_info_buf,
            )
        )
        # Native returns 0 normally, and 4 when ovulation shift was clamped by +/-15 days
        # (in both cases it writes full output and invokes callback state=1).
        if cycle_rc not in (0, 4):
            hint = ""
            if cycle_rc == 3 and n_feat >= 128:
                hint = (
                    " (native basal_temp_array_size returns signed int8_t, "
                    "max 127 distinct days)"
                )
            elif cycle_rc == 2 and next_start == next_end:
                hint = " (native rejects next_start == next_end)"
            raise RuntimeError(
                f"mi_algo_menstrual_get_cycle failed with rc={cycle_rc}{hint}"
            )

        raw_cycle = bytes(sandbox.uc.mem_read(out_info_buf, 88))
        cur_date, rows = _unpack_menstrual_cycle_info(raw_cycle)

        return {
            "cycles": rows,
            "basalTemp": basal_temps[-1],
            "basalTemps": basal_temps,
            "currentDate": cur_date,
            "basaltempRc": basaltemp_rc,
            "cycleRc": cycle_rc,
            "callbackStates": list(sandbox.callback_states),
            "nativeLogs": list(sandbox.logs),
        }
    finally:
        sandbox.call(sandbox.exports["mi_algo_mentrual_finish"], ctx)


def replay(
    features: list[bytes],
    starts: list[int],
    ends: list[int],
    cycle_days: int,
    period_days: int,
    next_start: int,
    next_end: int,
    next_ovulation: int,
    as_of: int,
    tz_seconds: int = DEFAULT_TZ_SECONDS,
    *,
    apk_path: str | os.PathLike[str] | None = None,
) -> list[dict[str, int]]:
    """Run Xiaomi Health's native menstrual/ovulation model offline via ARM64 Unicorn.

    Pure function mirroring ``MenstrualAlgoNative.setAlgoParams``. Each entry in
    ``features`` must already have its ``FitnessDataHeader`` stripped. All dates are
    Unix timestamps in seconds.

    Returns the three native ``algo_curse`` rows (``id`` 0, 1, 2) with keys:
    ``id``, ``startTime``, ``endTime``, ``ovulationTime``, ``cursePeriod``,
    ``menstrualPeriod``, ``status``.
    """
    result = _run_native_replay(
        features=features,
        starts=starts,
        ends=ends,
        cycle_days=cycle_days,
        period_days=period_days,
        next_start=next_start,
        next_end=next_end,
        next_ovulation=next_ovulation,
        as_of=as_of,
        tz_seconds=tz_seconds,
        apk_path=apk_path,
        capture_logs=False,
    )
    return result["cycles"]


def replay_debug(
    features: list[bytes],
    starts: list[int],
    ends: list[int],
    cycle_days: int,
    period_days: int,
    next_start: int,
    next_end: int,
    next_ovulation: int,
    as_of: int,
    tz_seconds: int = DEFAULT_TZ_SECONDS,
    *,
    apk_path: str | os.PathLike[str] | None = None,
    trend_times: Sequence[int] | None = None,
    capture_logs: bool = True,
) -> dict[str, Any]:
    """Run offline native replay and return full diagnostics (no stdout/stderr output).

    Returns a dictionary containing:
    - ``cycles``: the 3 native ``algo_curse`` rows (same as ``replay()``)
    - ``basalTemp``: the ``BasalTempInfo`` dict for ``as_of`` (or the final entry of ``trend_times``)
    - ``basalTemps``: list of ``BasalTempInfo`` dicts for each timestamp queried
    - ``currentDate``: native ``MenstrualCycleInfo.currentDate``
    - ``basaltempRc`` / ``cycleRc``: native return codes
    - ``callbackStates``: callback state bytes emitted via ``mi_algo_mscycle_report_reg``
    - ``nativeLogs``: captured ``__android_log_print`` lines when ``capture_logs=True``
    """
    return _run_native_replay(
        features=features,
        starts=starts,
        ends=ends,
        cycle_days=cycle_days,
        period_days=period_days,
        next_start=next_start,
        next_end=next_end,
        next_ovulation=next_ovulation,
        as_of=as_of,
        tz_seconds=tz_seconds,
        apk_path=apk_path,
        trend_times=trend_times,
        capture_logs=capture_logs,
    )


__all__ = [
    "APK_ENV_VAR",
    "CORE_SO_APK_MEMBER",
    "DEFAULT_TZ_SECONDS",
    "EXPECTED_CORE_SO_SHA256",
    "MAX_FEATURE_BYTES",
    "MAX_FEATURE_COUNT",
    "MAX_HISTORY_COUNT",
    "load_verified_core_so",
    "replay",
    "replay_debug",
    "resolve_apk_path",
]
