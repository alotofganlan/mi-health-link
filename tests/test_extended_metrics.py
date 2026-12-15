from __future__ import annotations

import json
from typing import Any

import httpx
import pytest

from mi_health_link.health_records import normalize_data_item
from mi_health_link.mcp_health_data import METRIC_SOURCES
from mi_health_link.mcp_server import SUPPORTED_METRICS
from mi_health_link.metric_mapping import map_health_value
from mi_health_link.supabase_store import GENERIC_NORMALIZED_KEYS, SupabaseStore
from mi_health_link.sync_store import DirectSupabaseStore, VERIFIED_BOOTSTRAP_KEYS

TWELVE_NORMAL_KEYS = (
    "high_heart_rate",
    "low_heart_rate",
    "dynamic",
    "body_momentum",
    "watch_daytime_sleep",
    "light_sensitivity_value",
    "single_heart_rate",
    "single_spo2",
    "single_stress",
    "watch_night_sleep",
    "max_heart_rate",
    "min_heart_rate",
)

FIVE_SPECIAL_KEYS = (
    "sleep_animal",
    "sleep_diary",
    "sleep_wake_circle",
    "mc_ecg",
    "mc_blood_pressure",
)


def _store(handler: Any) -> DirectSupabaseStore:
    return DirectSupabaseStore(
        "https://example.supabase.co",
        "sb_secret_test",
        httpx.MockTransport(handler),
    )


def test_all_17_extended_keys_registered_in_generic_store_and_mcp() -> None:
    for key in (*TWELVE_NORMAL_KEYS, *FIVE_SPECIAL_KEYS):
        assert key in GENERIC_NORMALIZED_KEYS
        assert key in METRIC_SOURCES
        assert METRIC_SOURCES[key].table == "health_records"
        assert METRIC_SOURCES[key].key_filter is True
        assert key in SUPPORTED_METRICS


def test_only_default_normal_keys_added_to_verified_bootstrap_keys() -> None:
    opt_in_keys = {"body_momentum", "light_sensitivity_value"}
    for key in TWELVE_NORMAL_KEYS:
        if key in opt_in_keys:
            assert key not in VERIFIED_BOOTSTRAP_KEYS
        else:
            assert key in VERIFIED_BOOTSTRAP_KEYS
    for key in FIVE_SPECIAL_KEYS:
        assert key not in VERIFIED_BOOTSTRAP_KEYS
    assert "blood_sugar" not in VERIFIED_BOOTSTRAP_KEYS


def test_metric_mapping_12_normal_keys_semantics_and_raw_preservation() -> None:
    high_hr = map_health_value(
        "high_heart_rate",
        {
            "start_time": 1700000000,
            "end_time": 1700000600,
            "threshold": 120,
            "items": [{"time": 1700000100, "value": 132, "extra": 1}],
            "future": "keep",
        },
    )
    assert high_hr["start_time"] == 1700000000
    assert high_hr["end_time"] == 1700000600
    assert high_hr["threshold_bpm"] == 120
    assert high_hr["samples"] == [
        {"time": 1700000100, "bpm": 132, "raw_sample": {"time": 1700000100, "value": 132, "extra": 1}}
    ]
    assert high_hr["unmapped"] == {"future": "keep"}

    low_hr = map_health_value(
        "low_heart_rate",
        {"start_time": 1700001000, "end_time": 1700001600, "threshold": 50, "items": [{"time": 1700001200, "value": 45}]},
    )
    assert low_hr["threshold_bpm"] == 50
    assert low_hr["samples"][0]["bpm"] == 45

    dynamic = map_health_value(
        "dynamic",
        {"start_time": 1700000000, "end_time": 1700000900, "steps": 600, "distance": 420, "calories": 25, "type": 2},
    )
    assert dynamic == {
        "start_time": 1700000000,
        "end_time": 1700000900,
        "steps": 600,
        "distance": 420,
        "calories": 25,
        "activity_type_code": 2,
        "unmapped": {},
    }

    momentum = map_health_value("body_momentum", {"time": 1700000000, "body_momentum": 42})
    assert momentum == {"measurement_time": 1700000000, "body_momentum": 42, "unmapped": {}}

    light = map_health_value("light_sensitivity_value", {"time": 1700000000, "light_sensitivity_value": 180})
    assert light == {"measurement_time": 1700000000, "light_sensitivity_value": 180, "unmapped": {}}

    assert map_health_value("single_heart_rate", {"time": 1700000000, "bpm": 74}) == {
        "measurement_time": 1700000000,
        "heart_rate_bpm": 74,
        "unmapped": {},
    }
    assert map_health_value("single_spo2", {"time": 1700000000, "spo2": 98}) == {
        "measurement_time": 1700000000,
        "spo2_percent": 98,
        "unmapped": {},
    }
    assert map_health_value("single_stress", {"time": 1700000000, "stress": 37}) == {
        "measurement_time": 1700000000,
        "stress": 37,
        "unmapped": {},
    }

    for extreme_key in ("max_heart_rate", "min_heart_rate"):
        mapped = map_health_value(
            extreme_key,
            {"bpm": 148, "date_time": 1700000000, "time": 1700012345, "timezone": 32},
        )
        assert mapped == {
            "measurement_time": 1700012345,
            "date_time": 1700000000,
            "heart_rate_bpm": 148,
            "timezone": 32,
            "unmapped": {},
        }

    night = map_health_value(
        "watch_night_sleep",
        {
            "date_time": 1700000000,
            "bedtime": 1699990000,
            "wake_up_time": 1700015200,
            "duration": 410,
            "sleep_deep_duration": 100,
            "sleep_light_duration": 220,
            "sleep_rem_duration": 90,
            "sleep_awake_duration": 10,
            "total_score": 88,
            "friendly_score": 91,
            "timezone": 32,
            "items": [{"start_time": 1699990000, "end_time": 1699996000, "state": 2, "seg_end": False}],
        },
    )
    assert night["duration_minutes"] == 410
    assert night["deep_sleep_minutes"] == 100
    assert night["light_sleep_minutes"] == 220
    assert night["rem_sleep_minutes"] == 90
    assert night["awake_minutes"] == 10
    assert night["total_score"] == 88
    assert night["friendly_score"] == 91
    assert night["timezone"] == 32
    assert night["segments"][0]["state"] == "deep"
    assert night["segments"][0]["raw_segment"]["seg_end"] is False
    assert night["unmapped"] == {}

    nap = map_health_value(
        "watch_daytime_sleep",
        {
            "date_time": 1700000000,
            "duration": 30,
            "timezone": 32,
            "items": [{"start_time": 1700040000, "end_time": 1700041800, "state": 3, "seg_end": True}],
        },
    )
    assert nap["duration_minutes"] == 30
    assert nap["timezone"] == 32
    assert nap["segments"][0]["state"] == "light"
    assert nap["segments"][0]["raw_segment"]["seg_end"] is True
    assert nap["unmapped"] == {}


@pytest.mark.parametrize(
    ("key", "raw_value"),
    [
        ("high_heart_rate", {"start_time": 1700000000, "end_time": 1700000600, "threshold": 120, "items": [{"time": 1700000100, "value": 125}]}),
        ("low_heart_rate", {"start_time": 1700000000, "end_time": 1700000600, "threshold": 50, "items": [{"time": 1700000100, "value": 46}]}),
        ("dynamic", {"start_time": 1700000000, "end_time": 1700000600, "steps": 300, "distance": 200, "calories": 12, "type": 1}),
        ("body_momentum", {"time": 1700000000, "body_momentum": 15}),
        ("watch_daytime_sleep", {"date_time": 1700000000, "duration": 25, "timezone": 32, "items": []}),
        ("light_sensitivity_value", {"time": 1700000000, "light_sensitivity_value": 240}),
        ("single_heart_rate", {"time": 1700000000, "bpm": 72}),
        ("single_spo2", {"time": 1700000000, "spo2": 99}),
        ("single_stress", {"time": 1700000000, "stress": 28}),
        ("watch_night_sleep", {"date_time": 1700000000, "bedtime": 1699990000, "wake_up_time": 1700015000, "duration": 400, "sleep_deep_duration": 100, "sleep_light_duration": 200, "sleep_rem_duration": 100, "sleep_awake_duration": 15, "total_score": 84, "friendly_score": 86, "timezone": 32, "items": []}),
        ("max_heart_rate", {"bpm": 140, "date_time": 1700000000, "time": 1700005000, "timezone": 32}),
        ("min_heart_rate", {"bpm": 52, "date_time": 1700000000, "time": 1700001000, "timezone": 32}),
    ],
)
def test_12_normal_metrics_map_cleanly_to_health_records_schema(
    key: str,
    raw_value: dict[str, Any],
) -> None:
    store = DirectSupabaseStore("https://example.supabase.co", "sb_secret_test")
    record = normalize_data_item(
        {
            "key": key,
            "sid": "watch-test",
            "time": 1700000000,
            "update_time": 1700000500,
            "value": json.dumps(raw_value),
        }
    )
    assert record is not None
    write = store._write_for_record(record)
    assert write is not None
    table, on_conflict, body = write
    assert table == "health_records"
    assert on_conflict == "source,key,source_record_id"
    assert body["source"] == "xiaomi"
    assert body["key"] == key
    assert body["source_record_id"] == f"watch-test:{key}:1700000000"
    assert body["measured_at"].endswith("+00:00")
    assert body["value"] == raw_value
    assert isinstance(body["metrics"], dict)
    assert body["zone_offset"] is None


@pytest.mark.parametrize("special_key", FIVE_SPECIAL_KEYS)
def test_5_special_metrics_write_compatibility_for_independent_fetchers(special_key: str) -> None:
    store = SupabaseStore("https://example.supabase.co", "sb_secret_test")

    # Supports explicit source_record_id, ISO measured_at, and millisecond timestamps
    record = {
        "key": special_key,
        "source_record_id": f"special:{special_key}:2026-09-15",
        "measured_at": "2026-09-15T08:00:00+08:00",
        "source_updated_at": "2026-09-15T08:05:00+08:00",
        "zone_offset": "28800",
        "value": {"raw_flag": True},
        "metrics": {"kind": special_key},
    }
    write = store._write_for_record(record)
    assert write is not None
    table, on_conflict, body = write
    assert table == "health_records"
    assert on_conflict == "source,key,source_record_id"
    assert body["key"] == special_key
    assert body["source_record_id"] == f"special:{special_key}:2026-09-15"
    assert body["measured_at"] == "2026-09-15T00:00:00+00:00"
    assert body["source_updated_at"] == "2026-09-15T00:05:00+00:00"
    assert body["zone_offset"] == 28800
    assert body["value"] == {"raw_flag": True}

    # Also handles millisecond epoch timestamps cleanly
    ms_write = store._write_for_record(
        {
            "key": special_key,
            "sid": "dev-1",
            "time": 1700000000000,
            "value": {"ok": 1},
            "metrics": {},
        }
    )
    assert ms_write is not None
    assert ms_write[2]["measured_at"].startswith("2023-11-14T22:13:20")


def test_upsert_normalized_records_deduplicates_conflicting_rows_in_same_batch() -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(201, json=[])

    records = [
        normalize_data_item(
            {
                "key": "single_heart_rate",
                "sid": "watch-1",
                "time": 1700000000,
                "update_time": 1700000200,
                "value": json.dumps({"time": 1700000000, "bpm": 75}),
            }
        ),
        # Older update for exact same (source, key, source_record_id) in same batch
        normalize_data_item(
            {
                "key": "single_heart_rate",
                "sid": "watch-1",
                "time": 1700000000,
                "update_time": 1700000100,
                "value": json.dumps({"time": 1700000000, "bpm": 70}),
            }
        ),
        normalize_data_item(
            {
                "key": "single_heart_rate",
                "sid": "watch-1",
                "time": 1700000060,
                "update_time": 1700000300,
                "value": json.dumps({"time": 1700000060, "bpm": 78}),
            }
        ),
    ]

    handled = _store(handler).upsert_normalized_records([r for r in records if r is not None])
    assert handled == 2
    assert len(requests) == 1
    body = json.loads(requests[0].content)
    assert len(body) == 2
    assert [row["metrics"]["heart_rate_bpm"] for row in body] == [75, 78]
