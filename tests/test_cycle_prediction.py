from datetime import date, datetime
import json
from pathlib import Path
from zoneinfo import ZoneInfo

from mi_health_link.algo_curse import (
    load_algo_curse_file,
    validate_algo_curse_rows,
)
from mi_health_link.cycle_prediction import (
    extract_recent_paired_periods,
    local_midnight_epoch,
    predict_xiaomi_cycle,
    summarize_skin_temperature_coverage,
)


SHANGHAI = ZoneInfo("Asia/Shanghai")


def boundary(kind: str, day: str) -> dict[str, str]:
    return {"record_type": kind, "start_at": f"{day}T00:00:00+08:00"}


def _sec(day_iso: str) -> int:
    return local_midnight_epoch(date.fromisoformat(day_iso), SHANGHAI)


def _sample_algo_rows(
    *,
    status: int = 0,
    start0: str = "2026-09-01",
    end0: str = "2026-09-05",
    ovu0: str = "2026-09-14",
    start1: str = "2026-09-29",
    end1: str = "2026-10-03",
    ovu1: str = "2026-10-13",
    start2: str = "2026-10-27",
    end2: str = "2026-10-31",
    ovu2: str = "2026-11-10",
    curse_period: int = 5,
    menstrual_period: int = 28,
) -> list[dict[str, int]]:
    return [
        {
            "id": 0,
            "startTime": _sec(start0),
            "endTime": _sec(end0),
            "ovulationTime": _sec(ovu0),
            "cursePeriod": curse_period,
            "menstrualPeriod": menstrual_period,
            "status": status,
        },
        {
            "id": 1,
            "startTime": _sec(start1),
            "endTime": _sec(end1),
            "ovulationTime": _sec(ovu1),
            "cursePeriod": curse_period,
            "menstrualPeriod": menstrual_period,
            "status": status,
        },
        {
            "id": 2,
            "startTime": _sec(start2),
            "endTime": _sec(end2),
            "ovulationTime": _sec(ovu2),
            "cursePeriod": curse_period,
            "menstrualPeriod": menstrual_period,
            "status": status,
        },
    ]


def _four_cycle_rows() -> list[dict[str, str]]:
    return [
        boundary("period_start", "2026-06-08"),
        boundary("period_end", "2026-06-13"),
        boundary("period_start", "2026-07-04"),
        boundary("period_end", "2026-07-08"),
        boundary("period_start", "2026-08-01"),
        boundary("period_end", "2026-08-05"),
        boundary("period_start", "2026-09-01"),
        boundary("period_end", "2026-09-05"),
    ]


def test_synthetic_average_and_duration_fixture():
    result = predict_xiaomi_cycle(_four_cycle_rows(), as_of=date(2026, 9, 15))

    assert result["engine"] == "xiaomi_calendar_compatible"
    assert result["cycle_days"] == 28
    assert result["period_days"] == 5
    assert result["predicted_period"] == {
        "start": "2026-09-29",
        "end": "2026-10-03",
    }
    # Current cycle starts on 2026-09-01; ovulation offset is 28 - 13 - 1 = +14 days -> 2026-09-15
    assert result["ovulation_date"] == "2026-09-15"
    assert result["fertile_window"] == {
        "start": "2026-09-10",
        "end": "2026-09-19",
    }
    assert result["current_cycle"]["cycle_start"] == "2026-09-01"
    assert result["current_cycle"]["ovulation_date"] == "2026-09-15"
    assert result["next_cycle"]["predicted_period"] == {
        "start": "2026-09-29",
        "end": "2026-10-03",
    }
    assert result["next_cycle"]["ovulation_date"] == "2026-10-13"
    assert result["next_cycle"]["fertile_window"] == {
        "start": "2026-10-08",
        "end": "2026-10-17",
    }
    assert result["source"] == "calendar_fallback"
    assert result["is_official_algo"] is False
    assert result["fallback_reason"] == "algo_curse_not_configured"
    assert result["ovulation"]["source"] == "calendar_fallback"
    assert result["ovulation"]["kind"] == "calendar_estimate"
    assert result["ovulation"]["confirmed"] is False


def test_past_calendar_ovulation_is_never_marked_confirmed():
    result = predict_xiaomi_cycle(_four_cycle_rows(), as_of=date(2026, 9, 22))

    assert result["ovulation_date"] == "2026-09-15"
    assert result["ovulation"]["temporal_position"] == "past"
    assert result["ovulation"]["kind"] == "calendar_estimate"
    assert result["ovulation"]["confirmed"] is False
    assert result["ovulation"]["is_official_algo"] is False


def test_synthetic_varying_intervals_predict_two_day_reminder():
    rows = [
        boundary("period_start", "2026-05-26"),
        boundary("period_end", "2026-05-30"),
        boundary("period_start", "2026-06-21"),
        boundary("period_end", "2026-06-25"),
        boundary("period_start", "2026-07-21"),
        boundary("period_end", "2026-07-25"),
        boundary("period_start", "2026-08-19"),
        boundary("period_end", "2026-08-23"),
    ]

    result = predict_xiaomi_cycle(rows, as_of=date(2026, 9, 14))

    assert result["cycle_days"] == 28
    assert result["period_days"] == 5
    assert result["predicted_period"]["start"] == "2026-09-16"
    assert result["predicted_period"]["end"] == "2026-09-20"
    assert result["days_until_period"] == 2
    assert result["reminder"] == {"active": True, "lead_days": 7}
    assert result["ovulation_date"] == "2026-09-02"
    assert result["next_cycle"]["ovulation_date"] == "2026-09-30"


def test_insufficient_history_is_explicit():
    result = predict_xiaomi_cycle(
        [boundary("period_start", "2026-09-01")],
        as_of=date(2026, 9, 15),
    )

    assert result == {
        "engine": "xiaomi_calendar_compatible",
        "available": False,
        "reason": "insufficient_history",
        "start_count": 1,
    }


def test_boundaries_are_sorted_deduplicated_and_use_shanghai_date():
    rows = [
        boundary("period_end", "2026-08-23"),
        boundary("period_start", "2026-05-26"),
        boundary("period_end", "2026-05-30"),
        boundary("period_start", "2026-06-21"),
        boundary("period_end", "2026-06-25"),
        boundary("period_start", "2026-07-21"),
        boundary("period_end", "2026-07-25"),
        boundary("period_start", "2026-08-19"),
        boundary("period_start", "2026-08-19"),
        {"record_type": "note", "start_at": "2026-08-21T00:00:00+08:00"},
    ]

    result = predict_xiaomi_cycle(rows, as_of=date(2026, 9, 15))

    assert result["available"] is True
    assert result["predicted_period"]["start"] == "2026-09-16"


def test_out_of_range_cycle_omits_ovulation_and_fertile_window():
    rows = []
    for start, end in (
        ("2026-01-01", "2026-01-05"),
        ("2026-03-02", "2026-03-06"),
        ("2026-05-01", "2026-05-05"),
        ("2026-06-30", "2026-07-04"),
    ):
        rows.extend((boundary("period_start", start), boundary("period_end", end)))

    result = predict_xiaomi_cycle(rows, as_of=date(2026, 7, 1))

    assert result["cycle_days"] == 60
    assert result["ovulation_date"] is None
    assert result["fertile_window"] is None
    assert result["next_cycle"]["ovulation_date"] is None


def test_verified_algo_curse_app_export_passes_through_and_keeps_unconfirmed():
    result = predict_xiaomi_cycle(
        _four_cycle_rows(),
        as_of=date(2026, 9, 16),
        algo_curse_rows=_sample_algo_rows(ovu0="2026-09-14"),
    )

    assert result["engine"] == "xiaomi_algo_curse"
    assert result["source"] == "xiaomi_app_export"
    assert result["is_official_algo"] is True
    assert result["ovulation_date"] == "2026-09-14"
    assert result["ovulation"]["source"] == "xiaomi_app_export"
    assert result["ovulation"]["kind"] == "algo_retrospective_or_past_estimate"
    assert result["ovulation"]["temporal_position"] == "past"
    assert result["ovulation"]["confirmed"] is False
    assert result["predicted_period"] == {"start": "2026-09-29", "end": "2026-10-03"}
    assert result["next_cycle"]["ovulation_date"] == "2026-10-13"
    assert result["second_cycle"]["ovulation_date"] == "2026-11-10"
    assert result["calendar_fallback"]["ovulation_date"] == "2026-09-15"


def test_verified_native_replay_is_distinguished_from_app_export():
    result = predict_xiaomi_cycle(
        _four_cycle_rows(),
        as_of=date(2026, 9, 10),
        algo_curse_rows=_sample_algo_rows(ovu0="2026-09-14"),
        algo_curse_metadata={
            "source": "xiaomi_native_replay",
            "generated_day": "2026-09-10",
            "cycle_settings_source": "inferred_from_history",
            "feature_count": 32,
        },
    )

    assert result["engine"] == "xiaomi_native_replay"
    assert result["source"] == "xiaomi_native_replay"
    assert result["is_official_algo"] is True
    assert result["cycle_settings"]["source"] == "inferred_from_history"
    assert result["ovulation"]["source"] == "xiaomi_native_replay"
    assert result["ovulation"]["kind"] == "algo_predicted"
    assert result["ovulation"]["temporal_position"] == "future"
    assert result["ovulation"]["confirmed"] is False


def test_upcoming_first_prediction_cycle_does_not_shift_next_ovulation_into_current():
    # Latest recorded start is 2026-09-01, algo_curse id=0 starts at 2026-09-29 with ovu=2026-10-13
    rows = _sample_algo_rows(
        start0="2026-09-29",
        end0="2026-10-03",
        ovu0="2026-10-13",
        start1="2026-10-27",
        end1="2026-10-31",
        ovu1="2026-11-10",
        start2="2026-11-24",
        end2="2026-11-28",
        ovu2="2026-12-08",
    )
    result = predict_xiaomi_cycle(
        _four_cycle_rows(),
        as_of=date(2026, 9, 15),
        algo_curse_rows=rows,
    )

    assert result["predicted_period"] == {"start": "2026-09-29", "end": "2026-10-03"}
    assert result["next_cycle"]["ovulation_date"] == "2026-10-13"
    assert result["ovulation_date"] == "2026-09-15"
    assert result["ovulation"]["source"] == "calendar_fallback"
    assert result["ovulation"]["is_official_algo"] is False
    assert result["ovulation"]["fallback_reason"] == "algo_curse_current_cycle_ovulation_absent"


def test_algo_curse_rejects_milliseconds_nonzero_status_stale_cycle_and_expired_cache():
    # Milliseconds rejected
    ms_rows = _sample_algo_rows()
    ms_rows[0]["ovulationTime"] *= 1000
    res_ms = predict_xiaomi_cycle(_four_cycle_rows(), as_of=date(2026, 9, 15), algo_curse_rows=ms_rows)
    assert res_ms["engine"] == "xiaomi_calendar_compatible"
    assert res_ms["fallback_reason"] == "invalid_time_unit_milliseconds"

    # status != 0 rejected
    res_status = predict_xiaomi_cycle(
        _four_cycle_rows(),
        as_of=date(2026, 9, 15),
        algo_curse_rows=_sample_algo_rows(status=1),
    )
    assert res_status["engine"] == "xiaomi_calendar_compatible"
    assert res_status["fallback_reason"] == "algo_status_not_success"

    # Newer recorded period makes algo_curse stale
    newer_rows = [*_four_cycle_rows(), boundary("period_start", "2026-09-28")]
    res_stale = predict_xiaomi_cycle(
        newer_rows,
        as_of=date(2026, 9, 29),
        algo_curse_rows=_sample_algo_rows(start0="2026-09-01"),
    )
    assert res_stale["engine"] == "xiaomi_calendar_compatible"
    assert res_stale["fallback_reason"] == "cycle_mismatch_newer_period_recorded"

    # Expired cache (generated 10 days before as_of, max_age=7)
    res_expired = predict_xiaomi_cycle(
        _four_cycle_rows(),
        as_of=date(2026, 9, 20),
        algo_curse_rows=_sample_algo_rows(),
        algo_curse_metadata={"source": "xiaomi_native_replay", "generated_day": "2026-09-05"},
        algo_curse_max_age_days=7,
    )
    assert res_expired["engine"] == "xiaomi_calendar_compatible"
    assert res_expired["fallback_reason"] == "algo_curse_cache_expired"

    # as_of out of range
    res_oor = predict_xiaomi_cycle(
        _four_cycle_rows(),
        as_of=date(2027, 2, 1),
        algo_curse_rows=_sample_algo_rows(),
    )
    assert res_oor["engine"] == "xiaomi_calendar_compatible"
    assert res_oor["fallback_reason"] == "as_of_out_of_range"

    # Incomplete rows (missing id=2)
    val_inc = validate_algo_curse_rows(_sample_algo_rows()[:2], as_of=date(2026, 9, 15))
    assert val_inc["valid"] is False
    assert val_inc["reason"] == "algo_curse_incomplete_rows"


def test_manual_ovulation_is_distinguished_as_confirmed():
    result = predict_xiaomi_cycle(
        _four_cycle_rows(),
        as_of=date(2026, 9, 16),
        manual_ovulation_records=[{"ovulation_date": "2026-09-13"}],
    )

    assert result["ovulation_date"] == "2026-09-13"
    assert result["ovulation"]["source"] == "manual"
    assert result["ovulation"]["kind"] == "manual"
    assert result["ovulation"]["confirmed"] is True
    assert result["ovulation"]["is_official_algo"] is False


def test_load_algo_curse_file_handles_direct_list_wrapper_and_errors(tmp_path: Path):
    assert load_algo_curse_file(None)["reason"] == "algo_curse_not_configured"
    assert load_algo_curse_file(tmp_path / "missing.json")["reason"] == "algo_curse_file_not_found"
    assert load_algo_curse_file(tmp_path)["reason"] == "algo_curse_not_regular_file"

    bad = tmp_path / "bad.json"
    bad.write_text("{not-json", encoding="utf-8")
    assert load_algo_curse_file(bad)["reason"] == "algo_curse_invalid_json"

    direct = tmp_path / "direct.json"
    direct.write_text(json.dumps(_sample_algo_rows()), encoding="utf-8")
    loaded_direct = load_algo_curse_file(direct)
    assert loaded_direct["loaded"] is True
    assert len(loaded_direct["rows"]) == 3

    wrapped = tmp_path / "wrapped.json"
    wrapped.write_text(
        json.dumps({"source": "xiaomi_native_replay", "generated_day": "2026-09-15", "rows": _sample_algo_rows()}),
        encoding="utf-8",
    )
    loaded_wrapped = load_algo_curse_file(wrapped)
    assert loaded_wrapped["loaded"] is True
    assert loaded_wrapped["metadata"]["source"] == "xiaomi_native_replay"


def test_skin_temperature_coverage_reports_factual_gaps_without_fake_estimation():
    trend = [
        {
            "measured_at": "2026-09-10T07:00:00+08:00",
            "value": {"time": _sec("2026-09-10"), "status": 0, "base_temp": 35.6, "base_line": 35.5, "diff_temp": 0.1},
        },
        {
            "measured_at": "2026-09-11T07:00:00+08:00",
            "value": {"time": _sec("2026-09-11"), "status": 2, "base_temp": 36.8, "base_line": 35.5, "diff_temp": 1.3},
        },
    ]
    chars = [
        {"measured_at": "2026-09-10T07:00:00+08:00", "value": {"time": _sec("2026-09-10")}},
        {"measured_at": "2026-09-11T07:00:00+08:00", "value": {"time": _sec("2026-09-11")}},
    ]
    cov = summarize_skin_temperature_coverage(
        as_of=date(2026, 9, 15),
        temperature_trend_records=trend,
        temperature_characteristic_records=chars,
        algo_curse_status={"valid": False, "reason": "algo_curse_not_configured"},
    )

    assert cov["window_days"] == 60
    assert cov["temperature_trend"]["valid_days"] == 2
    assert cov["temperature_trend"]["status_counts"] == {"high_anomaly": 1, "normal": 1}
    assert cov["temperature_trend"]["can_substitute_raw_temperature_file"] is False
    assert cov["temperature_characteristic"]["valid_days"] == 2
    assert cov["temperature_characteristic"]["has_payload_beyond_time"] is False
    assert "raw_temperature_fds_file_not_in_normalized_db" in cov["missing_reasons"]
    assert "temperature_characteristic_time_only_index" in cov["missing_reasons"]
    assert "fewer_than_25_trend_days_in_60d_window" in cov["missing_reasons"]


def test_extract_recent_paired_periods_uses_shanghai_dates_within_60_days():
    rows = [
        *_four_cycle_rows(),
        # Unpaired ongoing start should not be emitted in paired starts/ends
        boundary("period_start", "2026-09-29"),
    ]
    starts, ends = extract_recent_paired_periods(rows, as_of=date(2026, 9, 30))

    assert len(starts) == len(ends) == 2
    assert starts == [_sec("2026-08-01"), _sec("2026-09-01")]
    assert ends == [_sec("2026-08-05"), _sec("2026-09-05")]


def test_overdue_calendar_rolls_over_by_whole_cycles():
    # Latest start 2026-09-01, cycle_days=28 -> 2026-10-05 is 34 days later -> rolled_over_cycles=1
    result = predict_xiaomi_cycle(_four_cycle_rows(), as_of=date(2026, 10, 5))

    assert result["engine"] == "xiaomi_calendar_compatible"
    assert result["current_cycle"]["latest_recorded_period_start"] == "2026-09-01"
    assert result["current_cycle"]["rolled_over_cycles"] == 1
    assert result["current_cycle"]["cycle_start"] == "2026-09-29"
    assert result["ovulation_date"] == "2026-10-13"
    assert result["predicted_period"] == {"start": "2026-10-27", "end": "2026-10-31"}
    assert result["days_until_period"] == 22
    assert result["next_cycle"]["ovulation_date"] == "2026-11-10"

    # Two full cycles overdue (61 days later -> rolled_over_cycles=2)
    result2 = predict_xiaomi_cycle(_four_cycle_rows(), as_of=date(2026, 11, 1))
    assert result2["current_cycle"]["rolled_over_cycles"] == 2
    assert result2["current_cycle"]["cycle_start"] == "2026-10-27"
    assert result2["ovulation_date"] == "2026-11-10"
    assert result2["predicted_period"] == {"start": "2026-11-24", "end": "2026-11-28"}


def test_apk_priority_uses_history_when_ge_4_and_cloud_setting_when_lt_4():
    cloud = {
        "available": True,
        "status": "ok",
        "configured_cycle_days": 32,
        "configured_period_days": 7,
        "prediction_enabled": True,
        "algo_prediction_enabled": True,
    }

    # 1. >=4 starts & >=4 ended periods -> history calc (28d, 5d) wins over cloud setting (32d, 7d)
    res_full = predict_xiaomi_cycle(
        _four_cycle_rows(),
        as_of=date(2026, 9, 15),
        curse_setting=cloud,
    )
    assert res_full["cycle_days"] == 28
    assert res_full["period_days"] == 5
    cs = res_full["cycle_settings"]
    assert cs["source"] == "history_calc_with_cloud_setting"
    assert cs["cycle_days_source"] == "history_calc"
    assert cs["period_days_source"] == "history_calc"
    assert cs["configured_cycle_days"] == 32
    assert cs["configured_period_days"] == 7
    assert cs["config_matches_effective"] == {
        "cycle_days_matches_config": False,
        "period_days_matches_config": False,
    }
    assert cs["app_active_prediction_engine"] == "xiaomi_algo_curse"

    # 2. <4 starts (2 starts, 2 ended) -> falls back to cloud setting (32d, 7d)
    two_cycles = [
        boundary("period_start", "2026-08-01"),
        boundary("period_end", "2026-08-05"),
        boundary("period_start", "2026-09-01"),
        boundary("period_end", "2026-09-05"),
    ]
    res_short = predict_xiaomi_cycle(
        two_cycles,
        as_of=date(2026, 9, 15),
        curse_setting=cloud,
    )
    assert res_short["available"] is True
    assert res_short["cycle_days"] == 32
    assert res_short["period_days"] == 7
    assert res_short["cycle_settings"]["source"] == "xiaomi_cloud_setting"
    assert res_short["cycle_settings"]["cycle_days_source"] == "cloud_setting"
    assert res_short["cycle_settings"]["period_days_source"] == "cloud_setting"
    assert res_short["cycle_settings"]["config_matches_effective"] == {
        "cycle_days_matches_config": True,
        "period_days_matches_config": True,
    }

    # 3. >=4 starts & 3 ended periods (<4 ended per CurseManager.initInDays) -> history cycle + cloud period
    four_starts_three_ends = [
        boundary("period_start", "2026-06-08"),
        boundary("period_end", "2026-06-13"),
        boundary("period_start", "2026-07-04"),
        boundary("period_end", "2026-07-08"),
        boundary("period_start", "2026-08-01"),
        boundary("period_end", "2026-08-05"),
        boundary("period_start", "2026-09-01"),
    ]
    res_mixed = predict_xiaomi_cycle(
        four_starts_three_ends,
        as_of=date(2026, 9, 15),
        curse_setting=cloud,
    )
    assert res_mixed["cycle_days"] == 28
    assert res_mixed["period_days"] == 7
    assert res_mixed["cycle_settings"]["source"] == "mixed_history_and_cloud_setting"
    assert res_mixed["cycle_settings"]["cycle_days_source"] == "history_calc"
    assert res_mixed["cycle_settings"]["period_days_source"] == "cloud_setting"


def test_disabled_smart_prediction_toggle_is_not_reported_as_active_app_prediction():
    base_meta = {
        "source": "xiaomi_native_replay",
        "generated_day": "2026-09-10",
        "cloud_setting_available": True,
        "cloud_setting_status": "ok",
        "configured_cycle_days": 28,
        "configured_period_days": 5,
        "feature_count": 32,
    }

    # 1. algo_prediction_enabled=False -> fall back to calendar, do not present replay as active official prediction
    res_algo_off = predict_xiaomi_cycle(
        _four_cycle_rows(),
        as_of=date(2026, 9, 10),
        algo_curse_rows=_sample_algo_rows(ovu0="2026-09-14"),
        algo_curse_metadata={
            **base_meta,
            "prediction_enabled": True,
            "algo_prediction_enabled": False,
        },
    )
    assert res_algo_off["engine"] == "xiaomi_calendar_compatible"
    assert res_algo_off["is_official_algo"] is False
    assert res_algo_off["fallback_reason"] == "algo_prediction_disabled_in_app"
    assert res_algo_off["algo_curse"]["status"] == "disabled_in_app_setting"
    assert res_algo_off["algo_curse"]["active_in_app"] is False
    assert res_algo_off["cycle_settings"]["algo_prediction_enabled"] is False
    assert res_algo_off["cycle_settings"]["app_active_prediction_engine"] == "xiaomi_calendar_compatible"

    # 2. prediction_enabled=False -> fall back with app_prediction_disabled
    res_pred_off = predict_xiaomi_cycle(
        _four_cycle_rows(),
        as_of=date(2026, 9, 10),
        algo_curse_rows=_sample_algo_rows(ovu0="2026-09-14"),
        algo_curse_metadata={
            **base_meta,
            "prediction_enabled": False,
            "algo_prediction_enabled": False,
        },
    )
    assert res_pred_off["engine"] == "xiaomi_calendar_compatible"
    assert res_pred_off["is_official_algo"] is False
    assert res_pred_off["fallback_reason"] == "app_prediction_disabled"
    assert res_pred_off["cycle_settings"]["prediction_enabled"] is False
    assert res_pred_off["cycle_settings"]["app_active_prediction_engine"] == "disabled"
