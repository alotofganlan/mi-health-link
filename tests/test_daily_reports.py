from __future__ import annotations

from datetime import date, datetime
import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from mi_health_link.config import Settings, XiaomiCredentials
import mi_health_link.daily_reports as daily_reports_mod
from mi_health_link.daily_reports import (
    DAILY_KEYS,
    DAILY_KEY_WHITELISTS,
    DAILY_REPORT_LIMIT,
    DAILY_REPORT_PATH,
    DAILY_REPORT_SOURCE,
    DAILY_REPORT_TAG,
    DEFAULT_TIMEOUT_SECONDS,
    SHANGHAI,
    clear_daily_reports_cache,
    fetch_daily_reports,
    sanitize_daily_report_value,
)
from mi_health_link.xiaomi import XiaomiHealthClient, XiaomiResponse


class FakeDailyClient:
    """Synthetic in-memory Xiaomi client recording read-only daily_report calls."""

    def __init__(
        self,
        responses: dict[str, list[XiaomiResponse | Exception]] | None = None,
    ) -> None:
        self._responses: dict[str, list[XiaomiResponse | Exception]] = {
            k: list(v) for k, v in (responses or {}).items()
        }
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.closed = False

    def set_responses(self, key: str, items: list[XiaomiResponse | Exception]) -> None:
        self._responses[key] = list(items)

    def encrypted_post(self, path: str, payload: dict[str, Any]) -> XiaomiResponse:
        self.calls.append((path, dict(payload)))
        assert path == DAILY_REPORT_PATH
        key = str(payload["key"])
        queue = self._responses.get(key)
        if not queue:
            return _ok_page([])
        item = queue.pop(0) if len(queue) > 1 else queue[0]
        if isinstance(item, Exception):
            raise item
        return item

    def close(self) -> None:
        self.closed = True


@pytest.fixture(autouse=True)
def _clean_env_and_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    clear_daily_reports_cache()
    monkeypatch.delenv("MI_HEALTH_DAILY_REPORT_TIMEOUT_SECONDS", raising=False)


def _shanghai_ts(year: int, month: int, day: int, hour: int = 0, minute: int = 0, second: int = 0) -> int:
    return int(datetime(year, month, day, hour, minute, second, tzinfo=SHANGHAI).timestamp())


def _ok_page(
    data_list: list[dict[str, Any]] | None,
    *,
    has_more: bool = False,
    next_key: str = "",
) -> XiaomiResponse:
    return XiaomiResponse(
        status_code=200,
        json_data={
            "code": 0,
            "message": "ok",
            "result": {
                "data_list": data_list,
                "has_more": has_more,
                "next_key": next_key,
            },
        },
        text="",
    )


def test_daily_keys_constant_strict_eight_keys() -> None:
    assert DAILY_KEYS == (
        "sleep",
        "heart_rate",
        "spo2",
        "stress",
        "steps",
        "calories",
        "valid_stand",
        "intensity",
    )
    assert len(DAILY_KEYS) == 8
    assert len(set(DAILY_KEYS)) == 8
    assert set(DAILY_KEY_WHITELISTS.keys()) == set(DAILY_KEYS)


def test_fetch_all_eight_keys_exact_whitelists_and_nested_sanitization() -> None:
    day = date(2025, 5, 14)
    day_ts = _shanghai_ts(2025, 5, 14, 0, 0, 0)
    end_ts = _shanghai_ts(2025, 5, 14, 23, 59, 59)

    sleep_segment = {
        "avg_breath": 14,
        "avg_hr": 57,
        "avg_spo2": 97,
        "bedtime": _shanghai_ts(2025, 5, 13, 23, 30, 0),
        "sleep_deep_duration": 110,
        "deep_ratio": 25,
        "duration": 440,
        "sleep_light_duration": 220,
        "light_ratio": 50,
        "max_hr": 74,
        "max_spo2": 99,
        "min_hr": 48,
        "min_spo2": 93,
        "sleep_rem_duration": 100,
        "rem_ratio": 23,
        "timezone": 32,
        "awake_count": 1,
        "sleep_awake_duration": 10,
        "wake_up_time": _shanghai_ts(2025, 5, 14, 7, 0, 0),
        # Forbidden identifiers that must be stripped:
        "sid": "SEG_SID_SECRET",
        "did": "SEG_DID_SECRET",
        "dbKey": "SEG_DBKEY_SECRET",
        "dbTime": 1700000000,
        "source_sid_list": ["SEG_SRC_SID"],
        "user_id": "USER_SECRET",
    }

    sleep_value = {
        "sleep_score": 86,
        "total_duration": 440,
        "today_deep_ratio": 25,
        "sleep_deep_duration": 110,
        "sleep_light_duration": 220,
        "sleep_rem_duration": 100,
        "sleep_awake_duration": 10,
        "avg_hr": 57,
        "min_hr": 48,
        "max_hr": 74,
        "avg_spo2": 97,
        "min_spo2": 93,
        "max_spo2": 99,
        "sleep_stage": 2,
        "long_sleep_evaluation": 1,
        "day_sleep_evaluation": 3,
        "segment_details": [sleep_segment],
        # Non-whitelisted & identifiers:
        "sid": "VALUE_SID_SECRET",
        "source_sid_list": ["SRC_SID_1"],
        "extra_unlisted": "should_drop",
    }

    hr_value = {
        "abnormal_fib_count": 0,
        "abnormal_hr_count": 1,
        "aerobic_hr_zone_duration": 18,
        "anaerobic_hr_zone_duration": 6,
        "avg_hr": 71,
        "avg_rhr": 58,
        "extreme_hr_zone_duration": 0,
        "fat_burning_hr_zone_duration": 25,
        "latest_hr": {
            "bpm": 69,
            "time": _shanghai_ts(2025, 5, 14, 18, 30, 0),
            "dbKey": "HR_DBKEY_SECRET",
            "dbTime": _shanghai_ts(2025, 5, 14, 18, 30, 1),
            "sid": "HR_NESTED_SID_SECRET",
            "device_id": "HR_DEVICE_SECRET",
        },
        "max_hr": 146,
        "min_hr": 49,
        "warm_up_hr_zone_duration": 12,
        "sid": "HR_SID_SECRET",
        "source_sid_list": ["HR_SRC_SID"],
    }

    spo2_value = {
        "avg_spo2": 98,
        "lack_spo2_count": 0,
        "latest_spo2": {
            "spo2": 99,
            "time": _shanghai_ts(2025, 5, 14, 19, 0, 0),
            "dbKey": "SPO2_DBKEY_SECRET",
            "dbTime": _shanghai_ts(2025, 5, 14, 19, 0, 1),
            "sid": "SPO2_NESTED_SID_SECRET",
        },
        "max_spo2": 100,
        "min_spo2": 94,
        "sid": "SPO2_SID_SECRET",
    }

    stress_value = {
        "avg_stress": 34,
        "max_stress": 68,
        "min_stress": 18,
        "stress_scale": {
            "mild": 18,
            "moderate": 7,
            "relax": 75,
            "severe": 0,
            "sid": "STRESS_SCALE_SID_SECRET",
            "dbKey": "STRESS_SCALE_DBKEY",
        },
        "unknown_stress_field": 999,
    }

    steps_value = {"calories": 280, "distance": 6200, "steps": 8450, "sid": "STEPS_SID"}
    calories_value = {"calories": 410, "active_extra": 123, "sid": "CAL_SID"}
    valid_stand_value = {"count": 11, "sid": "STAND_SID"}
    intensity_value = {"duration": 38, "sid": "INTENSITY_SID"}

    def _row(val: dict[str, Any], *, as_json_str: bool) -> dict[str, Any]:
        return {
            "time": day_ts,
            "update_time": day_ts + 3600,
            "sid": "OUTER_ROW_SID_SECRET",
            "source_sid_list": ["OUTER_SRC_SID_1", "OUTER_SRC_SID_2"],
            "value": json.dumps(val) if as_json_str else val,
        }

    client = FakeDailyClient(
        {
            "sleep": [_ok_page([_row(sleep_value, as_json_str=True)])],
            "heart_rate": [_ok_page([_row(hr_value, as_json_str=True)])],
            "spo2": [_ok_page([_row(spo2_value, as_json_str=False)])],
            "stress": [_ok_page([_row(stress_value, as_json_str=True)])],
            "steps": [_ok_page([_row(steps_value, as_json_str=True)])],
            "calories": [_ok_page([_row(calories_value, as_json_str=False)])],
            "valid_stand": [_ok_page([_row(valid_stand_value, as_json_str=True)])],
            "intensity": [_ok_page([_row(intensity_value, as_json_str=True)])],
        }
    )

    result = fetch_daily_reports(DAILY_KEYS, day, day, client=client)

    assert result["source"] == DAILY_REPORT_SOURCE
    assert result["errors"] == {}
    assert list(result["days"].keys()) == ["2025-05-14"]

    day_data = result["days"]["2025-05-14"]
    assert set(day_data.keys()) == set(DAILY_KEYS)

    # Sleep: all 17 top-level fields + all 19 segment_details fields preserved
    expected_segment = {
        k: v
        for k, v in sleep_segment.items()
        if k not in {"sid", "did", "dbKey", "dbTime", "source_sid_list", "user_id"}
    }
    assert len(expected_segment) == 19
    assert day_data["sleep"]["segment_details"] == [expected_segment]
    assert set(day_data["sleep"].keys()) == DAILY_KEY_WHITELISTS["sleep"]
    assert day_data["sleep"]["sleep_score"] == 86
    assert day_data["sleep"]["today_deep_ratio"] == 25

    # Heart rate: latest_hr keeps only bpm & time
    assert set(day_data["heart_rate"].keys()) == DAILY_KEY_WHITELISTS["heart_rate"]
    assert day_data["heart_rate"]["latest_hr"] == {
        "bpm": 69,
        "time": _shanghai_ts(2025, 5, 14, 18, 30, 0),
    }

    # SpO2: latest_spo2 keeps only spo2 & time
    assert set(day_data["spo2"].keys()) == DAILY_KEY_WHITELISTS["spo2"]
    assert day_data["spo2"]["latest_spo2"] == {
        "spo2": 99,
        "time": _shanghai_ts(2025, 5, 14, 19, 0, 0),
    }

    # Stress: stress_scale keeps mild, moderate, relax, severe (including 0)
    assert set(day_data["stress"].keys()) == DAILY_KEY_WHITELISTS["stress"]
    assert day_data["stress"]["stress_scale"] == {
        "mild": 18,
        "moderate": 7,
        "relax": 75,
        "severe": 0,
    }

    # Remaining four keys
    assert day_data["steps"] == {"calories": 280, "distance": 6200, "steps": 8450}
    assert day_data["calories"] == {"calories": 410}
    assert day_data["valid_stand"] == {"count": 11}
    assert day_data["intensity"] == {"duration": 38}

    # Ensure no identifier leaked anywhere in serialized output
    serialized = json.dumps(result)
    for forbidden in (
        "SECRET",
        "source_sid_list",
        "dbKey",
        "dbTime",
        "update_time",
        "extra_unlisted",
        "active_extra",
        "unknown_stress_field",
    ):
        assert forbidden not in serialized

    # Verify exact request payload shape sent to encrypted_post
    assert len(client.calls) == 8
    for idx, key in enumerate(DAILY_KEYS):
        path, payload = client.calls[idx]
        assert path == DAILY_REPORT_PATH
        assert payload == {
            "tag": DAILY_REPORT_TAG,
            "key": key,
            "reverse": False,
            "limit": DAILY_REPORT_LIMIT,
            "next_key": "",
            "start_time": day_ts,
            "end_time": end_ts,
        }


def test_shanghai_window_bounds_and_day_bucketing() -> None:
    start_day = date(2025, 5, 14)
    end_day = date(2025, 5, 16)
    start_ts = _shanghai_ts(2025, 5, 14, 0, 0, 0)
    end_ts = _shanghai_ts(2025, 5, 16, 23, 59, 59)

    client = FakeDailyClient(
        {
            "steps": [
                _ok_page(
                    [
                        # Out of bounds before start_day (2025-05-13 23:59:59 CST)
                        {"time": start_ts - 1, "value": json.dumps({"steps": 111})},
                        # Exact start boundary (2025-05-14 00:00:00 CST == 2025-05-13 16:00:00 UTC)
                        {"time": start_ts, "value": json.dumps({"steps": 222})},
                        # Exact end boundary (2025-05-16 23:59:59 CST)
                        {"time": end_ts, "value": json.dumps({"steps": 333})},
                        # Out of bounds after end_day (2025-05-17 00:00:00 CST)
                        {"time": end_ts + 1, "value": json.dumps({"steps": 444})},
                    ]
                )
            ],
            "calories": [
                _ok_page(
                    [
                        # Only middle day 2025-05-15 has calories
                        {
                            "time": _shanghai_ts(2025, 5, 15, 12, 0, 0),
                            "value": json.dumps({"calories": 500}),
                        }
                    ]
                )
            ],
            "intensity": [_ok_page([])],
        }
    )

    result = fetch_daily_reports(["steps", "calories", "intensity"], start_day, end_day, client=client)

    assert result == {
        "days": {
            "2025-05-14": {"steps": {"steps": 222}},
            "2025-05-15": {"calories": {"calories": 500}},
            "2025-05-16": {"steps": {"steps": 333}},
        },
        "errors": {},
        "source": DAILY_REPORT_SOURCE,
    }


def test_latest_valid_row_selected_per_shanghai_day() -> None:
    day = date(2025, 5, 14)
    t0 = _shanghai_ts(2025, 5, 14, 0, 0, 0)
    t1 = _shanghai_ts(2025, 5, 14, 8, 0, 0)

    client = FakeDailyClient(
        {
            "steps": [
                _ok_page(
                    [
                        # Older valid row
                        {"time": t0, "update_time": t0 + 100, "value": json.dumps({"steps": 1000})},
                        # Newer valid row -> should win
                        {"time": t0, "update_time": t0 + 500, "value": json.dumps({"steps": 4500})},
                        # Even newer but corrupt JSON -> must be ignored
                        {"time": t0, "update_time": t0 + 900, "value": "{broken-json"},
                        # Even newer but only stripped identifiers -> must be ignored
                        {"time": t0, "update_time": t0 + 1000, "value": json.dumps({"sid": "only-id"})},
                    ]
                )
            ],
            "calories": [
                _ok_page(
                    [
                        # Equal update_time -> later time wins
                        {"time": t0, "update_time": t0 + 200, "value": {"calories": 100}},
                        {"time": t1, "update_time": t0 + 200, "value": {"calories": 250}},
                    ]
                )
            ],
            "valid_stand": [
                _ok_page(
                    [
                        # Missing update_time falls back to row time
                        {"time": t1, "value": {"count": 9}},
                        {"time": t0, "value": {"count": 3}},
                    ]
                )
            ],
        }
    )

    result = fetch_daily_reports(["steps", "calories", "valid_stand"], day, day, client=client)

    assert result["errors"] == {}
    assert result["days"] == {
        "2025-05-14": {
            "steps": {"steps": 4500},
            "calories": {"calories": 250},
            "valid_stand": {"count": 9},
        }
    }


def test_pagination_has_more_and_next_key_merges_pages_and_null_empty_window() -> None:
    d1 = date(2025, 5, 12)
    d2 = date(2025, 5, 14)

    client = FakeDailyClient(
        {
            "steps": [
                _ok_page(
                    [
                        {
                            "time": _shanghai_ts(2025, 5, 12, 1, 0, 0),
                            "update_time": 100,
                            "value": json.dumps({"steps": 3000}),
                        },
                        {
                            "time": _shanghai_ts(2025, 5, 13, 1, 0, 0),
                            "update_time": 100,
                            "value": json.dumps({"steps": 4000}),
                        },
                    ],
                    has_more=True,
                    next_key="cursor_page_2",
                ),
                _ok_page(
                    [
                        # Newer update for 05-13 arriving on page 2
                        {
                            "time": _shanghai_ts(2025, 5, 13, 1, 0, 0),
                            "update_time": 200,
                            "value": json.dumps({"steps": 7500}),
                        },
                    ],
                    has_more=True,
                    next_key="cursor_page_3",
                ),
                _ok_page(
                    [
                        {
                            "time": _shanghai_ts(2025, 5, 14, 1, 0, 0),
                            "update_time": 150,
                            "value": json.dumps({"steps": 9000}),
                        },
                    ],
                    has_more=False,
                    next_key="",
                ),
            ],
            # Real Xiaomi empty window: data_list is null with has_more=False, next_key=""
            "intensity": [_ok_page(None, has_more=False, next_key="")],
        }
    )

    result = fetch_daily_reports(["steps", "intensity"], d1, d2, client=client)

    assert result["errors"] == {}
    assert result["days"] == {
        "2025-05-12": {"steps": {"steps": 3000}},
        "2025-05-13": {"steps": {"steps": 7500}},
        "2025-05-14": {"steps": {"steps": 9000}},
    }
    step_calls = [payload["next_key"] for _p, payload in client.calls if payload["key"] == "steps"]
    assert step_calls == ["", "cursor_page_2", "cursor_page_3"]


def test_pagination_infinite_loop_guards() -> None:
    day = date(2025, 5, 14)
    ts = _shanghai_ts(2025, 5, 14, 8, 0, 0)

    # Case 1: has_more=True with empty next_key
    c_empty_cursor = FakeDailyClient(
        {"steps": [_ok_page([{"time": ts, "value": {"steps": 10}}], has_more=True, next_key="")]}
    )
    r1 = fetch_daily_reports(["steps"], day, day, client=c_empty_cursor)
    assert r1 == {"days": {}, "errors": {"steps": "pagination_loop"}, "source": DAILY_REPORT_SOURCE}
    assert len(c_empty_cursor.calls) == 1

    # Case 2: Repeated next_key cursor loop
    c_repeat = FakeDailyClient(
        {
            "steps": [
                _ok_page([{"time": ts, "value": {"steps": 10}}], has_more=True, next_key="same_cur"),
                _ok_page([{"time": ts, "value": {"steps": 20}}], has_more=True, next_key="same_cur"),
            ]
        }
    )
    r2 = fetch_daily_reports(["steps"], day, day, client=c_repeat)
    assert r2 == {"days": {}, "errors": {"steps": "pagination_loop"}, "source": DAILY_REPORT_SOURCE}
    assert len(c_repeat.calls) == 2

    # Case 3: Exceeds max_pages with distinct cursors
    c_limit = FakeDailyClient(
        {
            "steps": [
                _ok_page([{"time": ts, "value": {"steps": 1}}], has_more=True, next_key="c1"),
                _ok_page([{"time": ts, "value": {"steps": 2}}], has_more=True, next_key="c2"),
                _ok_page([{"time": ts, "value": {"steps": 3}}], has_more=True, next_key="c3"),
                _ok_page([{"time": ts, "value": {"steps": 4}}], has_more=False, next_key=""),
            ]
        }
    )
    r3 = fetch_daily_reports(["steps"], day, day, client=c_limit, max_pages=3)
    assert r3 == {
        "days": {},
        "errors": {"steps": "pagination_limit_exceeded"},
        "source": DAILY_REPORT_SOURCE,
    }
    assert len(c_limit.calls) == 3


def test_partial_failure_isolation_and_dedup_and_unsupported_keys() -> None:
    day = date(2025, 5, 14)
    ts = _shanghai_ts(2025, 5, 14, 9, 0, 0)

    client = FakeDailyClient(
        {
            "sleep": [_ok_page([{"time": ts, "value": json.dumps({"sleep_score": 82})}])],
            "heart_rate": [httpx.ReadTimeout("timeout secret_token=ABC")],
            "spo2": [XiaomiResponse(status_code=401, json_data=None, text="unauthorized")],
            "stress": [XiaomiResponse(status_code=200, json_data={"code": 500, "message": "err"}, text="")],
            "steps": [_ok_page([{"time": ts, "value": json.dumps({"steps": 5123})}])],
        }
    )

    result = fetch_daily_reports(
        ["sleep", "heart_rate", "spo2", "stress", "steps", "steps", "unknown_metric"],
        day,
        day,
        client=client,
    )

    assert result == {
        "days": {
            "2025-05-14": {
                "sleep": {"sleep_score": 82},
                "steps": {"steps": 5123},
            }
        },
        "errors": {
            "unknown_metric": "unsupported_key",
            "heart_rate": "request_timeout",
            "spo2": "auth_failed",
            "stress": "request_failed",
        },
        "source": DAILY_REPORT_SOURCE,
    }
    # steps was deduplicated, unknown_metric never hit the client
    called_keys = [payload["key"] for _p, payload in client.calls]
    assert called_keys == ["sleep", "heart_rate", "spo2", "stress", "steps"]


def test_in_memory_cache_ttl_subset_hit_mutation_isolation_and_no_failure_cache() -> None:
    now = [1000.0]
    d1 = date(2025, 5, 13)
    d2 = date(2025, 5, 14)
    ts2 = _shanghai_ts(2025, 5, 14, 6, 0, 0)

    client = FakeDailyClient(
        {
            "sleep": [
                _ok_page(
                    [
                        {
                            "time": ts2,
                            "value": json.dumps(
                                {
                                    "sleep_score": 88,
                                    "segment_details": [{"duration": 420, "avg_hr": 56}],
                                }
                            ),
                        }
                    ]
                )
            ],
            "steps": [httpx.ReadTimeout("transient timeout")],
            "calories": [_ok_page([{"time": ts2, "value": {"calories": 320}}])],
        }
    )

    # First call: sleep succeeds (cached for 05-13 and 05-14), steps fails (NOT cached)
    first = fetch_daily_reports(
        ["sleep", "steps"],
        d1,
        d2,
        client=client,
        cache_ttl_seconds=120.0,
        clock=lambda: now[0],
    )
    assert first["days"] == {
        "2025-05-14": {
            "sleep": {"sleep_score": 88, "segment_details": [{"duration": 420, "avg_hr": 56}]}
        }
    }
    assert first["errors"] == {"steps": "request_timeout"}
    assert len(client.calls) == 2

    # Mutate caller's returned dict to verify cache isolation
    first["days"]["2025-05-14"]["sleep"]["sleep_score"] = 1
    first["days"]["2025-05-14"]["sleep"]["segment_details"][0]["duration"] = 1

    # Subset day query within TTL -> 0 network calls for sleep, uncorrupted data
    second = fetch_daily_reports(
        ["sleep"],
        d2,
        d2,
        client=client,
        cache_ttl_seconds=120.0,
        clock=lambda: now[0] + 10.0,
    )
    assert second["days"]["2025-05-14"]["sleep"] == {
        "sleep_score": 88,
        "segment_details": [{"duration": 420, "avg_hr": 56}],
    }
    assert len(client.calls) == 2

    # Now steps recovers; querying [sleep, steps, calories] should only call steps & calories
    client.set_responses("steps", [_ok_page([{"time": ts2, "value": {"steps": 6000}}])])
    third = fetch_daily_reports(
        ["sleep", "steps", "calories"],
        d1,
        d2,
        client=client,
        cache_ttl_seconds=120.0,
        clock=lambda: now[0] + 20.0,
    )
    assert third["errors"] == {}
    assert third["days"]["2025-05-14"]["steps"] == {"steps": 6000}
    assert third["days"]["2025-05-14"]["calories"] == {"calories": 320}
    assert len(client.calls) == 4  # +2 calls (steps, calories); sleep was a cache hit

    # Advance past TTL -> sleep refreshes from client
    now[0] += 121.0
    client.set_responses("sleep", [_ok_page([{"time": ts2, "value": {"sleep_score": 91}}])])
    fourth = fetch_daily_reports(
        ["sleep"],
        d2,
        d2,
        client=client,
        cache_ttl_seconds=120.0,
        clock=lambda: now[0],
    )
    assert fourth["days"]["2025-05-14"]["sleep"] == {"sleep_score": 91}
    assert len(client.calls) == 5


def test_connection_reuse_close_and_short_timeout_scoping(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    day = date(2025, 5, 14)
    ts = _shanghai_ts(2025, 5, 14, 10, 0, 0)

    # Part 1: default path (client=None) reuses one XiaomiHealthClient across keys and closes it
    created_clients: list[FakeDailyClient] = []

    fake_settings = Settings(
        supabase_url=None,
        supabase_service_role_key=None,
        credentials_file=Path("/synthetic/creds.json"),
        region="cn",
        user_agent="test-agent",
    )
    fake_creds = XiaomiCredentials(
        user_id="10001",
        c_user_id=None,
        service_token="synthetic-token",
        ssecurity="AAAAAAAAAAAAAAAAAAAAAA==",
        region="cn",
    )

    def _fake_client_ctor(settings: Settings, credentials: XiaomiCredentials, **kwargs: Any) -> FakeDailyClient:
        assert settings == fake_settings
        assert credentials == fake_creds
        instance = FakeDailyClient(
            {
                "steps": [_ok_page([{"time": ts, "value": {"steps": 7000}}])],
                "calories": [_ok_page([{"time": ts, "value": {"calories": 350}}])],
                "intensity": [RuntimeError("boom secret")],
            }
        )
        created_clients.append(instance)
        return instance

    monkeypatch.setattr(daily_reports_mod, "load_settings", lambda: fake_settings)
    monkeypatch.setattr(daily_reports_mod, "load_credentials", lambda _path, _region: fake_creds)
    monkeypatch.setattr(daily_reports_mod, "XiaomiHealthClient", _fake_client_ctor)

    res = fetch_daily_reports(["steps", "calories", "intensity"], day, day, use_cache=False)
    assert len(created_clients) == 1
    assert created_clients[0].closed is True
    assert len(created_clients[0].calls) == 3
    assert res["days"]["2025-05-14"] == {
        "steps": {"steps": 7000},
        "calories": {"calories": 350},
    }
    assert res["errors"] == {"intensity": "request_failed"}

    # Part 1b: default-path cache hit avoids loading credentials or creating a new client
    now = [2000.0]
    first_cached = fetch_daily_reports(
        ["steps", "calories"],
        day,
        day,
        use_cache=True,
        cache_ttl_seconds=60.0,
        clock=lambda: now[0],
    )
    assert len(created_clients) == 2
    assert created_clients[1].closed is True
    assert first_cached["days"]["2025-05-14"] == {
        "steps": {"steps": 7000},
        "calories": {"calories": 350},
    }

    monkeypatch.setattr(
        daily_reports_mod,
        "load_credentials",
        lambda _path, _region: (_ for _ in ()).throw(AssertionError("cache hit must not load credentials")),
    )
    second_cached = fetch_daily_reports(
        ["steps"],
        day,
        day,
        use_cache=True,
        cache_ttl_seconds=60.0,
        clock=lambda: now[0] + 5.0,
    )
    assert len(created_clients) == 2
    assert second_cached["days"]["2025-05-14"] == {"steps": {"steps": 7000}}

    # Part 2: real XiaomiHealthClient with MockTransport enforces short timeout & restores original
    observed_timeouts: list[httpx.Timeout] = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == DAILY_REPORT_PATH
        observed_timeouts.append(real_client.client.timeout)
        return httpx.Response(
            200,
            json={
                "code": 0,
                "result": {
                    "data_list": [{"time": ts, "value": json.dumps({"count": 10})}],
                    "has_more": False,
                    "next_key": "",
                },
            },
        )

    with XiaomiHealthClient(
        fake_settings,
        fake_creds,
        transport=httpx.MockTransport(handler),
        retry_progress=lambda _msg: None,
    ) as real_client:
        original_timeout = real_client.client.timeout
        res2 = fetch_daily_reports(
            ["valid_stand"],
            day,
            day,
            client=real_client,
            timeout=2.5,
            use_cache=False,
        )
        assert real_client.client.timeout == original_timeout

    assert res2["days"] == {"2025-05-14": {"valid_stand": {"count": 10}}}
    assert res2["errors"] == {}
    assert observed_timeouts == [httpx.Timeout(2.5)]
    assert DEFAULT_TIMEOUT_SECONDS <= 10.0


def test_never_leaks_secrets_and_validates_inputs(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    day = date(2025, 5, 14)
    secrets = [
        "SECRET_SERVICE_TOKEN_XYZ",
        "SECRET_SSECURITY_ABC",
        "super-secret-credentials.json",
        "Real Person Name",
    ]

    # Case 1: Exception containing secrets
    c1 = FakeDailyClient(
        {"sleep": [RuntimeError("Real Person Name token=SECRET_SERVICE_TOKEN_XYZ")]}
    )
    r1 = fetch_daily_reports(["sleep"], day, day, client=c1, use_cache=False)
    assert r1 == {"days": {}, "errors": {"sleep": "request_failed"}, "source": DAILY_REPORT_SOURCE}

    # Case 2: Non-200 HTTP response containing sensitive text
    c2 = FakeDailyClient(
        {
            "sleep": [
                XiaomiResponse(
                    status_code=500,
                    json_data={"code": 500, "message": "SECRET_SSECURITY_ABC"},
                    text="SECRET_SSECURITY_ABC",
                )
            ]
        }
    )
    r2 = fetch_daily_reports(["sleep"], day, day, client=c2, use_cache=False)
    assert r2 == {"days": {}, "errors": {"sleep": "request_failed"}, "source": DAILY_REPORT_SOURCE}

    # Case 3: Missing credentials file never leaks file path
    monkeypatch.setenv("XIAOMI_CREDENTIALS_FILE", "/synthetic/super-secret-credentials.json")
    r3 = fetch_daily_reports(["sleep", "steps"], day, day, use_cache=False)
    assert r3 == {
        "days": {},
        "errors": {
            "sleep": "credentials_unavailable",
            "steps": "credentials_unavailable",
        },
        "source": DAILY_REPORT_SOURCE,
    }

    # Case 4: Empty keys list returns cleanly with no network or credentials access
    r4 = fetch_daily_reports([], day, day)
    assert r4 == {"days": {}, "errors": {}, "source": DAILY_REPORT_SOURCE}

    # Case 5: Invalid date range and bare string keys raise cleanly
    with pytest.raises(ValueError, match="end_day"):
        fetch_daily_reports(["sleep"], date(2025, 5, 15), date(2025, 5, 14), client=c1)
    with pytest.raises(TypeError, match="sequence"):
        fetch_daily_reports("sleep", day, day, client=c1)  # type: ignore[arg-type]

    # Case 6: sanitize_daily_report_value handles nested edge cases safely
    assert sanitize_daily_report_value("heart_rate", {"latest_hr": {"dbKey": "x", "sid": "y"}}) is None
    assert sanitize_daily_report_value("spo2", {"latest_spo2": {"spo2": 97, "time": 123, "sid": "y"}}) == {
        "latest_spo2": {"spo2": 97, "time": 123}
    }
    assert sanitize_daily_report_value("sleep", {"segment_details": [{"sid": "only-id"}]}) is None

    captured = capsys.readouterr()
    combined = json.dumps([r1, r2, r3, r4]) + captured.out + captured.err
    for token in secrets:
        assert token not in combined
