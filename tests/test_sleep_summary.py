from __future__ import annotations

import asyncio
from datetime import datetime
import sys
import types
from typing import Any
from zoneinfo import ZoneInfo

from mcp import Client
import pytest

from mi_health_link.mcp_config import MCPSettings
from mi_health_link.mcp_server import create_mcp_server
from mi_health_link.sleep_summary import (
    build_sleep_summary,
    compute_stage_percentages,
    grade_sleep_score,
    round_percents_to_sum_100,
)


SHANGHAI = ZoneInfo("Asia/Shanghai")


def _ts(iso_shanghai: str) -> int:
    return int(datetime.fromisoformat(iso_shanghai).timestamp())


def _sleep_row(
    start_shanghai: str,
    end_shanghai: str,
    *,
    duration_min: int,
    deep_min: int | None = None,
    light_min: int | None = None,
    rem_min: int | None = None,
    awake_min: int | None = 0,
    awake_count: int | None = 0,
    sleep_source: str = "watch",
    is_incomplete: bool = False,
    algo_version: int | None = 0,
    sleep_efficiency: float | None = None,
    score: int | None = None,
    sleep_day_override: str | None = None,
    sid: str = "synthetic-device-001",
    avg_hr: float | None = None,
    avg_spo2: float | None = None,
    extra_metrics: dict[str, Any] | None = None,
) -> dict[str, Any]:
    bed_epoch = _ts(start_shanghai)
    wake_epoch = _ts(end_shanghai)
    wake_day = datetime.fromtimestamp(wake_epoch, tz=SHANGHAI).date().isoformat()
    metrics: dict[str, Any] = {
        "total_sleep_seconds": duration_min,
        "deep_sleep_seconds": deep_min,
        "light_sleep_seconds": light_min,
        "rem_sleep_seconds": rem_min,
        "awake_seconds": awake_min,
        "awake_count": awake_count,
        "bedtime": bed_epoch,
        "wake_time": wake_epoch,
        "is_incomplete": is_incomplete,
        "sleep_algorithm_version": algo_version,
        "sleep_efficiency_percent": sleep_efficiency,
        "timezone": 32,
    }
    if extra_metrics:
        metrics.update(extra_metrics)
    return {
        "source": "xiaomi",
        "source_record_id": f"synthetic:{bed_epoch}:{wake_epoch}",
        "start_at": datetime.fromtimestamp(bed_epoch, tz=ZoneInfo("UTC")).isoformat(),
        "end_at": datetime.fromtimestamp(wake_epoch, tz=ZoneInfo("UTC")).isoformat(),
        "score": score,
        "avg_hr": avg_hr,
        "avg_spo2": avg_spo2,
        "avg_hrv_ms": None,
        "raw": {
            "key": "sleep",
            "sid": sid,
            "sleep_source": sleep_source,
            "sleep_day": sleep_day_override or wake_day,
            "zone_offset": 28800,
            "metrics": metrics,
        },
    }


class FakeSleepReader:
    def __init__(self, rows: list[dict[str, Any]], *, query_only: bool = False) -> None:
        self.rows = rows
        self.calls: list[tuple[str, str, str]] = []
        if not query_only:
            self.query_all = self._query_all  # type: ignore[method-assign]

    def query(self, metric: str, *, start_at: str, end_at: str, limit: int = 500) -> dict[str, Any]:
        assert metric == "sleep"
        self.calls.append((metric, start_at, end_at))
        start_ts = _ts(start_at)
        end_ts = _ts(end_at)
        matched = [
            row
            for row in self.rows
            if start_ts <= _ts(str(row["start_at"])) <= end_ts
        ]
        return {"metric": metric, "count": len(matched), "records": matched[:limit]}

    def _query_all(self, metric: str, *, start_at: str, end_at: str) -> dict[str, Any]:
        return self.query(metric, start_at=start_at, end_at=end_at, limit=5000)


class RejectAllVerifier:
    async def verify_token(self, token: str):
        return None


def _settings() -> MCPSettings:
    return MCPSettings(
        public_url="https://health.example.com/mcp",
        host="127.0.0.1",
        port=8765,
        supabase_issuer_url="https://project.supabase.co/auth/v1",
        supabase_jwks_url="https://project.supabase.co/auth/v1/.well-known/jwks.json",
        allowed_subject="user-123",
        required_scopes=("openid",),
        supabase_project_url="https://project.supabase.co",
        supabase_publishable_key="sb_publishable_example",
    )


def _seven_day_synthetic_rows() -> list[dict[str, Any]]:
    """Fictional 7-day dataset covering cross-day, overlap, incomplete, and regularity math."""
    return [
        # Day -6 (2025-03-09): 00:30 - 07:40
        _sleep_row(
            "2025-03-09T00:30:00+08:00",
            "2025-03-09T07:40:00+08:00",
            duration_min=420,
            deep_min=105,
            light_min=210,
            rem_min=105,
            awake_min=10,
            awake_count=1,
        ),
        # Day -5 (2025-03-10): cross-day 23:20 (Mar 9) -> 07:00 (Mar 10)
        _sleep_row(
            "2025-03-09T23:20:00+08:00",
            "2025-03-10T07:00:00+08:00",
            duration_min=450,
            deep_min=110,
            light_min=240,
            rem_min=100,
            awake_min=10,
            awake_count=2,
            sleep_day_override="2025-03-09",  # intentionally stale raw.sleep_day
        ),
        # Day -4 (2025-03-11): 00:10 - 06:50 + afternoon nap
        _sleep_row(
            "2025-03-11T00:10:00+08:00",
            "2025-03-11T06:50:00+08:00",
            duration_min=395,
            deep_min=95,
            light_min=205,
            rem_min=95,
            awake_min=5,
            awake_count=1,
        ),
        _sleep_row(
            "2025-03-11T13:20:00+08:00",
            "2025-03-11T14:05:00+08:00",
            duration_min=45,
            deep_min=0,
            light_min=0,
            rem_min=None,
            algo_version=None,
        ),
        # Day -3 (2025-03-12): cross-day 23:40 (Mar 11) -> 07:10 (Mar 12)
        _sleep_row(
            "2025-03-11T23:40:00+08:00",
            "2025-03-12T07:10:00+08:00",
            duration_min=440,
            deep_min=110,
            light_min=230,
            rem_min=100,
            awake_min=10,
            awake_count=1,
        ),
        # Day -2 (2025-03-13): cross-day 23:50 (Mar 12) -> 07:30 (Mar 13)
        _sleep_row(
            "2025-03-12T23:50:00+08:00",
            "2025-03-13T07:30:00+08:00",
            duration_min=450,
            deep_min=115,
            light_min=225,
            rem_min=110,
            awake_min=10,
            awake_count=2,
        ),
        # Day -1 (2025-03-14): overlapping incomplete (335m) + complete (405m)
        _sleep_row(
            "2025-03-14T00:20:00+08:00",
            "2025-03-14T06:00:00+08:00",
            duration_min=335,
            deep_min=85,
            light_min=170,
            rem_min=80,
            is_incomplete=True,
        ),
        _sleep_row(
            "2025-03-14T00:20:00+08:00",
            "2025-03-14T07:10:00+08:00",
            duration_min=405,
            deep_min=105,
            light_min=200,
            rem_min=100,
            awake_min=5,
            awake_count=1,
            is_incomplete=False,
        ),
        # Target day (2025-03-15): overlapping partial (120m, no stages) + full staged (330m, incomplete=True)
        _sleep_row(
            "2025-03-15T01:40:00+08:00",
            "2025-03-15T07:20:00+08:00",
            duration_min=330,
            deep_min=90,
            light_min=155,
            rem_min=85,
            awake_min=10,
            awake_count=2,
            is_incomplete=True,
            algo_version=0,
            avg_hr=61.0,
            avg_spo2=98.0,
        ),
        _sleep_row(
            "2025-03-15T01:40:00+08:00",
            "2025-03-15T03:40:00+08:00",
            duration_min=120,
            deep_min=0,
            light_min=0,
            rem_min=None,
            awake_min=0,
            awake_count=0,
            is_incomplete=True,
            algo_version=None,
        ),
    ]


def test_stage_percentages_largest_remainder_tenths_and_ties() -> None:
    pct = compute_stage_percentages(90, 155, 85)
    assert pct["method"] == "largest_remainder_tenths"
    assert pct["deep"] == 27
    assert pct["light"] == 47
    assert pct["rem"] == 26
    assert pct["deep"] + pct["light"] + pct["rem"] == 100

    # Equal thirds (33.333% each -> tenths 3,3,3): tie priority [rem=1, light=2, deep=0] gives +1 to deep
    tied = compute_stage_percentages(100, 100, 100)
    assert tied["deep"] == 34
    assert tied["rem"] == 33
    assert tied["light"] == 33

    # Zero total returns None
    empty = compute_stage_percentages(0, 0, 0)
    assert empty["deep"] is None
    assert round_percents_to_sum_100([]) == []


def test_grade_sleep_score_thresholds() -> None:
    assert grade_sleep_score(95) == {"level": "EXCELLENT", "short_label": "优", "title": "睡眠质量优"}
    assert grade_sleep_score(90)["level"] == "EXCELLENT"
    assert grade_sleep_score(80) == {"level": "GOOD", "short_label": "良好", "title": "睡眠质量良好"}
    assert grade_sleep_score(71) == {"level": "FAIR", "short_label": "一般", "title": "睡眠质量一般"}
    assert grade_sleep_score(59) == {"level": "POOR", "short_label": "有待提高", "title": "睡眠质量有待提高"}
    assert grade_sleep_score(0) is None
    assert grade_sleep_score(None) is None


def test_full_summary_with_mocked_replay_and_peer(monkeypatch: pytest.MonkeyPatch) -> None:
    rows = _seven_day_synthetic_rows()
    reader = FakeSleepReader(rows)

    replay_calls: list[tuple[list[dict[str, Any]], list[dict[str, Any]]]] = []
    peer_calls: list[int] = []

    fake_replay = types.ModuleType("mi_health_link.sleep_replay")

    def fake_replay_sleep_score(today: list[dict[str, Any]], yesterday: list[dict[str, Any]]) -> dict[str, Any]:
        replay_calls.append((today, yesterday))
        return {
            "score": 71,
            "source": "native_libsleepquality",
            "reason": None,
            "long_sleep_evaluation": 12,
            "day_sleep_evaluation": 0,
            "sleep_stage": 2,
        }

    fake_replay.replay_sleep_score = fake_replay_sleep_score  # type: ignore[attr-defined]

    fake_peer = types.ModuleType("mi_health_link.sleep_peer")

    def fake_sleep_peer_percentage(score: int) -> dict[str, Any]:
        peer_calls.append(score)
        return {
            "percent": 48,
            "source": "xiaomi_sleep_distribution",
            "reason": None,
        }

    fake_peer.sleep_peer_percentage = fake_sleep_peer_percentage  # type: ignore[attr-defined]

    monkeypatch.setitem(sys.modules, "mi_health_link.sleep_replay", fake_replay)
    monkeypatch.setitem(sys.modules, "mi_health_link.sleep_peer", fake_peer)

    result = build_sleep_summary(reader=reader, day="2025-03-15", timezone=SHANGHAI)

    # Exact core metrics
    assert result["day"] == "2025-03-15"
    assert result["timezone"] == "Asia/Shanghai"
    assert result["has_data"] is True
    assert result["quality_state"] == "HIGH_ACCURACY"
    assert result["times"]["bedtime_hhmm"] == "01:40"
    assert result["times"]["wake_time_hhmm"] == "07:20"
    assert result["times"]["in_bed_minutes"] == 340
    assert result["duration"]["total_sleep_minutes"] == 330
    assert result["duration"]["main_sleep_minutes"] == 330
    assert result["duration"]["nap_minutes"] == 0
    assert result["stages"]["deep_minutes"] == 90
    assert result["stages"]["light_minutes"] == 155
    assert result["stages"]["rem_minutes"] == 85
    assert result["stages"]["awake_minutes"] == 10
    assert result["stages"]["percentages"]["deep"] == 27
    assert result["stages"]["percentages"]["light"] == 47
    assert result["stages"]["percentages"]["rem"] == 26
    assert result["awake"]["minutes"] == 10
    assert result["awake"]["count"] == 2
    assert result["efficiency"]["percent"] == 97
    assert result["efficiency"]["source"] == "computed_from_bed_wake_span"

    # Regularity (7-day earliest long sleep + IQR + truncation)
    reg = result["regularity"]
    assert reg["status"] == "available"
    assert reg["sample_days"] == 7
    assert reg["deviation_minutes"] == 87
    assert reg["direction"] == "later"
    assert reg["bucket"] == "mild"
    assert reg["label"] == "较不规律"
    assert reg["display_text"] == "晚 1 小时 27 分钟"

    # Score, grade, peer, evaluation codes
    assert result["score"]["value"] == 71
    assert result["score"]["grade"] == {"level": "FAIR", "short_label": "一般", "title": "睡眠质量一般"}
    assert result["score"]["source"] == "native_libsleepquality"
    assert result["score"]["evaluation_codes"] == {
        "sleep_stage": 2,
        "long_sleep_evaluation": 12,
        "day_sleep_evaluation": 0,
    }
    assert result["peer_comparison"] == {
        "percent": 48,
        "text": "高于 48% 同龄用户",
        "source": "xiaomi_sleep_distribution",
        "reason": None,
    }

    # Verify deduplicated raw complete sleep rows passed to sleep_replay(today, yesterday)
    assert len(replay_calls) == 1
    today_arg, yesterday_arg = replay_calls[0]
    assert len(today_arg) == 1
    assert today_arg[0]["raw"]["metrics"]["total_sleep_seconds"] == 330
    assert "source_record_id" in today_arg[0]
    assert len(yesterday_arg) == 1
    assert yesterday_arg[0]["raw"]["metrics"]["total_sleep_seconds"] == 405
    assert peer_calls == [71]

    # Confirmable factor tags (algo=0 -> 27% deep is normal in 20..40%)
    factors = result["evaluations"]["factors"]
    assert factors["duration"]["label"] == "偏低"
    assert factors["onset"]["label"] == "过晚"
    assert factors["deep"]["label"] == "正常"
    assert factors["awake"]["label"] == "正常"
    assert factors["efficiency"]["label"] == "正常"
    assert factors["regularity"]["label"] == "较不规律"
    problem_ids = [p["id"] for p in result["evaluations"]["problems"]]
    assert problem_ids == ["A", "E"]
    assert result["evaluations"]["preview_text"] is not None

    # Deduplication metadata and privacy hygiene (no sid / source_record_id in output)
    assert result["records"]["raw_count"] == 2
    assert result["records"]["deduplicated_count"] == 1
    assert result["records"]["dropped_overlap_count"] == 1
    assert result["records"]["incomplete_kept_count"] == 1
    assert "sid" not in result["records"]["sessions"][0]
    assert "source_record_id" not in result["records"]["sessions"][0]


def test_real_modules_degrade_cleanly_without_apk_or_network(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With no MI_HEALTH_MENSTRUAL_APK set, real sleep_replay & sleep_peer degrade offline."""
    monkeypatch.delenv("MI_HEALTH_MENSTRUAL_APK", raising=False)
    rows = _seven_day_synthetic_rows()
    reader = FakeSleepReader(rows)

    result = build_sleep_summary(reader=reader, day="2025-03-15", timezone=SHANGHAI)

    assert result["has_data"] is True
    assert result["duration"]["total_sleep_minutes"] == 330
    assert result["stages"]["percentages"]["deep"] == 27
    assert result["efficiency"]["percent"] == 97
    assert result["regularity"]["deviation_minutes"] == 87
    assert result["score"]["value"] is None
    assert result["score"]["source"] == "unavailable"
    assert result["score"]["reason"] == "apk_not_found"
    assert result["peer_comparison"]["source"] == "skipped"
    assert result["peer_comparison"]["reason"] == "no_valid_sleep_score"


def test_peer_skipped_when_replay_missing_or_no_valid_score(monkeypatch: pytest.MonkeyPatch) -> None:
    rows = _seven_day_synthetic_rows()
    reader = FakeSleepReader(rows)

    peer_called = False
    fake_peer = types.ModuleType("mi_health_link.sleep_peer")

    def forbidden_peer(_score: int) -> dict[str, Any]:
        nonlocal peer_called
        peer_called = True
        return {"percent": 50, "source": "should_not_run", "reason": None}

    fake_peer.sleep_peer_percentage = forbidden_peer  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "mi_health_link.sleep_peer", fake_peer)

    # Case 1: sleep_replay module absent
    monkeypatch.setitem(sys.modules, "mi_health_link.sleep_replay", None)  # triggers ImportError
    res_missing = build_sleep_summary(reader=reader, day="2025-03-15", timezone=SHANGHAI)
    assert res_missing["duration"]["total_sleep_minutes"] == 330
    assert res_missing["stages"]["percentages"]["deep"] == 27
    assert res_missing["regularity"]["deviation_minutes"] == 87
    assert res_missing["score"]["value"] is None
    assert res_missing["score"]["source"] == "unavailable"
    assert res_missing["peer_comparison"]["source"] == "skipped"
    assert res_missing["peer_comparison"]["reason"] == "no_valid_sleep_score"
    assert peer_called is False

    # Case 2: sleep_replay returns score=0 (invalid)
    fake_replay = types.ModuleType("mi_health_link.sleep_replay")
    fake_replay.replay_sleep_score = lambda _t, _y: {  # type: ignore[attr-defined]
        "score": 0,
        "source": "native_libsleepquality",
        "reason": "no_rem_data",
    }
    monkeypatch.setitem(sys.modules, "mi_health_link.sleep_replay", fake_replay)
    res_zero = build_sleep_summary(reader=reader, day="2025-03-15", timezone=SHANGHAI)
    assert res_zero["score"]["value"] is None
    assert res_zero["score"]["grade"] is None
    assert res_zero["peer_comparison"]["source"] == "skipped"
    assert peer_called is False


def test_optional_module_exceptions_do_not_break_base_summary(monkeypatch: pytest.MonkeyPatch) -> None:
    rows = _seven_day_synthetic_rows()
    reader = FakeSleepReader(rows)

    fake_replay = types.ModuleType("mi_health_link.sleep_replay")

    def boom_replay(_t, _y):
        raise RuntimeError("replay crashed")

    fake_replay.replay_sleep_score = boom_replay  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "mi_health_link.sleep_replay", fake_replay)

    res1 = build_sleep_summary(reader=reader, day="2025-03-15", timezone=SHANGHAI)
    assert res1["duration"]["total_sleep_minutes"] == 330
    assert res1["efficiency"]["percent"] == 97
    assert res1["score"]["value"] is None
    assert res1["score"]["source"] == "error"
    assert res1["score"]["reason"] == "sleep_replay_failed:RuntimeError"
    assert res1["peer_comparison"]["source"] == "skipped"

    # Replay succeeds, peer raises
    fake_replay.replay_sleep_score = lambda _t, _y: {"score": 82, "source": "mock_replay", "reason": None}  # type: ignore[attr-defined]
    fake_peer = types.ModuleType("mi_health_link.sleep_peer")

    def boom_peer(_score: int):
        raise ConnectionError("network down")

    fake_peer.sleep_peer_percentage = boom_peer  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "mi_health_link.sleep_peer", fake_peer)

    res2 = build_sleep_summary(reader=reader, day="2025-03-15", timezone=SHANGHAI)
    assert res2["score"]["value"] == 82
    assert res2["score"]["grade"]["level"] == "GOOD"
    assert res2["peer_comparison"]["percent"] is None
    assert res2["peer_comparison"]["source"] == "error"
    assert res2["peer_comparison"]["reason"] == "sleep_peer_failed:ConnectionError"


def test_watch_beats_phone_and_cross_day_and_naps_and_iqr_outlier(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "mi_health_link.sleep_replay", None)
    monkeypatch.setitem(sys.modules, "mi_health_link.sleep_peer", None)

    rows = [
        # 3 normal nights around 23:00
        _sleep_row("2025-04-09T23:00:00+08:00", "2025-04-10T07:00:00+08:00", duration_min=480, deep_min=100, light_min=280, rem_min=100, algo_version=1),
        _sleep_row("2025-04-10T23:00:00+08:00", "2025-04-11T07:00:00+08:00", duration_min=480, deep_min=100, light_min=280, rem_min=100, algo_version=1),
        _sleep_row("2025-04-11T23:00:00+08:00", "2025-04-12T07:00:00+08:00", duration_min=480, deep_min=100, light_min=280, rem_min=100, algo_version=1),
        # Extreme outlier night at 06:00 (7 hours later -> filtered by IQR fence of 3h)
        _sleep_row("2025-04-13T06:00:00+08:00", "2025-04-13T11:00:00+08:00", duration_min=300, deep_min=60, light_min=180, rem_min=60, algo_version=1),
        # Target day (2025-04-14): cross-day watch sleep + overlapping phone sleep + afternoon nap
        _sleep_row(
            "2025-04-13T23:00:00+08:00",
            "2025-04-14T07:00:00+08:00",
            duration_min=460,
            deep_min=110,
            light_min=250,
            rem_min=100,
            awake_min=20,
            awake_count=1,
            sleep_source="watch",
            algo_version=1,
            score=85,
        ),
        _sleep_row(
            "2025-04-13T22:50:00+08:00",
            "2025-04-14T07:10:00+08:00",
            duration_min=500,
            deep_min=0,
            light_min=0,
            rem_min=None,
            sleep_source="phone",
            sid="hlth.gen_phone",
            algo_version=None,
        ),
        _sleep_row(
            "2025-04-14T13:30:00+08:00",
            "2025-04-14T14:15:00+08:00",
            duration_min=45,
            deep_min=0,
            light_min=0,
            rem_min=None,
            sleep_source="watch",
            algo_version=None,
        ),
    ]
    reader = FakeSleepReader(rows, query_only=True)
    res = build_sleep_summary(reader=reader, day="2025-04-14", timezone=SHANGHAI)

    # Watch beat phone despite phone being longer; nap kept alongside long sleep
    assert res["records"]["raw_count"] == 3
    assert res["records"]["deduplicated_count"] == 2
    assert res["records"]["dropped_overlap_count"] == 1
    assert res["duration"]["main_sleep_minutes"] == 460
    assert res["duration"]["nap_minutes"] == 45
    assert res["duration"]["nap_count"] == 1
    assert res["duration"]["total_sleep_minutes"] == 505
    assert res["times"]["cross_day"] is True
    assert res["times"]["bedtime_hhmm"] == "23:00"
    assert res["times"]["wake_time_hhmm"] == "07:00"

    # IQR filtered the 06:00 outlier so deviation is 0 min -> regular
    assert res["regularity"]["status"] == "available"
    assert res["regularity"]["sample_days"] == 5
    assert res["regularity"]["filtered_outlier_days"] == 1
    assert res["regularity"]["deviation_minutes"] == 0
    assert res["regularity"]["bucket"] == "regular"
    assert res["regularity"]["display_text"] == "无偏差"

    # algo_version=1 -> deep 24% > 20% -> "偏高"
    assert res["sleep_algorithm"]["is_new_deep_algorithm"] is True
    assert res["evaluations"]["factors"]["deep"]["label"] == "偏高"

    # Stored score fallback when replay module is unavailable
    assert res["score"]["value"] == 85
    assert res["score"]["source"] == "stored_record"
    assert res["score"]["grade"]["level"] == "GOOD"


def test_insufficient_regularity_and_no_data_day(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "mi_health_link.sleep_replay", None)
    monkeypatch.setitem(sys.modules, "mi_health_link.sleep_peer", None)
    rows = [
        _sleep_row("2025-04-13T01:00:00+08:00", "2025-04-13T07:00:00+08:00", duration_min=360, deep_min=80, light_min=200, rem_min=80),
        _sleep_row("2025-04-14T01:00:00+08:00", "2025-04-14T07:00:00+08:00", duration_min=360, deep_min=80, light_min=200, rem_min=80),
    ]
    reader = FakeSleepReader(rows)

    res = build_sleep_summary(reader=reader, day="2025-04-14", timezone=SHANGHAI)
    assert res["regularity"]["status"] == "insufficient_history"
    assert res["regularity"]["sample_days"] == 2
    assert res["regularity"]["missing_days"] == 2

    empty_res = build_sleep_summary(reader=reader, day="2025-04-20", timezone=SHANGHAI)
    assert empty_res["has_data"] is False
    assert empty_res["quality_state"] == "NO_DATA"
    assert empty_res["score"]["value"] is None
    assert empty_res["peer_comparison"]["source"] == "skipped"


def test_mcp_tool_get_sleep_summary_registration_and_call(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "mi_health_link.sleep_replay", None)
    monkeypatch.setitem(sys.modules, "mi_health_link.sleep_peer", None)
    rows = _seven_day_synthetic_rows()
    reader = FakeSleepReader(rows)

    async def run() -> None:
        server = create_mcp_server(
            _settings(),
            token_verifier=RejectAllVerifier(),
            health_reader=reader,
        )
        async with Client(server, raise_exceptions=True) as client:
            tools = await client.list_tools()
            names = {tool.name for tool in tools.tools}
            assert "get_sleep_summary" in names

            result = await client.call_tool("get_sleep_summary", {"day": "2025-03-15"})
            assert result.is_error is False
            data = result.structured_content
            assert data is not None
            assert data["day"] == "2025-03-15"
            assert data["duration"]["total_sleep_minutes"] == 330
            assert data["stages"]["percentages"]["deep"] == 27
            assert data["efficiency"]["percent"] == 97
            assert data["regularity"]["deviation_minutes"] == 87
            assert data["regularity"]["label"] == "较不规律"

            bad = await client.call_tool("get_sleep_summary", {"day": "not-a-date"})
            assert bad.is_error is True

    asyncio.run(run())

    with pytest.raises(ValueError, match="YYYY-MM-DD"):
        build_sleep_summary(reader=reader, day="not-a-date")
