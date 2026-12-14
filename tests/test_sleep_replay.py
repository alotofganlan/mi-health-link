from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
import struct
import time
import zipfile

import pytest

from mi_health_link import sleep_replay as sr

SHANGHAI_TZ = timezone(timedelta(hours=8))
NEW_YORK_TZ = timezone(timedelta(hours=-5))


def _make_sleep_row(
    start_dt: datetime,
    end_dt: datetime,
    *,
    total: int | None,
    deep: int | None = 0,
    light: int | None = 0,
    rem: int | None = 0,
    awake: int | None = 0,
    awake_count: int | None = 0,
    last_stage_code: int | None = 3,
    tz_15min: int | None = 32,
    zone_offset: int | None = 28800,
    sleep_source: str = "watch",
    is_incomplete: bool | None = False,
    algo_version: int | None = 0,
    source_record_id: str | None = None,
    sleep_day: str | None = None,
    include_bedtime_epoch: bool = True,
    use_utc_z: bool = False,
) -> dict:
    start_ts = int(start_dt.timestamp())
    end_ts = int(end_dt.timestamp())
    if use_utc_z:
        start_iso = start_dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
        end_iso = end_dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
    else:
        start_iso = start_dt.isoformat()
        end_iso = end_dt.isoformat()

    segments = []
    if last_stage_code is not None:
        segments.append(
            {
                "start_time": max(start_ts, end_ts - 600),
                "end_time": end_ts,
                "state_code": last_stage_code,
                "state": {2: "deep", 3: "light", 4: "rem", 5: "awake"}.get(
                    last_stage_code
                ),
            }
        )

    metrics = {
        "total_sleep_seconds": total,
        "deep_sleep_seconds": deep,
        "light_sleep_seconds": light,
        "rem_sleep_seconds": rem,
        "awake_seconds": awake,
        "awake_count": awake_count,
        "timezone": tz_15min,
        "is_incomplete": is_incomplete,
        "sleep_algorithm_version": algo_version,
        "record_version": 4,
        "segments": segments,
    }
    if include_bedtime_epoch:
        metrics["bedtime"] = start_ts
        metrics["wake_time"] = end_ts

    return {
        "source": "xiaomi",
        "source_record_id": source_record_id or f"syn:{start_ts}:{end_ts}",
        "start_at": start_iso,
        "end_at": end_iso,
        "score": None,
        "raw": {
            "key": "sleep",
            "sleep_source": sleep_source,
            "sleep_day": sleep_day or end_dt.date().isoformat(),
            "zone_offset": zone_offset,
            "metrics": metrics,
        },
    }


def _apk_available() -> bool:
    path = sr.resolve_apk_path()
    return path is not None and path.is_file()


requires_apk = pytest.mark.skipif(
    not _apk_available(),
    reason=f"Local APK not configured (set {sr.APK_ENV_VAR} to your own Mi Fitness APK)",
)


def test_no_default_apk_path_and_clean_degradation_when_unconfigured(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(sr.APK_ENV_VAR, raising=False)
    assert not hasattr(sr, "DEFAULT_APK_PATH")
    assert sr.resolve_apk_path() is None

    with pytest.raises(FileNotFoundError, match=sr.APK_ENV_VAR):
        sr.load_verified_sleep_quality_so()

    sample_row = _make_sleep_row(
        datetime(2025, 4, 15, 0, 10, tzinfo=SHANGHAI_TZ),
        datetime(2025, 4, 15, 7, 30, tzinfo=SHANGHAI_TZ),
        total=430,
        deep=105,
        light=225,
        rem=100,
        awake=10,
        awake_count=1,
    )
    res = sr.replay_sleep_score([sample_row], [])
    assert res["score"] is None
    assert res["source"] == sr.UNAVAILABLE_SOURCE
    assert res["reason"] == "apk_not_found"
    assert res["has_long_sleep"] is True
    assert res["today_segment_count"] == 1
    assert res["yesterday_segment_count"] == 0


def test_pure_python_aggregation_dedup_unit_detection_and_packing() -> None:
    # 1. Watch with stages beats overlapping longer phone record and stage-less partial record
    watch_full = _make_sleep_row(
        datetime(2025, 4, 15, 1, 10, tzinfo=SHANGHAI_TZ),
        datetime(2025, 4, 15, 7, 20, tzinfo=SHANGHAI_TZ),
        total=360,
        deep=90,
        light=180,
        rem=90,
        awake=10,
        awake_count=2,
        is_incomplete=True,
        algo_version=1,
        source_record_id="syn:watch-full",
    )
    watch_partial = _make_sleep_row(
        datetime(2025, 4, 15, 1, 10, tzinfo=SHANGHAI_TZ),
        datetime(2025, 4, 15, 3, 20, tzinfo=SHANGHAI_TZ),
        total=130,
        deep=0,
        light=0,
        rem=None,
        last_stage_code=None,
        is_incomplete=True,
        algo_version=None,
        source_record_id="syn:watch-partial",
    )
    phone_overlap = _make_sleep_row(
        datetime(2025, 4, 15, 1, 0, tzinfo=SHANGHAI_TZ),
        datetime(2025, 4, 15, 7, 30, tzinfo=SHANGHAI_TZ),
        total=390,
        deep=0,
        light=0,
        rem=0,
        last_stage_code=6,
        sleep_source="phone",
        is_incomplete=False,
        source_record_id="syn:phone",
    )
    nap = _make_sleep_row(
        datetime(2025, 4, 15, 13, 20, tzinfo=SHANGHAI_TZ),
        datetime(2025, 4, 15, 13, 50, tzinfo=SHANGHAI_TZ),
        total=30 * 60,  # true seconds (1800s)
        deep=0,
        light=0,
        rem=0,
        last_stage_code=None,
        algo_version=None,
        source_record_id="syn:nap",
    )

    today_segs = sr._aggregate_day_sleep([watch_partial, phone_overlap, watch_full, nap])
    assert len(today_segs) == 2
    # Sorted descending by end_ts: nap first, main overnight sleep at tail for version lookup
    assert today_segs[0].source_record_id == "syn:nap"
    assert today_segs[0].sleep_duration == 30
    assert today_segs[1].source_record_id == "syn:watch-full"
    assert today_segs[1].sleep_duration == 360
    assert sr._resolve_sleep_score_version(today_segs) == 1

    # 2. Yesterday filter strips cross-day duplicate/overlapping records
    yest_clean = _make_sleep_row(
        datetime(2025, 4, 13, 23, 30, tzinfo=SHANGHAI_TZ),
        datetime(2025, 4, 14, 7, 0, tzinfo=SHANGHAI_TZ),
        total=440,
        deep=110,
        light=230,
        rem=100,
        awake=10,
        awake_count=1,
        source_record_id="syn:yest-clean",
    )
    yest_segs = sr._filter_yesterday_segments(
        sr._aggregate_day_sleep([yest_clean, watch_full]),
        today_segs,
    )
    assert len(yest_segs) == 1
    assert yest_segs[0].source_record_id == "syn:yest-clean"

    # 3. True seconds vs minutes parse identically
    sec_copy = _make_sleep_row(
        datetime(2025, 4, 13, 23, 30, tzinfo=SHANGHAI_TZ),
        datetime(2025, 4, 14, 7, 0, tzinfo=SHANGHAI_TZ),
        total=440 * 60,
        deep=110 * 60,
        light=230 * 60,
        rem=100 * 60,
        awake=10 * 60,
        awake_count=1,
        source_record_id="syn:yest-clean",
    )
    assert sr._parse_sleep_row(yest_clean) == sr._parse_sleep_row(sec_copy)

    # 4. Binary SqAllDaySleep struct layout matches native header & stride
    packed = sr._pack_all_day_sleep(today_segs, yest_segs)
    assert len(packed) == sr._ALL_DAYS_BUF_SIZE
    assert struct.unpack_from("<h", packed, 0)[0] == 2  # day_count
    assert struct.unpack_from("<h", packed, 8)[0] == 2  # today segment count
    assert struct.unpack_from("<h", packed, 8 + sr._DAY_STRIDE)[0] == 1  # yesterday count


def test_safe_degradation_on_missing_or_tampered_apk_and_bad_inputs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sample_row = _make_sleep_row(
        datetime(2025, 4, 15, 0, 0, tzinfo=SHANGHAI_TZ),
        datetime(2025, 4, 15, 7, 30, tzinfo=SHANGHAI_TZ),
        total=440,
        deep=110,
        light=230,
        rem=100,
    )

    # Empty / malformed inputs degrade safely before touching APK
    missing_apk = tmp_path / "missing.apk"
    assert sr.replay_sleep_score([], [], apk_path=missing_apk)["reason"] == "empty_today_records"
    assert sr.replay_sleep_score(None, None, apk_path=missing_apk)["reason"] == "empty_today_records"
    assert (
        sr.replay_sleep_score([{"start_at": "bad"}], [], apk_path=missing_apk)["reason"]
        == "no_usable_sleep_records"
    )

    # Missing APK via env var
    monkeypatch.setenv(sr.APK_ENV_VAR, str(missing_apk))
    assert sr.resolve_apk_path() == missing_apk
    res_missing = sr.replay_sleep_score([sample_row], [])
    assert res_missing["score"] is None
    assert res_missing["source"] == sr.UNAVAILABLE_SOURCE
    assert res_missing["reason"] == "apk_not_found"

    # Explicit apk_path takes precedence over env var
    explicit = tmp_path / "explicit.apk"
    assert sr.resolve_apk_path(explicit) == explicit

    # Tampered libsleepquality.so fails SHA-256 verification
    tampered_apk = tmp_path / "tampered.apk"
    with zipfile.ZipFile(tampered_apk, "w") as zf:
        zf.writestr(sr.SLEEP_QUALITY_SO_APK_MEMBER, b"tampered-binary")
    res_tampered = sr.replay_sleep_score([sample_row], [], apk_path=tampered_apk)
    assert res_tampered["score"] is None
    assert res_tampered["source"] == sr.UNAVAILABLE_SOURCE
    assert res_tampered["reason"] == "apk_verification_failed"

    # APK missing libsleepquality.so
    empty_apk = tmp_path / "empty.apk"
    with zipfile.ZipFile(empty_apk, "w") as zf:
        zf.writestr("AndroidManifest.xml", b"placeholder")
    res_no_so = sr.replay_sleep_score([sample_row], [], apk_path=empty_apk)
    assert res_no_so["score"] is None
    assert res_no_so["reason"] == "apk_verification_failed"

    # Corrupt non-ZIP APK
    corrupt_apk = tmp_path / "corrupt.apk"
    corrupt_apk.write_bytes(b"not a zip file")
    res_corrupt = sr.replay_sleep_score([sample_row], [], apk_path=corrupt_apk)
    assert res_corrupt["score"] is None
    assert res_corrupt["reason"] == "apk_verification_failed"


def test_missing_emulator_dependency_degrades_safely(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sample_row = _make_sleep_row(
        datetime(2025, 4, 15, 0, 0, tzinfo=SHANGHAI_TZ),
        datetime(2025, 4, 15, 7, 30, tzinfo=SHANGHAI_TZ),
        total=440,
        deep=110,
        light=230,
        rem=100,
    )
    monkeypatch.setattr(sr, "load_verified_sleep_quality_so", lambda _p=None: b"fake-so")

    def _missing_dep(_so: bytes):
        raise ImportError("No module named 'unicorn'")

    monkeypatch.setattr(sr, "_SleepQualityArm64Sandbox", _missing_dep)
    res = sr.replay_sleep_score([sample_row], [])
    assert res["score"] is None
    assert res["source"] == sr.UNAVAILABLE_SOURCE
    assert res["reason"] == "missing_emulator_dependency"


@requires_apk
def test_replay_synthetic_sleep_computes_native_score_and_regularity(
    capsys: pytest.CaptureFixture[str],
) -> None:
    # Synthetic late-onset sleep (6h) vs previous night
    today_row = _make_sleep_row(
        datetime(2025, 4, 15, 1, 10, tzinfo=SHANGHAI_TZ),
        datetime(2025, 4, 15, 7, 20, tzinfo=SHANGHAI_TZ),
        total=360,
        deep=90,
        light=180,
        rem=90,
        awake=10,
        awake_count=2,
        last_stage_code=3,
        algo_version=0,
    )
    yest_regular = _make_sleep_row(
        datetime(2025, 4, 14, 1, 10, tzinfo=SHANGHAI_TZ),
        datetime(2025, 4, 14, 7, 40, tzinfo=SHANGHAI_TZ),
        total=380,
        deep=95,
        light=190,
        rem=95,
        awake=10,
        awake_count=1,
        last_stage_code=3,
        algo_version=0,
    )
    yest_shifted = _make_sleep_row(
        datetime(2025, 4, 13, 23, 0, tzinfo=SHANGHAI_TZ),
        datetime(2025, 4, 14, 6, 30, tzinfo=SHANGHAI_TZ),
        total=440,
        deep=110,
        light=230,
        rem=100,
        awake=10,
        awake_count=1,
        last_stage_code=3,
        algo_version=0,
    )

    res_shifted = sr.replay_sleep_score([today_row], [yest_shifted])
    res_regular = sr.replay_sleep_score([today_row], [yest_regular])
    res_no_yest = sr.replay_sleep_score([today_row], [])

    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == ""

    assert res_shifted["source"] == sr.SLEEP_SCORE_SOURCE
    assert res_shifted["reason"] is None
    assert 1 <= res_shifted["score"] <= 100
    assert res_shifted["sleep_score_version"] == 0
    assert res_shifted["has_long_sleep"] is True
    assert res_shifted["today_segment_count"] == 1
    assert res_shifted["yesterday_segment_count"] == 1

    # Regular bedtime yields a higher score than a 130-minute shifted bedtime
    assert res_regular["source"] == sr.SLEEP_SCORE_SOURCE
    assert res_regular["score"] is not None
    assert res_regular["score"] > res_shifted["score"]
    assert res_no_yest["source"] == sr.SLEEP_SCORE_SOURCE
    assert res_no_yest["score"] is not None

    # Deterministic across repeated calls
    assert sr.replay_sleep_score([today_row], [yest_shifted]) == res_shifted


@requires_apk
def test_replay_handles_minutes_and_true_seconds_units_identically() -> None:
    start = datetime(2025, 5, 10, 23, 20, tzinfo=SHANGHAI_TZ)
    end = datetime(2025, 5, 11, 7, 10, tzinfo=SHANGHAI_TZ)
    y_start = datetime(2025, 5, 9, 23, 15, tzinfo=SHANGHAI_TZ)
    y_end = datetime(2025, 5, 10, 7, 0, tzinfo=SHANGHAI_TZ)

    today_minutes = _make_sleep_row(
        start,
        end,
        total=465,
        deep=115,
        light=250,
        rem=100,
        awake=5,
        awake_count=1,
    )
    today_seconds = _make_sleep_row(
        start,
        end,
        total=465 * 60,
        deep=115 * 60,
        light=250 * 60,
        rem=100 * 60,
        awake=5 * 60,
        awake_count=1,
    )
    yest_minutes = _make_sleep_row(
        y_start, y_end, total=460, deep=110, light=250, rem=100, awake=5, awake_count=1
    )
    yest_seconds = _make_sleep_row(
        y_start,
        y_end,
        total=460 * 60,
        deep=110 * 60,
        light=250 * 60,
        rem=100 * 60,
        awake=5 * 60,
        awake_count=1,
    )

    res_min = sr.replay_sleep_score([today_minutes], [yest_minutes])
    res_sec = sr.replay_sleep_score([today_seconds], [yest_seconds])
    assert res_min == res_sec
    assert res_min["source"] == sr.SLEEP_SCORE_SOURCE
    assert 80 <= res_min["score"] <= 100

    # Short nap (20 min) stored in true seconds (1200s < 1440) still normalized via span
    nap_min = _make_sleep_row(
        datetime(2025, 5, 11, 13, 0, tzinfo=SHANGHAI_TZ),
        datetime(2025, 5, 11, 13, 20, tzinfo=SHANGHAI_TZ),
        total=20,
        deep=0,
        light=0,
        rem=0,
        last_stage_code=None,
    )
    nap_sec = _make_sleep_row(
        datetime(2025, 5, 11, 13, 0, tzinfo=SHANGHAI_TZ),
        datetime(2025, 5, 11, 13, 20, tzinfo=SHANGHAI_TZ),
        total=20 * 60,
        deep=0,
        light=0,
        rem=0,
        last_stage_code=None,
    )
    assert sr.replay_sleep_score([today_minutes, nap_min], [yest_minutes]) == (
        sr.replay_sleep_score([today_minutes, nap_sec], [yest_minutes])
    )


@requires_apk
def test_overlap_and_incomplete_deduplication_matches_xiaomi_rules() -> None:
    today_full_incomplete = _make_sleep_row(
        datetime(2025, 4, 15, 1, 10, tzinfo=SHANGHAI_TZ),
        datetime(2025, 4, 15, 7, 20, tzinfo=SHANGHAI_TZ),
        total=360,
        deep=90,
        light=180,
        rem=90,
        awake=10,
        awake_count=2,
        is_incomplete=True,
        source_record_id="today:full",
    )
    today_partial_nostage = _make_sleep_row(
        datetime(2025, 4, 15, 1, 10, tzinfo=SHANGHAI_TZ),
        datetime(2025, 4, 15, 3, 20, tzinfo=SHANGHAI_TZ),
        total=130,
        deep=0,
        light=0,
        rem=None,
        awake=0,
        awake_count=0,
        last_stage_code=None,
        is_incomplete=True,
        algo_version=None,
        source_record_id="today:partial",
    )
    today_phone = _make_sleep_row(
        datetime(2025, 4, 15, 1, 0, tzinfo=SHANGHAI_TZ),
        datetime(2025, 4, 15, 7, 30, tzinfo=SHANGHAI_TZ),
        total=390,
        deep=0,
        light=0,
        rem=0,
        last_stage_code=6,
        sleep_source="phone",
        is_incomplete=False,
        source_record_id="today:phone",
    )

    yest_incomplete = _make_sleep_row(
        datetime(2025, 4, 13, 23, 0, tzinfo=SHANGHAI_TZ),
        datetime(2025, 4, 14, 5, 30, tzinfo=SHANGHAI_TZ),
        total=380,
        deep=95,
        light=195,
        rem=90,
        awake=10,
        awake_count=1,
        is_incomplete=True,
        source_record_id="yest:inc",
    )
    yest_complete = _make_sleep_row(
        datetime(2025, 4, 13, 23, 0, tzinfo=SHANGHAI_TZ),
        datetime(2025, 4, 14, 6, 30, tzinfo=SHANGHAI_TZ),
        total=440,
        deep=110,
        light=230,
        rem=100,
        awake=10,
        awake_count=1,
        is_incomplete=False,
        source_record_id="yest:comp",
    )

    clean = sr.replay_sleep_score([today_full_incomplete], [yest_complete])
    noisy = sr.replay_sleep_score(
        [today_partial_nostage, today_phone, today_full_incomplete],
        [yest_incomplete, yest_complete],
    )
    assert noisy == clean
    assert noisy["source"] == sr.SLEEP_SCORE_SOURCE
    assert noisy["today_segment_count"] == 1
    assert noisy["yesterday_segment_count"] == 1


@requires_apk
def test_cross_day_sleep_negative_timezone_and_self_overlap_guard() -> None:
    ny_today = _make_sleep_row(
        datetime(2025, 7, 5, 23, 30, tzinfo=NEW_YORK_TZ),
        datetime(2025, 7, 6, 7, 10, tzinfo=NEW_YORK_TZ),
        total=455,
        deep=110,
        light=245,
        rem=100,
        awake=5,
        awake_count=1,
        tz_15min=-20,
        zone_offset=-18000,
        sleep_day="2025-07-06",
        use_utc_z=True,
    )
    ny_yest = _make_sleep_row(
        datetime(2025, 7, 4, 23, 30, tzinfo=NEW_YORK_TZ),
        datetime(2025, 7, 5, 7, 10, tzinfo=NEW_YORK_TZ),
        total=455,
        deep=110,
        light=245,
        rem=100,
        awake=5,
        awake_count=1,
        tz_15min=-20,
        zone_offset=-18000,
        sleep_day="2025-07-05",
        use_utc_z=True,
    )
    sh_today = _make_sleep_row(
        datetime(2025, 7, 5, 23, 30, tzinfo=SHANGHAI_TZ),
        datetime(2025, 7, 6, 7, 10, tzinfo=SHANGHAI_TZ),
        total=455,
        deep=110,
        light=245,
        rem=100,
        awake=5,
        awake_count=1,
        tz_15min=32,
        zone_offset=28800,
        sleep_day="2025-07-06",
    )
    sh_yest = _make_sleep_row(
        datetime(2025, 7, 4, 23, 30, tzinfo=SHANGHAI_TZ),
        datetime(2025, 7, 5, 7, 10, tzinfo=SHANGHAI_TZ),
        total=455,
        deep=110,
        light=245,
        rem=100,
        awake=5,
        awake_count=1,
        tz_15min=32,
        zone_offset=28800,
        sleep_day="2025-07-05",
    )

    res_ny = sr.replay_sleep_score([ny_today], [ny_yest])
    res_sh = sr.replay_sleep_score([sh_today], [sh_yest])
    assert res_ny == res_sh
    assert res_ny["source"] == sr.SLEEP_SCORE_SOURCE

    # Cross-day sleep accidentally duplicated in yesterday's list is filtered out
    res_leaked = sr.replay_sleep_score([ny_today], [ny_yest, ny_today])
    assert res_leaked == res_ny
    assert res_leaked["yesterday_segment_count"] == 1


@requires_apk
def test_sandbox_enforces_syscall_block_and_time_and_insn_limits() -> None:
    so_bytes = sr.load_verified_sleep_quality_so()
    sb = sr._SleepQualityArm64Sandbox(so_bytes)

    # 1. Guest SVC #0 syscall is blocked by UC_HOOK_INTR
    svc_addr = sr._STUB_BASE + 0x1000
    sb.uc.mem_write(svc_addr, b"\x01\x00\x00\xd4")
    with pytest.raises(RuntimeError, match="Blocked guest interrupt/syscall"):
        sb.call(svc_addr)

    # 2. Infinite loop stops promptly at timeout_seconds
    loop_addr = sr._STUB_BASE + 0x1100
    sb.uc.mem_write(loop_addr, b"\x00\x00\x00\x14")  # b .
    t0 = time.monotonic()
    with pytest.raises(sr._EmulationLimitError):
        sb.call(loop_addr, max_insns=100_000_000, timeout_seconds=0.05)
    assert time.monotonic() - t0 < 0.5

    # 3. Tight instruction budget degrades safely via replay_sleep_score
    row = _make_sleep_row(
        datetime(2025, 4, 15, 1, 10, tzinfo=SHANGHAI_TZ),
        datetime(2025, 4, 15, 7, 20, tzinfo=SHANGHAI_TZ),
        total=360,
        deep=90,
        light=180,
        rem=90,
        awake=10,
        awake_count=2,
    )
    res_limit = sr.replay_sleep_score([row], [], max_insns=5)
    assert res_limit["score"] is None
    assert res_limit["source"] == sr.UNAVAILABLE_SOURCE
    assert res_limit["reason"] == "emulation_timeout"


def test_no_native_libraries_or_apks_bundled_in_repo() -> None:
    repo_root = Path(__file__).resolve().parents[1]
    bundled = [
        p
        for folder in ("src", "tests")
        for pattern in ("*.so", "*.apk")
        for p in (repo_root / folder).rglob(pattern)
    ]
    assert bundled == []
