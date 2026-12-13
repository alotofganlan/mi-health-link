from __future__ import annotations

import math
import os
import struct
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from mi_health_link import menstrual_replay as mr

SHANGHAI_TZ = 28800


def _make_feature(
    day_midnight_ts: int,
    body_temp: float,
    *,
    hr: float = 60.0,
    skin_offset: float = -2.5,
    env_temp: float = 24.0,
    sleep_start_offset_sec: int = 0,
    sleep_duration_min: int = 420,
    n_samples: int = 16,
    tz_seconds: int = SHANGHAI_TZ,
) -> bytes:
    """Build a synthetic header-stripped feature blob matching basal_feature_load()."""
    tz = timezone(timedelta(seconds=tz_seconds))
    sleep_in = day_midnight_ts + sleep_start_offset_sec
    sleep_out = sleep_in + sleep_duration_min * 60
    dt_out = datetime.fromtimestamp(sleep_out, tz=tz)

    header = struct.pack(
        "<BQQHBBHHB",
        2,  # kFeatureVersion
        sleep_in,
        sleep_out,
        dt_out.year,
        dt_out.month,
        dt_out.day,
        sleep_duration_min,
        0,
        0,
    )
    assert len(header) == 26

    step = max(60, (sleep_out - sleep_in - 1800) // max(1, n_samples))
    ts_vals = [float(sleep_in + 900 + i * step) for i in range(n_samples)]
    tskin_vals = [body_temp + skin_offset for _ in range(n_samples)]
    tbody_vals = [body_temp for _ in range(n_samples)]
    tenv_vals = [env_temp for _ in range(n_samples)]
    thr_vals = [hr for _ in range(n_samples)]

    def pack_deque(vals: list[float]) -> bytes:
        return struct.pack(f"<i{len(vals)}f", len(vals), *vals)

    deques = (
        [pack_deque(ts_vals)]
        + [pack_deque(tskin_vals)] * 3
        + [pack_deque(tbody_vals)] * 3
        + [pack_deque(tenv_vals)] * 3
        + [pack_deque(thr_vals)] * 3
    )
    blob = header + b"".join(deques)
    assert len(blob) % 13 == 0
    assert len(blob) <= 5304
    return blob


def _make_biphasic_series(
    start_day_ts: int,
    n_days: int,
    *,
    cycle_len: int = 28,
    ovul_day: int = 14,
    tz_seconds: int = SHANGHAI_TZ,
    files_per_day: int = 1,
) -> list[bytes]:
    blobs: list[bytes] = []
    for d in range(n_days):
        phase = d % cycle_len
        temp = 36.20 if phase < ovul_day else 36.75
        hr = 58.0 if phase < ovul_day else 63.0
        for part in range(files_per_day):
            # When multiple files exist on one day, shift sleep slightly within morning
            blobs.append(
                _make_feature(
                    start_day_ts + d * 86400,
                    temp + part * 0.02,
                    hr=hr,
                    sleep_start_offset_sec=part * 300,
                    tz_seconds=tz_seconds,
                )
            )
    return blobs


def _apk_available() -> bool:
    path = mr.resolve_apk_path()
    return path is not None and path.is_file()


requires_apk = pytest.mark.skipif(
    not _apk_available(),
    reason=f"Local APK not configured (set {mr.APK_ENV_VAR} to your own Mi Fitness APK)",
)


@requires_apk
def test_replay_synthetic_biphasic_produces_three_algo_curse_rows() -> None:
    tz = timezone(timedelta(seconds=SHANGHAI_TZ))
    day0 = int(datetime(2026, 3, 1, 0, 0, 0, tzinfo=tz).timestamp())
    features = _make_biphasic_series(day0, 35)
    starts = [day0 - 56 * 86400, day0 - 28 * 86400, day0, day0 + 28 * 86400]
    ends = [s + 4 * 86400 for s in starts]
    as_of = day0 + 34 * 86400
    next_start = day0 + 56 * 86400
    next_end = next_start + 4 * 86400
    next_ovulation = next_start - 14 * 86400

    rows = mr.replay(
        features=features,
        starts=starts,
        ends=ends,
        cycle_days=28,
        period_days=5,
        next_start=next_start,
        next_end=next_end,
        next_ovulation=next_ovulation,
        as_of=as_of,
        tz_seconds=SHANGHAI_TZ,
    )

    assert len(rows) == 3
    expected_keys = {
        "id",
        "startTime",
        "endTime",
        "ovulationTime",
        "cursePeriod",
        "menstrualPeriod",
        "status",
    }
    for idx, row in enumerate(rows):
        assert set(row.keys()) == expected_keys
        assert row["id"] == idx
        assert row["status"] == 0
        assert row["cursePeriod"] == 5
        assert row["menstrualPeriod"] == 28
        assert row["startTime"] > 0
        assert row["endTime"] > row["startTime"]
        assert row["ovulationTime"] > row["endTime"]

    # Chronological across current, next, and second cycles
    assert rows[0]["startTime"] < rows[1]["startTime"] < rows[2]["startTime"]
    assert rows[0]["ovulationTime"] < rows[1]["startTime"]
    assert rows[1]["ovulationTime"] < rows[2]["startTime"]

    # Pure & deterministic: second invocation yields identical rows
    rows_again = mr.replay(
        features,
        starts,
        ends,
        28,
        5,
        next_start,
        next_end,
        next_ovulation,
        as_of,
        SHANGHAI_TZ,
    )
    assert rows_again == rows


@requires_apk
def test_replay_under_25_days_returns_status_1() -> None:
    tz = timezone(timedelta(seconds=SHANGHAI_TZ))
    day0 = int(datetime(2026, 1, 1, 0, 0, 0, tzinfo=tz).timestamp())
    features = _make_biphasic_series(day0, 10)
    starts = [day0]
    ends = [day0 + 4 * 86400]
    as_of = day0 + 9 * 86400
    next_start = day0 + 28 * 86400
    next_end = next_start + 4 * 86400
    next_ovulation = next_start - 14 * 86400

    rows = mr.replay(
        features,
        starts,
        ends,
        28,
        5,
        next_start,
        next_end,
        next_ovulation,
        as_of,
        SHANGHAI_TZ,
    )

    assert len(rows) == 3
    assert all(r["status"] == 1 for r in rows)
    assert rows[0]["startTime"] == day0
    assert rows[0]["endTime"] == day0 + 4 * 86400
    assert rows[1]["startTime"] == 0
    assert rows[2]["startTime"] == 0


@requires_apk
def test_replay_debug_exposes_basal_temp_without_printing(
    capsys: pytest.CaptureFixture[str],
) -> None:
    tz = timezone(timedelta(seconds=SHANGHAI_TZ))
    day0 = int(datetime(2026, 3, 1, 0, 0, 0, tzinfo=tz).timestamp())
    features = _make_biphasic_series(day0, 35)
    starts = [day0 - 28 * 86400, day0, day0 + 28 * 86400]
    ends = [s + 4 * 86400 for s in starts]
    as_of = day0 + 34 * 86400
    next_start = day0 + 56 * 86400
    next_end = next_start + 4 * 86400
    next_ovulation = next_start - 14 * 86400

    dbg = mr.replay_debug(
        features,
        starts,
        ends,
        28,
        5,
        next_start,
        next_end,
        next_ovulation,
        as_of,
        SHANGHAI_TZ,
    )

    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == ""

    assert dbg["basaltempRc"] == 0
    assert dbg["cycleRc"] in (0, 4)
    assert dbg["callbackStates"] == [0, 1]
    assert len(dbg["nativeLogs"]) > 0

    bt = dbg["basalTemp"]
    assert bt["currentDate"] == as_of
    assert bt["status"] == 0
    assert bt["baseTemp"] == pytest.approx(36.20, abs=0.05)
    assert bt["baseline"] > 36.0
    assert bt["diffTemp"] == pytest.approx(bt["baseTemp"] - bt["baseline"], abs=1e-4)

    # Also verify multi-day trend_times matches JNI trendTargetTimes loop
    trend_targets = [day0 + 32 * 86400, day0 + 33 * 86400, as_of]
    dbg_multi = mr.replay_debug(
        features,
        starts,
        ends,
        28,
        5,
        next_start,
        next_end,
        next_ovulation,
        as_of,
        SHANGHAI_TZ,
        trend_times=trend_targets,
        capture_logs=False,
    )
    assert len(dbg_multi["basalTemps"]) == 3
    assert [item["currentDate"] for item in dbg_multi["basalTemps"]] == trend_targets
    assert dbg_multi["nativeLogs"] == []
    assert dbg_multi["cycles"] == dbg["cycles"]


@requires_apk
def test_replay_handles_100_plus_feature_files() -> None:
    tz = timezone(timedelta(seconds=SHANGHAI_TZ))
    day0 = int(datetime(2026, 2, 1, 0, 0, 0, tzinfo=tz).timestamp())
    # 60 days * 2 files/day = 120 feature files (mirrors Android's 60-day query window)
    features = _make_biphasic_series(day0, 60, files_per_day=2)
    assert len(features) == 120

    as_of = day0 + 59 * 86400
    starts = [day0, day0 + 28 * 86400, day0 + 56 * 86400]
    ends = [s + 4 * 86400 for s in starts]
    next_start = day0 + 84 * 86400
    next_end = next_start + 4 * 86400
    next_ovulation = next_start - 14 * 86400

    dbg = mr.replay_debug(
        features,
        starts,
        ends,
        28,
        5,
        next_start,
        next_end,
        next_ovulation,
        as_of,
        SHANGHAI_TZ,
        capture_logs=False,
    )
    assert dbg["cycleRc"] in (0, 4)
    assert dbg["basalTemp"]["status"] == 0
    assert all(row["status"] == 0 for row in dbg["cycles"])


@requires_apk
def test_compare_dates_honors_shanghai_tz_independent_of_host_tz(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Force host process TZ to UTC to prove localtime/mktime uses tz_seconds, not OS TZ
    monkeypatch.setenv("TZ", "UTC")
    tz_sh = timezone(timedelta(seconds=SHANGHAI_TZ))

    # Build 10 days where sleep ends around 02:30+08:00 (which is 18:30 UTC of the PREVIOUS day!)
    day0_sh = int(datetime(2026, 3, 1, 0, 0, 0, tzinfo=tz_sh).timestamp())
    features = [
        _make_feature(
            day0_sh + d * 86400,
            36.45,
            sleep_start_offset_sec=-120 * 60,  # 22:00 prev day -> 02:30 (+270m) Shanghai
            sleep_duration_min=270,
            tz_seconds=SHANGHAI_TZ,
        )
        for d in range(10)
    ]
    # as_of = 2026-03-10 09:00:00+08:00 (2026-03-10 01:00:00 UTC)
    # Last feature's final timestamp is ~2026-03-10 02:15+08:00 (2026-03-09 18:15 UTC):
    # - In Shanghai (+08:00): both are 2026-03-10 and within 10h -> SAME DAY (status == 0)
    # - In UTC (+00:00): March 9 vs March 10 -> DIFFERENT DAY (status == 8)
    as_of = int(datetime(2026, 3, 10, 9, 0, 0, tzinfo=tz_sh).timestamp())
    starts = [day0_sh]
    ends = [day0_sh + 4 * 86400]
    next_start = day0_sh + 28 * 86400
    next_end = next_start + 4 * 86400
    next_ovulation = next_start - 14 * 86400

    dbg_shanghai = mr.replay_debug(
        features,
        starts,
        ends,
        28,
        5,
        next_start,
        next_end,
        next_ovulation,
        as_of,
        tz_seconds=SHANGHAI_TZ,
        capture_logs=False,
    )
    assert dbg_shanghai["basalTemp"]["status"] == 0
    assert dbg_shanghai["basalTemp"]["baseTemp"] == pytest.approx(36.45, abs=0.05)

    dbg_utc = mr.replay_debug(
        features,
        starts,
        ends,
        28,
        5,
        next_start,
        next_end,
        next_ovulation,
        as_of,
        tz_seconds=0,
        capture_logs=False,
    )
    assert dbg_utc["basalTemp"]["status"] == 8


@requires_apk
def test_sandbox_qsort_and_libm_stubs() -> None:
    so_bytes = mr.load_verified_core_so()
    sb = mr._MenstrualArm64Sandbox(so_bytes, tz_seconds=SHANGHAI_TZ)

    # Exercise qsort via native nth_element_double & nth_element_float
    doubles = [36.9, 36.1, 36.5, 36.3, 36.7]
    d_ptr = sb.malloc(len(doubles) * 8)
    sb.uc.mem_write(d_ptr, struct.pack(f"<{len(doubles)}d", *doubles))
    sb.call(sb.exports["nth_element_double"], d_ptr, len(doubles), 2)
    median_d = mr._u64_to_f64(sb.uc.reg_read(sb._c.UC_ARM64_REG_D0))
    assert median_d == pytest.approx(36.5, abs=1e-9)

    floats = [5.0, 1.0, 4.0, 2.0, 3.0]
    f_ptr = sb.malloc(len(floats) * 4)
    sb.uc.mem_write(f_ptr, struct.pack(f"<{len(floats)}f", *floats))
    sb.call(sb.exports["nth_element_float"], f_ptr, len(floats), 1)
    second_f = mr._u32_to_f32(sb.uc.reg_read(sb._c.UC_ARM64_REG_S0))
    assert second_f == pytest.approx(2.0, abs=1e-6)

    # Exercise libm wrappers (pow, log, exp, sinf, cosf, atanf)
    sb.uc.reg_write(sb._c.UC_ARM64_REG_D0, mr._f64_to_u64(2.0))
    sb.uc.reg_write(sb._c.UC_ARM64_REG_D1, mr._f64_to_u64(3.5))
    sb.call(sb.exports["generic_pow"])
    assert mr._u64_to_f64(sb.uc.reg_read(sb._c.UC_ARM64_REG_D0)) == pytest.approx(
        math.pow(2.0, 3.5), rel=1e-12
    )

    sb.uc.reg_write(sb._c.UC_ARM64_REG_D0, mr._f64_to_u64(2.5))
    sb.call(sb.exports["generic_log"])
    assert mr._u64_to_f64(sb.uc.reg_read(sb._c.UC_ARM64_REG_D0)) == pytest.approx(
        math.log(2.5), rel=1e-12
    )

    sb.uc.reg_write(sb._c.UC_ARM64_REG_S0, mr._f32_to_u32(0.7))
    sb.call(sb.exports["generic_sinf"])
    assert mr._u32_to_f32(sb.uc.reg_read(sb._c.UC_ARM64_REG_S0)) == pytest.approx(
        math.sin(0.7), rel=1e-6
    )

    sb.uc.reg_write(sb._c.UC_ARM64_REG_S0, mr._f32_to_u32(0.7))
    sb.call(sb.exports["generic_cosf"])
    assert mr._u32_to_f32(sb.uc.reg_read(sb._c.UC_ARM64_REG_S0)) == pytest.approx(
        math.cos(0.7), rel=1e-6
    )

    sb.uc.reg_write(sb._c.UC_ARM64_REG_S0, mr._f32_to_u32(0.7))
    sb.call(sb.exports["generic_atanf"])
    assert mr._u32_to_f32(sb.uc.reg_read(sb._c.UC_ARM64_REG_S0)) == pytest.approx(
        math.atan(0.7), rel=1e-6
    )


@requires_apk
def test_sandbox_blocks_guest_syscall() -> None:
    so_bytes = mr.load_verified_core_so()
    sb = mr._MenstrualArm64Sandbox(so_bytes, tz_seconds=SHANGHAI_TZ)
    # Write SVC #0 (0xd4000001) into unused stub page slot and ensure UC_HOOK_INTR blocks it
    svc_addr = mr._STUB_BASE + 0x1000
    sb.uc.mem_write(svc_addr, b"\x01\x00\x00\xd4")
    with pytest.raises(RuntimeError, match="Blocked guest interrupt/syscall"):
        sb.call(svc_addr)


def test_resolve_apk_path_returns_none_without_env_or_arg(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(mr.APK_ENV_VAR, raising=False)
    assert not hasattr(mr, "DEFAULT_APK_PATH")
    assert mr.resolve_apk_path() is None
    with pytest.raises(FileNotFoundError, match=mr.APK_ENV_VAR):
        mr.load_verified_core_so()


def test_apk_env_var_and_sha256_verification(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bad_apk = tmp_path / "tampered.apk"
    with zipfile.ZipFile(bad_apk, "w") as zf:
        zf.writestr(mr.CORE_SO_APK_MEMBER, b"not-a-valid-library")

    monkeypatch.setenv(mr.APK_ENV_VAR, str(bad_apk))
    assert mr.resolve_apk_path() == bad_apk

    with pytest.raises(ValueError, match="SHA-256 mismatch"):
        mr.load_verified_core_so()

    missing_apk = tmp_path / "missing.apk"
    with pytest.raises(FileNotFoundError, match=mr.APK_ENV_VAR):
        mr.load_verified_core_so(apk_path=missing_apk)

    # Explicit apk_path takes precedence over env var
    explicit = tmp_path / "explicit.apk"
    assert mr.resolve_apk_path(explicit) == explicit


def test_input_validation_rejects_out_of_range_params() -> None:
    with pytest.raises(ValueError, match="cycle_days"):
        mr.replay([], [], [], 0, 5, 1000, 2000, 1500, 900)
    with pytest.raises(ValueError, match="period_days"):
        mr.replay([], [], [], 28, 0, 1000, 2000, 1500, 900)
    with pytest.raises(ValueError, match="tz_seconds"):
        mr.replay([], [], [], 28, 5, 1000, 2000, 1500, 900, tz_seconds=90000)
    with pytest.raises(ValueError, match="feature_index"):
        mr.replay([b""] * 256, [], [], 28, 5, 1000, 2000, 1500, 900)
    with pytest.raises(ValueError, match="uint32"):
        mr.replay([], [], [], 28, 5, -1, 2000, 1500, 900)
