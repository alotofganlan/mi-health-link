"""Offline ARM64 Unicorn replay of Xiaomi Health's native sleep quality model.

Loads ``lib/arm64-v8a/libsleepquality.so`` read-only from a user-specified local
APK configured via ``MI_HEALTH_MENSTRUAL_APK`` (or explicit ``apk_path``),
verifies its fixed SHA-256 digest, and emulates ``get_daily_comment`` in an
isolated Unicorn ARM64 sandbox matching
``DaySleepReportUtils.computeDaySleepComment`` and
``SleepEvaluation.nGetSleepDailyComment``.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import hmac
import io
import math
import os
from pathlib import Path
import struct
import threading
import time
from typing import Any
import zipfile

APK_ENV_VAR = "MI_HEALTH_MENSTRUAL_APK"
SLEEP_QUALITY_SO_APK_MEMBER = "lib/arm64-v8a/libsleepquality.so"
EXPECTED_SLEEP_QUALITY_SO_SHA256 = (
    "de9aa5ec3d406d62ce8f9d1c911853485220d42dc1f7637909ad83e3ad868ff9"
)

SLEEP_SCORE_SOURCE = "native_libsleepquality"
UNAVAILABLE_SOURCE = "unavailable"

DEFAULT_TZ_IN_15MIN = 32  # Asia/Shanghai (UTC+8)
LONG_SLEEP_MIN_MINUTES = 180
MAX_SEGMENTS_PER_DAY = 30
DEFAULT_MAX_INSNS = 5_000_000
DEFAULT_TIMEOUT_SECONDS = 2.0

# Native C struct sizes verified against libjni_xiaomi_sleep_algorithm.so
# and libsleepquality.so:
# - SleepSummary: 48 bytes (0x30)
# - SqSleepSegS:  8-byte header (int16 count + 6B pad) + 30 * 48 = 1448 bytes (0x5a8)
# - SqAllDaySleep: 8-byte header (int16 day_count + 6B pad) + 30 * 1448 = 43448 bytes (0xa9b8)
# - Comment: 16 bytes (4 x int32: stage, longSleepCommentCode, dayCommentCode, score)
_SLEEP_SUMMARY_SIZE = 48
_DAY_STRIDE = 1448
_ALL_DAYS_BUF_SIZE = 43448
_COMMENT_BUF_SIZE = 16
_MAX_SO_BYTES = 1 * 1024 * 1024  # 1 MiB zip-bomb guard (actual .so is ~33 KiB)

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
_HALT_ADDR = _STUB_BASE + 0x1F00
_TLS_BASE = 0x0030_0000
_TLS_SIZE = 0x0000_1000
_TM_BUF_ADDR = _TLS_BASE + 0x100
_STACK_BASE = 0x0040_0000
_STACK_SIZE = 0x0010_0000
_HEAP_BASE = 0x0100_0000
_HEAP_SIZE = 0x0010_0000  # 1 MiB

_ARM64_RET = b"\xc0\x03\x5f\xd6"
_ARM64_NOP = b"\x1f\x20\x03\xd5"
_STACK_CANARY = 0x5A17_CAFE_BEEF_4201
_I32_MAX = 0x7FFF_FFFF

_STAGE_NAME_TO_CODE: dict[str, int] = {
    "deep": 2,
    "light": 3,
    "rem": 4,
    "awake": 5,
}

_SO_CACHE_LOCK = threading.Lock()
_SO_CACHE: dict[tuple[str, int, int], bytes] = {}


class _ApkVerificationError(ValueError):
    """Raised when the APK or libsleepquality.so fails integrity verification."""


class _EmulationLimitError(RuntimeError):
    """Raised when ARM64 emulation exceeds its time or instruction budget."""


@dataclass(frozen=True)
class _SleepSegment:
    source_record_id: str
    start_ts: int
    end_ts: int
    sleep_duration: int
    wake_duration: int
    light_duration: int
    deep_duration: int
    rem_duration: int
    wake_count: int
    tz_in_15min: int
    last_stage: int
    version: int | None
    source_priority: int
    is_incomplete: bool

    @property
    def has_stages(self) -> bool:
        return (
            self.deep_duration > 0
            or self.light_duration > 0
            or self.rem_duration > 0
        )

    @property
    def quality_key(self) -> tuple[int, int, int, int, int]:
        return (
            self.source_priority,
            1 if self.has_stages else 0,
            0 if self.is_incomplete else 1,
            self.sleep_duration,
            self.end_ts,
        )

    def pack_summary(self) -> bytes:
        # Mirror libjni_xiaomi_sleep_algorithm.so _Z16copySummaryValue:
        # if (uint32_t)lastStage < 6: store lastStage else store 1
        clamped_last_stage = self.last_stage if 0 <= self.last_stage < 6 else 1
        return struct.pack(
            "<iiiii4xqiii4x",
            _clamp_i32_nonneg(self.sleep_duration),
            _clamp_i32_nonneg(self.wake_duration),
            _clamp_i32_nonneg(self.light_duration),
            _clamp_i32_nonneg(self.deep_duration),
            _clamp_i32_nonneg(self.rem_duration),
            int(self.start_ts),
            _clamp_i32_nonneg(self.wake_count),
            int(self.tz_in_15min),
            int(clamped_last_stage),
        )


def _page_down(addr: int) -> int:
    return addr & ~0xFFF


def _page_up(addr: int) -> int:
    return (addr + 0xFFF) & ~0xFFF


def _u64_to_f64(bits: int) -> float:
    return struct.unpack("<d", struct.pack("<Q", bits & 0xFFFFFFFFFFFFFFFF))[0]


def _f64_to_u64(val: float) -> int:
    return struct.unpack("<Q", struct.pack("<d", float(val)))[0]


def _to_signed_i32(val: int) -> int:
    val &= 0xFFFFFFFF
    return val - 0x100000000 if val & 0x80000000 else val


def _clamp_i32_nonneg(val: int) -> int:
    if val < 0:
        return 0
    if val > _I32_MAX:
        return _I32_MAX
    return int(val)


def _as_number(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        if math.isfinite(value):
            return float(value)
        return None
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            num = float(text)
        except ValueError:
            return None
        return num if math.isfinite(num) else None
    return None


def _as_int(value: Any) -> int | None:
    num = _as_number(value)
    if num is None:
        return None
    return int(round(num))


def _pick(mapping: Mapping[str, Any], *keys: str) -> Any:
    for key in keys:
        if key in mapping and mapping[key] is not None:
            return mapping[key]
    return None


def _parse_iso_datetime(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed


def _parse_epoch_seconds(value: Any) -> int | None:
    num = _as_number(value)
    if num is None or num <= 0:
        return None
    if num >= 1e11:
        num /= 1000.0
    ts = int(round(num))
    return ts if ts > 0 else None


def _normalize_tz_in_15min(
    metrics: Mapping[str, Any],
    raw: Mapping[str, Any],
    start_dt: datetime | None,
) -> int:
    tz_raw = _as_int(_pick(metrics, "timezone", "tz_in_15min", "tzIn15Min"))
    if tz_raw is not None:
        if -96 <= tz_raw <= 96:
            return tz_raw % 96
        if -86400 < tz_raw < 86400:
            return int(round(tz_raw / 900.0)) % 96

    zone_offset = _as_int(raw.get("zone_offset"))
    if zone_offset is not None and -86400 < zone_offset < 86400:
        return int(round(zone_offset / 900.0)) % 96

    if start_dt is not None and start_dt.tzinfo is not None:
        offset = start_dt.utcoffset()
        if offset is not None:
            secs = int(round(offset.total_seconds()))
            if -86400 < secs < 86400:
                return int(round(secs / 900.0)) % 96

    return DEFAULT_TZ_IN_15MIN


def _extract_last_stage(metrics: Mapping[str, Any]) -> int:
    segments = _pick(metrics, "segments", "items", "segment_details")
    if not isinstance(segments, list) or not segments:
        return 0
    for item in reversed(segments):
        if not isinstance(item, Mapping):
            continue
        code = _as_int(_pick(item, "state_code", "sleepState"))
        if code is not None:
            return code
        state = item.get("state")
        if isinstance(state, int) and not isinstance(state, bool):
            return state
        if isinstance(state, str):
            mapped = _STAGE_NAME_TO_CODE.get(state.strip().lower())
            if mapped is not None:
                return mapped
        return 0
    return 0


def _resolve_source_priority(row: Mapping[str, Any], raw: Mapping[str, Any]) -> int:
    sleep_source = str(raw.get("sleep_source") or "").strip().lower()
    if sleep_source == "watch":
        return 2
    if sleep_source == "phone":
        return 0
    sid = str(raw.get("sid") or row.get("source_record_id") or "")
    if sid.startswith("hlth.gen_"):
        return 0
    return 1


def _detect_seconds_unit(
    raw_total: float | None,
    stage_sum: float,
    span_minutes: float | None,
) -> bool:
    """Detect whether *_seconds metrics are actually seconds instead of minutes.

    Xiaomi's normalized sleep batch maps minute-valued cloud fields under
    ``*_seconds`` names, while callers or synthetic fixtures may supply true
    seconds. Compare against both the 24-hour ceiling and the ISO wall-clock
    span to disambiguate cleanly.
    """
    probe = raw_total if (raw_total is not None and raw_total > 0) else stage_sum
    if probe <= 0:
        return False
    if probe > 24 * 60:
        return True
    if span_minutes is not None and span_minutes >= 5.0 and probe >= span_minutes * 10.0:
        return True
    return False


def _to_minutes(value: float | None, is_seconds: bool) -> int:
    if value is None or value <= 0:
        return 0
    return max(0, int(round(value / 60.0))) if is_seconds else max(0, int(round(value)))


def _parse_sleep_row(row: Any) -> _SleepSegment | None:
    if not isinstance(row, Mapping):
        return None
    raw_obj = row.get("raw")
    raw: Mapping[str, Any] = raw_obj if isinstance(raw_obj, Mapping) else {}
    metrics_obj = raw.get("metrics")
    metrics: Mapping[str, Any] = metrics_obj if isinstance(metrics_obj, Mapping) else {}

    start_dt = _parse_iso_datetime(row.get("start_at"))
    end_dt = _parse_iso_datetime(row.get("end_at"))

    start_ts = (
        int(round(start_dt.timestamp()))
        if start_dt is not None
        else _parse_epoch_seconds(_pick(metrics, "bedtime", "device_bedtime"))
    )
    end_ts = (
        int(round(end_dt.timestamp()))
        if end_dt is not None
        else _parse_epoch_seconds(
            _pick(metrics, "wake_time", "wake_up_time", "device_wake_time")
        )
    )
    if start_ts is None or start_ts <= 0:
        return None
    if end_ts is not None and end_ts < start_ts:
        return None

    span_minutes = (
        (end_ts - start_ts) / 60.0
        if (end_ts is not None and end_ts > start_ts)
        else None
    )

    raw_total = _as_number(
        _pick(metrics, "total_sleep_seconds", "duration", "sleep_duration", "total_duration")
    )
    raw_deep = _as_number(
        _pick(metrics, "deep_sleep_seconds", "deep_sleep_minutes", "sleep_deep_duration")
    )
    raw_light = _as_number(
        _pick(metrics, "light_sleep_seconds", "light_sleep_minutes", "sleep_light_duration")
    )
    raw_rem = _as_number(
        _pick(metrics, "rem_sleep_seconds", "rem_sleep_minutes", "sleep_rem_duration")
    )
    raw_awake = _as_number(
        _pick(metrics, "awake_seconds", "awake_minutes", "sleep_awake_duration")
    )

    stage_sum = sum(v for v in (raw_deep, raw_light, raw_rem) if v is not None and v > 0)
    is_seconds = _detect_seconds_unit(raw_total, stage_sum, span_minutes)

    deep_min = _to_minutes(raw_deep, is_seconds)
    light_min = _to_minutes(raw_light, is_seconds)
    rem_min = _to_minutes(raw_rem, is_seconds)
    awake_min = _to_minutes(raw_awake, is_seconds)
    sleep_min = _to_minutes(raw_total, is_seconds)

    if sleep_min <= 0:
        if deep_min + light_min + rem_min > 0:
            sleep_min = deep_min + light_min + rem_min
        elif span_minutes is not None and span_minutes > 0:
            sleep_min = max(0, int(round(span_minutes)) - awake_min)
    if sleep_min <= 0:
        return None

    if end_ts is None or end_ts == start_ts:
        end_ts = start_ts + (sleep_min + awake_min) * 60

    wake_count = _as_int(_pick(metrics, "awake_count", "wake_count")) or 0
    if wake_count < 0:
        wake_count = 0

    tz_in_15min = _normalize_tz_in_15min(metrics, raw, start_dt)
    last_stage = _extract_last_stage(metrics)
    version = _as_int(
        _pick(metrics, "sleep_algorithm_version", "sleep_score_version", "sleepScoreVersion")
    )
    is_incomplete = bool(_pick(metrics, "is_incomplete", "is_uncomplete") is True)
    source_record_id = str(row.get("source_record_id") or "")

    return _SleepSegment(
        source_record_id=source_record_id,
        start_ts=start_ts,
        end_ts=end_ts,
        sleep_duration=sleep_min,
        wake_duration=awake_min,
        light_duration=light_min,
        deep_duration=deep_min,
        rem_duration=rem_min,
        wake_count=wake_count,
        tz_in_15min=tz_in_15min,
        last_stage=last_stage,
        version=version,
        source_priority=_resolve_source_priority(row, raw),
        is_incomplete=is_incomplete,
    )


def _overlaps(a: _SleepSegment, b: _SleepSegment) -> bool:
    return a.start_ts < b.end_ts and b.start_ts < a.end_ts


def _aggregate_day_sleep(rows: Sequence[Any] | None) -> list[_SleepSegment]:
    """Normalize and deduplicate overlapping sleep segments like SleepAggregateUtils.

    Returns segments ordered by ``end_ts`` descending (matching Xiaomi's
    ``SleepAggregateUtils.aggregateDaySleep`` so the primary overnight sleep
    sits at the end of the list for JNI version lookup).
    """
    if rows is None or isinstance(rows, (str, bytes, bytearray)):
        return []

    parsed: list[_SleepSegment] = []
    for row in rows:
        seg = _parse_sleep_row(row)
        if seg is not None:
            parsed.append(seg)
    if not parsed:
        return []

    # Sort descending by wake time (end_ts), then quality descending
    parsed.sort(key=lambda s: (s.end_ts, s.start_ts, s.quality_key), reverse=True)

    deduped: list[_SleepSegment] = []
    current = parsed[0]
    for nxt in parsed[1:]:
        if _overlaps(current, nxt):
            if nxt.quality_key > current.quality_key:
                current = nxt
        else:
            deduped.append(current)
            current = nxt
    deduped.append(current)

    # Second pass in case a winner expanded its interval across an already-emitted neighbor
    cleaned: list[_SleepSegment] = []
    for seg in deduped:
        if cleaned and _overlaps(cleaned[-1], seg):
            if seg.quality_key > cleaned[-1].quality_key:
                cleaned[-1] = seg
        else:
            cleaned.append(seg)

    if len(cleaned) > MAX_SEGMENTS_PER_DAY:
        long_segs = [s for s in cleaned if s.sleep_duration >= LONG_SLEEP_MIN_MINUTES]
        short_segs = [s for s in cleaned if s.sleep_duration < LONG_SLEEP_MIN_MINUTES]
        kept = (long_segs + short_segs)[:MAX_SEGMENTS_PER_DAY]
        kept.sort(key=lambda s: (s.end_ts, s.start_ts), reverse=True)
        return kept
    return cleaned


def _filter_yesterday_segments(
    yesterday_segs: list[_SleepSegment],
    today_segs: list[_SleepSegment],
) -> list[_SleepSegment]:
    """Drop yesterday segments that duplicate or overlap today's sleep (cross-day safety)."""
    if not yesterday_segs:
        return []
    today_ids = {s.source_record_id for s in today_segs if s.source_record_id}
    filtered: list[_SleepSegment] = []
    for seg in yesterday_segs:
        if seg.source_record_id and seg.source_record_id in today_ids:
            continue
        if any(_overlaps(seg, t) for t in today_segs):
            continue
        filtered.append(seg)
    return filtered[:MAX_SEGMENTS_PER_DAY]


def _resolve_sleep_score_version(today_segs: Sequence[_SleepSegment]) -> int:
    # JNI nGetSleepDailyComment reads version from today[today.size() - 1].
    # Because _aggregate_day_sleep sorts end_ts descending, today[-1] is the
    # earliest-waking (main overnight) segment. Fall back to the earliest long
    # sleep's explicit version if today[-1] had version=None (e.g., an early nap).
    if not today_segs:
        return 0
    last_ver = today_segs[-1].version
    if last_ver is not None:
        return last_ver
    for seg in reversed(today_segs):
        if seg.sleep_duration >= LONG_SLEEP_MIN_MINUTES and seg.version is not None:
            return seg.version
    return 0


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


def load_verified_sleep_quality_so(
    apk_path: str | os.PathLike[str] | None = None,
) -> bytes:
    """Read ``libsleepquality.so`` read-only from the user-supplied APK and verify SHA-256."""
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

    if not resolved.is_file():
        raise _ApkVerificationError(f"APK path is not a regular file: {resolved!s}")

    cache_key = (str(resolved), stat.st_mtime_ns, stat.st_size)
    with _SO_CACHE_LOCK:
        cached = _SO_CACHE.get(cache_key)
    if cached is not None:
        return cached

    try:
        with zipfile.ZipFile(resolved, "r") as zf:
            try:
                info = zf.getinfo(SLEEP_QUALITY_SO_APK_MEMBER)
            except KeyError as exc:
                raise _ApkVerificationError(
                    f"APK {resolved!s} does not contain {SLEEP_QUALITY_SO_APK_MEMBER}"
                ) from exc
            if info.file_size > _MAX_SO_BYTES:
                raise _ApkVerificationError(
                    f"{SLEEP_QUALITY_SO_APK_MEMBER} size {info.file_size} exceeds limit {_MAX_SO_BYTES}"
                )
            so_bytes = zf.read(info)
    except zipfile.BadZipFile as exc:
        raise _ApkVerificationError(f"Invalid APK zip archive: {resolved!s}") from exc

    actual_sha256 = hashlib.sha256(so_bytes).hexdigest()
    if not hmac.compare_digest(actual_sha256, EXPECTED_SLEEP_QUALITY_SO_SHA256):
        raise _ApkVerificationError(
            f"SHA-256 mismatch for {SLEEP_QUALITY_SO_APK_MEMBER} in {resolved!s}: "
            f"expected {EXPECTED_SLEEP_QUALITY_SO_SHA256}, got {actual_sha256}"
        )

    with _SO_CACHE_LOCK:
        _SO_CACHE[cache_key] = so_bytes
    return so_bytes


class _SleepQualityArm64Sandbox:
    """Isolated ARM64 Unicorn emulator for libsleepquality.so (no external I/O)."""

    def __init__(self, so_bytes: bytes) -> None:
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
                "sleep_replay requires optional dependencies 'unicorn' and 'pyelftools' "
                "(install with `pip install -e '.[menstrual-replay]'`) to emulate "
                "libsleepquality.so offline"
            ) from exc

        actual_sha256 = hashlib.sha256(so_bytes).hexdigest()
        if not hmac.compare_digest(actual_sha256, EXPECTED_SLEEP_QUALITY_SO_SHA256):
            raise _ApkVerificationError(
                f"SHA-256 mismatch for libsleepquality.so bytes: "
                f"expected {EXPECTED_SLEEP_QUALITY_SO_SHA256}, got {actual_sha256}"
            )

        self._c = c
        self._ELFFile = ELFFile
        self._UC_PROT_READ = UC_PROT_READ
        self._UC_PROT_WRITE = UC_PROT_WRITE
        self._UC_PROT_EXEC = UC_PROT_EXEC

        self.uc = Uc(UC_ARCH_ARM64, UC_MODE_ARM)

        # Enable ARM64 floating-point / ASIMD instructions (FPEN = 0b11)
        cpacr = self.uc.reg_read(c.UC_ARM64_REG_CPACR_EL1)
        self.uc.reg_write(c.UC_ARM64_REG_CPACR_EL1, cpacr | (0x3 << 20))

        # Stub & halt page (RX only)
        self.uc.mem_map(_STUB_BASE, _STUB_SIZE, UC_PROT_READ | UC_PROT_EXEC)
        self.uc.mem_write(_HALT_ADDR, _ARM64_NOP)

        # TLS page (RW only) with stack canary at +40 and static struct tm buffer
        self.uc.mem_map(_TLS_BASE, _TLS_SIZE, UC_PROT_READ | UC_PROT_WRITE)
        self.uc.mem_write(_TLS_BASE + 40, struct.pack("<Q", _STACK_CANARY))
        self.uc.reg_write(c.UC_ARM64_REG_TPIDR_EL0, _TLS_BASE)

        # Stack (RW only)
        self.uc.mem_map(_STACK_BASE, _STACK_SIZE, UC_PROT_READ | UC_PROT_WRITE)
        self.uc.reg_write(c.UC_ARM64_REG_SP, _STACK_BASE + _STACK_SIZE - 0x100)

        # Heap (RW only)
        self.uc.mem_map(_HEAP_BASE, _HEAP_SIZE, UC_PROT_READ | UC_PROT_WRITE)
        self._heap_cursor = _HEAP_BASE

        self.exports: dict[str, int] = {}
        self._stub_to_name: dict[int, str] = {}
        self._name_to_stub: dict[str, int] = {}
        self._next_stub = _STUB_BASE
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
        if addr + 4 >= _HALT_ADDR:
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
            raise _ApkVerificationError(
                f"Expected EM_AARCH64 ELF, got {elf.header['e_machine']}"
            )

        load_segs = [s for s in elf.iter_segments() if s["p_type"] == "PT_LOAD"]
        if not load_segs:
            raise _ApkVerificationError("ELF contains no PT_LOAD segments")

        # Exact per-page permissions across PT_LOAD segments (W^X preserved)
        page_prots: dict[int, int] = {}
        for seg in load_segs:
            start = _page_down(seg["p_vaddr"])
            end = _page_up(seg["p_vaddr"] + seg["p_memsz"])
            prot = self._elf_flags_to_uc_prot(seg["p_flags"])
            for page in range(start, end, 0x1000):
                page_prots[page] = page_prots.get(page, 0) | prot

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
            raise _ApkVerificationError("ELF missing .dynsym section")

        for sym in dynsym.iter_symbols():
            if sym.name and sym["st_shndx"] != "SHN_UNDEF" and sym["st_value"] != 0:
                self.exports[sym.name] = _LIB_BASE + sym["st_value"]

        if "get_daily_comment" not in self.exports:
            raise _ApkVerificationError("ELF missing required symbol get_daily_comment")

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

    def alloc(self, size: int) -> int:
        if size <= 0 or size > _HEAP_SIZE:
            raise RuntimeError(f"Invalid guest allocation size: {size}")
        aligned = (size + 15) & ~15
        if self._heap_cursor + aligned > _HEAP_BASE + _HEAP_SIZE:
            raise RuntimeError("Emulated heap exhausted")
        ptr = self._heap_cursor
        self._heap_cursor += aligned
        return ptr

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

        name = self._stub_to_name.get(address)
        if name is None:
            return

        if name == "gmtime":
            timep = uc.reg_read(c.UC_ARM64_REG_X0)
            ts = struct.unpack("<q", bytes(uc.mem_read(timep, 8)))[0]
            try:
                dt = datetime.fromtimestamp(ts, tz=timezone.utc)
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
                0,
                0,
            )
            uc.mem_write(_TM_BUF_ADDR, packed)
            uc.reg_write(c.UC_ARM64_REG_X0, _TM_BUF_ADDR)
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
        elif name == "rand":
            # Deterministic stub for pure/reproducible replay; mi_sleep_quality_get_scores
            # does not call rand(), only legacy comment tie-breakers do.
            uc.reg_write(c.UC_ARM64_REG_X0, 0)
        elif name in (
            "printf",
            "__cxa_atexit",
            "__cxa_finalize",
            "__register_atfork",
        ):
            uc.reg_write(c.UC_ARM64_REG_X0, 0)
        elif name in ("exit", "abort", "__stack_chk_fail"):
            self._fatal_error = f"Native library aborted via {name}"
            uc.emu_stop()
        else:
            self._fatal_error = f"Unhandled external symbol: {name}"
            uc.emu_stop()

    def call(
        self,
        addr: int,
        *args: int,
        max_insns: int = DEFAULT_MAX_INSNS,
        timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
    ) -> int:
        c = self._c
        if len(args) > 8:
            raise ValueError("ARM64 register call supports at most 8 arguments")
        if max_insns <= 0:
            raise ValueError("max_insns must be positive")
        if not math.isfinite(timeout_seconds) or timeout_seconds <= 0:
            raise ValueError("timeout_seconds must be positive and finite")

        for idx, val in enumerate(args):
            self.uc.reg_write(
                getattr(c, f"UC_ARM64_REG_X{idx}"), val & 0xFFFFFFFFFFFFFFFF
            )
        self.uc.reg_write(c.UC_ARM64_REG_SP, _STACK_BASE + _STACK_SIZE - 0x100)
        self.uc.reg_write(c.UC_ARM64_REG_LR, _HALT_ADDR)

        self._fatal_error = None
        timeout_us = max(1, int(timeout_seconds * 1_000_000))
        started = time.monotonic()
        self.uc.emu_start(addr, _HALT_ADDR, timeout=timeout_us, count=max_insns)
        elapsed = time.monotonic() - started

        if self._fatal_error is not None:
            raise RuntimeError(self._fatal_error)
        cur_pc = self.uc.reg_read(c.UC_ARM64_REG_PC)
        if cur_pc != _HALT_ADDR:
            raise _EmulationLimitError(
                f"Emulation halted before return at 0x{cur_pc:x} "
                f"(elapsed={elapsed:.3f}s, timeout={timeout_seconds}s, max_insns={max_insns})"
            )
        return self.uc.reg_read(c.UC_ARM64_REG_X0)


def _pack_all_day_sleep(
    today_segs: Sequence[_SleepSegment],
    yesterday_segs: Sequence[_SleepSegment],
) -> bytes:
    buf = bytearray(_ALL_DAYS_BUF_SIZE)
    day_count = 2 if yesterday_segs else 1
    struct.pack_into("<h", buf, 0, day_count)

    # day[0] = today at offset +8 (count at +8, summaries[0..] at +16)
    struct.pack_into("<h", buf, 8, len(today_segs))
    for idx, seg in enumerate(today_segs):
        off = 16 + idx * _SLEEP_SUMMARY_SIZE
        buf[off : off + _SLEEP_SUMMARY_SIZE] = seg.pack_summary()

    # day[1] = yesterday at offset +8 + 1448 = +1456 (count at +1456, summaries at +1464)
    if yesterday_segs:
        yest_base = 8 + _DAY_STRIDE
        struct.pack_into("<h", buf, yest_base, len(yesterday_segs))
        for idx, seg in enumerate(yesterday_segs):
            off = yest_base + 8 + idx * _SLEEP_SUMMARY_SIZE
            buf[off : off + _SLEEP_SUMMARY_SIZE] = seg.pack_summary()

    return bytes(buf)


def _degraded(
    reason: str,
    *,
    has_long_sleep: bool = False,
    today_segment_count: int = 0,
    yesterday_segment_count: int = 0,
) -> dict[str, Any]:
    return {
        "score": None,
        "source": UNAVAILABLE_SOURCE,
        "reason": reason,
        "stage": None,
        "long_sleep_comment_code": None,
        "day_comment_code": None,
        "sleep_score_version": None,
        "has_long_sleep": has_long_sleep,
        "today_segment_count": today_segment_count,
        "yesterday_segment_count": yesterday_segment_count,
    }


def replay_sleep_score(
    today: Sequence[Mapping[str, Any]] | None,
    yesterday: Sequence[Mapping[str, Any]] | None = None,
    *,
    apk_path: str | os.PathLike[str] | None = None,
    max_insns: int = DEFAULT_MAX_INSNS,
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
) -> dict[str, Any]:
    """Compute Xiaomi's native daily sleep score & comment via ARM64 Unicorn.

    Parameters
    ----------
    today:
        List of ``reader.query('sleep')`` row dicts for the target sleep day.
    yesterday:
        Optional list of ``reader.query('sleep')`` row dicts for the previous
        sleep day (used by ``libsleepquality.so`` for bedtime regularity).
    apk_path:
        Optional explicit APK path; falls back to ``MI_HEALTH_MENSTRUAL_APK``
        when unset. Degrades safely with ``score=None`` if neither is provided.
    max_insns:
        Upper bound on emulated ARM64 instructions.
    timeout_seconds:
        Upper bound on Unicorn wall-clock emulation time in seconds.

    Returns a dictionary containing at minimum ``score``, ``source``, and
    ``reason``, plus native comment codes (``stage``,
    ``long_sleep_comment_code``, ``day_comment_code``) when available. Never
    raises on missing APK, invalid input, or emulation failure; degrades safely
    with ``score=None``.
    """
    if today is None or isinstance(today, (str, bytes, bytearray)) or len(today) == 0:
        return _degraded("empty_today_records")

    today_segs = _aggregate_day_sleep(today)
    if not today_segs:
        return _degraded("no_usable_sleep_records")

    yest_segs = _filter_yesterday_segments(_aggregate_day_sleep(yesterday), today_segs)
    has_long_sleep = any(
        seg.sleep_duration >= LONG_SLEEP_MIN_MINUTES for seg in today_segs
    )
    version = _resolve_sleep_score_version(today_segs)

    try:
        so_bytes = load_verified_sleep_quality_so(apk_path)
    except FileNotFoundError:
        return _degraded(
            "apk_not_found",
            has_long_sleep=has_long_sleep,
            today_segment_count=len(today_segs),
            yesterday_segment_count=len(yest_segs),
        )
    except (_ApkVerificationError, ValueError, OSError):
        return _degraded(
            "apk_verification_failed",
            has_long_sleep=has_long_sleep,
            today_segment_count=len(today_segs),
            yesterday_segment_count=len(yest_segs),
        )

    try:
        sandbox = _SleepQualityArm64Sandbox(so_bytes)
        in_ptr = sandbox.alloc(_ALL_DAYS_BUF_SIZE)
        out_ptr = sandbox.alloc(_COMMENT_BUF_SIZE)
        sandbox.uc.mem_write(in_ptr, _pack_all_day_sleep(today_segs, yest_segs))
        sandbox.uc.mem_write(out_ptr, b"\x00" * _COMMENT_BUF_SIZE)

        rc = _to_signed_i32(
            sandbox.call(
                sandbox.exports["get_daily_comment"],
                in_ptr,
                out_ptr,
                version,
                max_insns=max_insns,
                timeout_seconds=timeout_seconds,
            )
        )
        if rc != 0:
            return _degraded(
                f"native_rc_{rc}",
                has_long_sleep=has_long_sleep,
                today_segment_count=len(today_segs),
                yesterday_segment_count=len(yest_segs),
            )

        stage, long_code, day_code, score = struct.unpack(
            "<iiii", bytes(sandbox.uc.mem_read(out_ptr, _COMMENT_BUF_SIZE))
        )
    except ImportError:
        return _degraded(
            "missing_emulator_dependency",
            has_long_sleep=has_long_sleep,
            today_segment_count=len(today_segs),
            yesterday_segment_count=len(yest_segs),
        )
    except _ApkVerificationError:
        return _degraded(
            "apk_verification_failed",
            has_long_sleep=has_long_sleep,
            today_segment_count=len(today_segs),
            yesterday_segment_count=len(yest_segs),
        )
    except _EmulationLimitError:
        return _degraded(
            "emulation_timeout",
            has_long_sleep=has_long_sleep,
            today_segment_count=len(today_segs),
            yesterday_segment_count=len(yest_segs),
        )
    except Exception:
        return _degraded(
            "emulation_error",
            has_long_sleep=has_long_sleep,
            today_segment_count=len(today_segs),
            yesterday_segment_count=len(yest_segs),
        )

    return {
        "score": int(score),
        "source": SLEEP_SCORE_SOURCE,
        "reason": None,
        "stage": int(stage),
        "long_sleep_comment_code": int(long_code),
        "day_comment_code": int(day_code),
        "sleep_score_version": int(version),
        "has_long_sleep": has_long_sleep,
        "today_segment_count": len(today_segs),
        "yesterday_segment_count": len(yest_segs),
    }


__all__ = [
    "APK_ENV_VAR",
    "DEFAULT_MAX_INSNS",
    "DEFAULT_TIMEOUT_SECONDS",
    "DEFAULT_TZ_IN_15MIN",
    "EXPECTED_SLEEP_QUALITY_SO_SHA256",
    "LONG_SLEEP_MIN_MINUTES",
    "MAX_SEGMENTS_PER_DAY",
    "SLEEP_QUALITY_SO_APK_MEMBER",
    "SLEEP_SCORE_SOURCE",
    "UNAVAILABLE_SOURCE",
    "load_verified_sleep_quality_so",
    "replay_sleep_score",
    "resolve_apk_path",
]
