from __future__ import annotations

from mi_health_link.mcp_bundle import HealthBundleService


class FakeReader:
    def __init__(self) -> None:
        self.query_calls: list[tuple[str, str, str]] = []
        self.coverage_calls: list[tuple[str, str, str]] = []
        self.generation = 0

    def query_all(self, metric: str, *, start_at: str, end_at: str):
        self.query_calls.append((metric, start_at, end_at))
        if metric == "heart_rate":
            values = [60, 80] if self.generation == 0 else [62, 78, 70]
            return {
                "metric": metric,
                "count": len(values),
                "records": [
                    {"measured_at": f"2026-08-22T10:0{i}:00+08:00", "bpm": value}
                    for i, value in enumerate(values)
                ],
            }
        return {
            "metric": metric,
            "count": 1,
            "records": [{"measured_at": "2026-08-22T10:00:00+08:00", "percent": 99}],
        }

    def coverage(self, metric: str, *, start_at: str, end_at: str):
        self.coverage_calls.append((metric, start_at, end_at))
        if self.generation == 0 and metric == "heart_rate":
            latest = "2026-08-22T10:01:00+08:00"
        else:
            latest = end_at
        return {
            "metric": metric,
            "count": 2,
            "first_at": "2026-08-22T10:00:00+08:00",
            "latest_at": latest,
        }

    def source_check(self, metric: str):
        if self.generation == 0 and metric == "heart_rate":
            return None
        return {
            "source_checked_at": "2026-08-22T10:30:00+08:00",
            "source_check_status": "success",
        }


class SyncOnce:
    def __init__(self, reader: FakeReader) -> None:
        self.reader = reader
        self.calls = 0

    def __call__(self):
        self.calls += 1
        self.reader.generation += 1
        return {"status": "completed"}


def _queries():
    return [
        {
            "metric": "heart_rate",
            "start_at": "2026-08-22T00:00:00+08:00",
            "end_at": "2026-08-22T10:30:00+08:00",
            "mode": "summary",
        },
        {
            "metric": "spo2",
            "start_at": "2026-08-22T00:00:00+08:00",
            "end_at": "2026-08-22T10:30:00+08:00",
            "mode": "series",
        },
    ]


def test_never_reads_multiple_metrics_without_syncing() -> None:
    reader = FakeReader()
    sync = SyncOnce(reader)
    service = HealthBundleService(reader=reader, sync_runner=sync)

    result = service.get_bundle(_queries(), sync_policy="never")

    assert sync.calls == 0
    assert result["sync"]["performed"] is False
    assert [item["metric"] for item in result["results"]] == ["heart_rate", "spo2"]
    heart = result["results"][0]
    assert heart["summary"]["min"] == 60
    assert heart["summary"]["max"] == 80
    assert heart["summary"]["avg"] == 70
    assert "records" not in heart
    assert len(result["results"][1]["records"]) == 1


def test_if_needed_syncs_once_then_rereads_all_selected_metrics() -> None:
    reader = FakeReader()
    sync = SyncOnce(reader)
    service = HealthBundleService(reader=reader, sync_runner=sync)

    result = service.get_bundle(_queries(), sync_policy="if_needed")

    assert sync.calls == 1
    assert result["sync"]["performed"] is True
    assert result["sync"]["reason"] == "coverage"
    assert len(reader.query_calls) == 4
    heart = result["results"][0]
    assert heart["summary"]["latest"] == 70
    assert heart["coverage"]["status"] == "complete"


def test_always_syncs_once_even_when_coverage_is_complete() -> None:
    reader = FakeReader()
    reader.generation = 1
    sync = SyncOnce(reader)
    service = HealthBundleService(reader=reader, sync_runner=sync)

    result = service.get_bundle(_queries(), sync_policy="always")

    assert sync.calls == 1
    assert result["sync"]["performed"] is True
    assert result["sync"]["reason"] == "always"


def test_invalid_sync_policy_is_rejected() -> None:
    service = HealthBundleService(reader=FakeReader(), sync_runner=lambda: {})
    try:
        service.get_bundle(_queries(), sync_policy="sometimes")
    except ValueError as exc:
        assert "sync_policy" in str(exc)
    else:
        raise AssertionError("expected ValueError")


def test_steps_summary_prefers_watch_when_same_minute_exists() -> None:
    records = [
        {"measured_at": "2026-08-24T09:21:00+08:00", "sid": "hlth.gen_phone", "metrics": {"steps": 77, "distance": 46, "calories": 3.08}},
        {"measured_at": "2026-08-24T09:21:00+08:00", "sid": "1234567890", "metrics": {"steps": 81, "distance": 44, "calories": 2}},
        {"measured_at": "2026-08-24T10:42:00+08:00", "sid": "hlth.gen_phone", "metrics": {"steps": 21, "distance": 12, "calories": 0.84}},
    ]
    summary = HealthBundleService._summary("steps", records)
    assert summary["steps"] == 102
    assert summary["distance_m"] == 56
    assert summary["source_resolution"]["duplicates_removed"] == 1
    assert summary["source_resolution"]["policy"] == "watch_over_phone_same_timestamp"


def test_stress_summary_reads_numeric_value_from_metrics() -> None:
    records = [
        {"measured_at": "2026-08-24T15:20:00+08:00", "metrics": {"stress": 35}},
        {"measured_at": "2026-08-24T15:30:00+08:00", "metrics": {"stress": 34}},
        {"measured_at": "2026-08-24T15:40:00+08:00", "metrics": {"stress": 26}},
    ]
    summary = HealthBundleService._summary("stress", records)
    assert summary["latest"] == 26
    assert summary["min"] == 26
    assert summary["max"] == 35
    assert summary["avg"] == 95 / 3


def test_sleep_summary_collapses_incomplete_versions_and_totals_sessions() -> None:
    records = [
        {
            "start_at": "2026-08-23T16:34:00+00:00",
            "end_at": "2026-08-23T18:40:00+00:00",
            "raw": {"metrics": {"total_sleep_seconds": 126, "is_incomplete": True}},
        },
        {
            "start_at": "2026-08-23T16:34:00+00:00",
            "end_at": "2026-08-23T22:46:00+00:00",
            "avg_hr": 64,
            "avg_spo2": 98,
            "raw": {"metrics": {"total_sleep_seconds": 366, "deep_sleep_seconds": 140, "light_sleep_seconds": 119, "rem_sleep_seconds": 107, "is_incomplete": False}},
        },
        {
            "start_at": "2026-08-23T07:41:00+00:00",
            "end_at": "2026-08-23T08:15:00+00:00",
            "raw": {"metrics": {"total_sleep_seconds": 34, "is_incomplete": False}},
        },
    ]
    summary = HealthBundleService._summary("sleep", records)
    assert summary["session_count"] == 2
    assert summary["total_sleep_minutes"] == 400
    assert summary["incomplete_session_count"] == 0
    assert summary["latest_session"]["avg_hr"] == 64


def test_temperature_trend_summary_exposes_baseline_and_delta_statistics() -> None:
    records = [
        {"measured_at": "2026-08-20T00:02:34+00:00", "metrics": {"baseline_c": 35.5, "base_temperature_c": 35.8, "temperature_delta_c": 0.3, "status_code": 0}},
        {"measured_at": "2026-08-20T23:03:34+00:00", "metrics": {"baseline_c": 35.6, "base_temperature_c": 36.0, "temperature_delta_c": 0.4, "status_code": 0}},
        {"measured_at": "2026-08-23T23:01:42+00:00", "metrics": {"baseline_c": 35.7, "base_temperature_c": 35.5, "temperature_delta_c": -0.1, "status_code": 0}},
    ]
    summary = HealthBundleService._summary("temperature_trend", records)
    assert summary["latest_baseline_c"] == 35.7
    assert summary["latest_base_temperature_c"] == 35.5
    assert summary["latest_delta_c"] == -0.1
    assert summary["delta_min_c"] == -0.1
    assert summary["delta_max_c"] == 0.4
    assert summary["status_code"] == 0


def test_single_temperature_summary_uses_skin_temperature() -> None:
    records = [
        {"measured_at": "2026-04-01T02:06:33+00:00", "metrics": {"skin_temperature_c": 36.72}},
        {"measured_at": "2026-04-02T01:57:29+00:00", "metrics": {"skin_temperature_c": 36.75}},
    ]
    summary = HealthBundleService._summary("single_temperature", records)
    assert summary["latest"] == 36.75
    assert summary["min"] == 36.72
    assert summary["max"] == 36.75
    assert summary["field"] == "skin_temperature_c"


def test_temperature_characteristic_summary_does_not_invent_semantics() -> None:
    records = [
        {"measured_at": "2026-08-23T08:21:08+00:00", "metrics": {"measurement_time": 1787473268}},
        {"measured_at": "2026-08-23T23:01:42+00:00", "metrics": {"measurement_time": 1787526102}},
    ]
    summary = HealthBundleService._summary("temperature_characteristic", records)
    assert summary["count"] == 2
    assert summary["latest_record"] == records[-1]
    assert "latest" not in summary


def test_abnormal_heartbeat_summary_reports_events_without_diagnosis() -> None:
    records = [
        {
            "measured_at": "2026-08-28T18:16:16+00:00",
            "metrics": {"start_time": 1787940976, "end_time": 1787941140},
        },
        {
            "measured_at": "2026-08-28T20:00:00+00:00",
            "metrics": {"start_time": 1787947200, "end_time": 1787947260},
        },
    ]

    summary = HealthBundleService._summary("abnormal_heart_beat", records)

    assert summary["event_count"] == 2
    assert summary["total_event_seconds"] == 224
    assert summary["latest_event"] == records[-1]
    rendered = str(summary).lower()
    assert "arrhythm" not in rendered
    assert "diagnos" not in rendered


def test_intensity_summary_names_qualifying_minutes() -> None:
    records = [
        {"measured_at": "2026-09-15T10:00:00+08:00"},
        {"measured_at": "2026-09-15T10:01:00+08:00"},
    ]

    summary = HealthBundleService._summary("intensity", records)

    assert summary["active_minutes"] == 2


def test_workout_summary_totals_daily_activity() -> None:
    records = [
        {
            "start_at": "2026-09-15T10:00:00+08:00",
            "duration_s": 1800,
            "distance_m": 3200,
            "calories_kcal": 220,
        },
        {
            "start_at": "2026-09-15T18:00:00+08:00",
            "duration_s": 900,
            "distance_m": 1000,
            "calories_kcal": 80,
        },
    ]

    summary = HealthBundleService._summary("workout", records)

    assert summary["workout_count"] == 2
    assert summary["total_duration_minutes"] == 45
    assert summary["total_distance_m"] == 4200
    assert summary["total_calories_kcal"] == 300
    assert summary["latest_workout"] == records[-1]


def test_heart_rate_alert_summaries_deduplicate_and_sanitize() -> None:
    records = [
        {
            "measured_at": "2026-09-15T10:10:00+08:00",
            "sid": "secret-watch-sid",
            "source_updated_at": "2026-09-15T10:11:00+08:00",
            "metrics": {
                "start_time": 1789437600,
                "end_time": 1789438200,
                "threshold_bpm": 120,
                "samples": [
                    {"time": 1789437600, "bpm": 125},
                    {"time": 1789438200, "bpm": 134},
                ],
            },
        },
        # Duplicate same event window should not be double-counted
        {
            "measured_at": "2026-09-15T10:10:00+08:00",
            "sid": "secret-watch-sid",
            "source_updated_at": "2026-09-15T10:12:00+08:00",
            "metrics": {
                "start_time": 1789437600,
                "end_time": 1789438200,
                "threshold_bpm": 120,
                "samples": [
                    {"time": 1789437600, "bpm": 125},
                    {"time": 1789438200, "bpm": 136},
                ],
            },
        },
    ]

    high = HealthBundleService._summary("high_heart_rate", records)
    assert high["event_count"] == 1
    assert high["raw_count"] == 2
    assert high["duplicates_removed"] == 1
    assert high["total_event_seconds"] == 600
    assert high["latest_threshold_bpm"] == 120
    assert high["peak_bpm"] == 136
    assert high["interpretation"] == "observed_events_only"
    assert "sid" not in high["latest_event"]
    assert "samples" not in high["latest_event"]["metrics"]
    assert high["latest_event"]["metrics"]["samples_count"] == 2

    low_records = [
        {
            "measured_at": "2026-09-15T03:10:00+08:00",
            "sid": "secret-watch-sid",
            "metrics": {
                "start_time": 1789412400,
                "end_time": 1789413000,
                "threshold_bpm": 50,
                "samples": [{"time": 1789412400, "bpm": 44}, {"time": 1789413000, "bpm": 46}],
            },
        }
    ]
    low = HealthBundleService._summary("low_heart_rate", low_records)
    assert low["event_count"] == 1
    assert low["lowest_bpm"] == 44
    assert low["latest_threshold_bpm"] == 50


def test_dynamic_summary_prefers_watch_and_marks_overlap() -> None:
    records = [
        {
            "measured_at": "2026-09-15T08:00:00+08:00",
            "sid": "hlth.gen_phone",
            "metrics": {
                "start_time": 1789430400,
                "end_time": 1789431000,
                "steps": 500,
                "distance": 350,
                "calories": 20,
                "activity_type_code": 1,
            },
        },
        {
            "measured_at": "2026-09-15T08:00:00+08:00",
            "sid": "watch-123",
            "metrics": {
                "start_time": 1789430400,
                "end_time": 1789431000,
                "steps": 520,
                "distance": 360,
                "calories": 22,
                "activity_type_code": 1,
            },
        },
        {
            "measured_at": "2026-09-15T09:00:00+08:00",
            "sid": "watch-123",
            "metrics": {
                "start_time": 1789434000,
                "end_time": 1789434300,
                "steps": 200,
                "distance": 140,
                "calories": 8,
                "activity_type_code": 2,
            },
        },
    ]

    summary = HealthBundleService._summary("dynamic", records)
    assert summary["segment_count"] == 2
    assert summary["raw_count"] == 3
    assert summary["steps"] == 720
    assert summary["distance"] == 500
    assert summary["calories"] == 30
    assert summary["total_duration_seconds"] == 900
    assert summary["type_counts"] == {"1": 1, "2": 1}
    assert summary["overlaps_with"] == ["steps", "calories"]
    assert summary["source_resolution"]["duplicates_removed"] == 1
    assert "sid" not in summary["latest_record"]


def test_watch_sleep_and_independent_sleep_summaries_avoid_double_counting_and_redact() -> None:
    night_records = [
        {
            "measured_at": "2026-09-15T00:00:00+08:00",
            "sid": "watch-1",
            "source_updated_at": "2026-09-15T07:00:00+08:00",
            "metrics": {
                "date_time": 1789401600,
                "bedtime": 1789401000,
                "duration_minutes": 420,
                "deep_sleep_minutes": 100,
                "light_sleep_minutes": 220,
                "rem_sleep_minutes": 100,
                "awake_minutes": 15,
                "total_score": 85,
                "friendly_score": 88,
                "segments": [{"start_time": 1, "end_time": 2, "state": "deep"}],
            },
        },
        {
            "measured_at": "2026-09-15T00:00:00+08:00",
            "sid": "watch-1",
            "source_updated_at": "2026-09-15T08:00:00+08:00",
            "metrics": {
                "date_time": 1789401600,
                "bedtime": 1789401000,
                "duration_minutes": 430,
                "deep_sleep_minutes": 105,
                "light_sleep_minutes": 225,
                "rem_sleep_minutes": 100,
                "awake_minutes": 10,
                "total_score": 87,
                "friendly_score": 90,
                "segments": [{"start_time": 1, "end_time": 2, "state": "deep"}],
            },
        },
    ]
    night = HealthBundleService._summary("watch_night_sleep", night_records)
    assert night["session_count"] == 1
    assert night["duplicates_removed"] == 1
    assert night["total_duration_minutes"] == 430
    assert night["total_deep_minutes"] == 105
    assert night["latest_total_score"] == 87
    assert night["overlaps_with_sleep"] is True
    assert "sid" not in night["latest_session"]
    assert "segments" not in night["latest_session"]["metrics"]

    nap = HealthBundleService._summary(
        "watch_daytime_sleep",
        [
            {
                "measured_at": "2026-09-15T13:30:00+08:00",
                "sid": "watch-1",
                "metrics": {"date_time": 1789401600, "duration_minutes": 35, "segments": []},
            }
        ],
    )
    assert nap["session_count"] == 1
    assert nap["total_duration_minutes"] == 35
    assert nap["overlaps_with_sleep"] is True

    diary = HealthBundleService._summary(
        "sleep_diary",
        [
            {
                "source_record_id": "diary:1",
                "measured_at": "2026-09-15T08:00:00+08:00",
                "sid": "secret-sid",
                "value": {
                    "mood": 2,
                    "note": "private personal diary note",
                    "user_id": "123456",
                },
            },
            {
                "source_record_id": "diary:1",
                "measured_at": "2026-09-15T08:00:00+08:00",
                "sid": "secret-sid",
                "value": {
                    "mood": 3,
                    "note": "private personal diary note",
                    "user_id": "123456",
                },
            },
        ],
    )
    assert diary["count"] == 1
    assert diary["duplicates_removed"] == 1
    assert diary["counts_toward_sleep_duration"] is False
    assert diary["has_notes"] is True
    rendered_diary = str(diary)
    assert "private personal diary note" not in rendered_diary
    assert "secret-sid" not in rendered_diary
    assert "123456" not in rendered_diary

    for metric in ("sleep_animal", "sleep_wake_circle"):
        indep = HealthBundleService._summary(
            metric,
            [
                {
                    "source_record_id": f"{metric}:1",
                    "measured_at": "2026-09-15T08:00:00+08:00",
                    "sid": "secret-sid",
                    "value": {"animal_type": "bear", "token": "secret-tok"},
                }
            ],
        )
        assert indep["count"] == 1
        assert indep["counts_toward_sleep_duration"] is False
        assert "secret-sid" not in str(indep)
        assert "secret-tok" not in str(indep)

    ecg = HealthBundleService._summary(
        "mc_ecg",
        [
            {
                "source_record_id": "ecg:1",
                "measured_at": "2026-09-15T09:00:00+08:00",
                "sid": "watch-1",
                "value": {
                    "avg_hr": 72,
                    "waveform": [1, 2, 3, 4],
                    "pdf_url": "https://fds.example/secret.pdf",
                    "obj_key": "secret-key",
                    "note": "sensitive note",
                },
            }
        ],
    )
    assert ecg["count"] == 1
    assert ecg["interpretation"] == "observed_records_only"
    assert "secret.pdf" not in str(ecg)
    assert "secret-key" not in str(ecg)
    assert "sensitive note" not in str(ecg)
    assert "waveform" not in ecg["latest_record"]["value"]
    assert ecg["latest_record"]["value"]["waveform_count"] == 4


def test_single_and_extreme_numeric_metric_summaries() -> None:
    for metric, field, values in (
        ("single_heart_rate", "heart_rate_bpm", [68, 76]),
        ("single_spo2", "spo2_percent", [97, 99]),
        ("single_stress", "stress", [30, 50]),
        ("body_momentum", "body_momentum", [10, 30]),
        ("light_sensitivity_value", "light_sensitivity_value", [100, 300]),
    ):
        records = [
            {
                "source_record_id": f"{metric}:{i}",
                "measured_at": f"2026-09-15T10:0{i}:00+08:00",
                "sid": "watch-1",
                "metrics": {field: val},
            }
            for i, val in enumerate(values)
        ]
        summary = HealthBundleService._summary(metric, records)
        assert summary["count"] == 2
        assert summary["field"] == field
        assert summary["latest"] == values[-1]
        assert summary["min"] == min(values)
        assert summary["max"] == max(values)
        assert summary["avg"] == sum(values) / len(values)
        assert "sid" not in summary["latest_record"]

    # Daily max/min heart rate deduplicate by date_time
    max_hr = HealthBundleService._summary(
        "max_heart_rate",
        [
            {
                "measured_at": "2026-09-15T00:00:00+08:00",
                "source_updated_at": "2026-09-15T12:00:00+08:00",
                "metrics": {"date_time": 1789401600, "heart_rate_bpm": 120},
            },
            {
                "measured_at": "2026-09-15T00:00:00+08:00",
                "source_updated_at": "2026-09-15T20:00:00+08:00",
                "metrics": {"date_time": 1789401600, "heart_rate_bpm": 135},
            },
        ],
    )
    assert max_hr["count"] == 1
    assert max_hr["duplicates_removed"] == 1
    assert max_hr["latest"] == 135
