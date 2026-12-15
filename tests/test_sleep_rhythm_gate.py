from __future__ import annotations

import json
import pytest

from mi_health_link.auto_discovery import (
    LATEST_FITNESS_PATH,
    XiaomiAuthExpiredError,
)
from mi_health_link.health_records import normalize_data_item
from mi_health_link.recent_sync import run_recent_sync
from mi_health_link.sleep_rhythm_gate import (
    PRODUCT_CONFIG_PATH,
    SOURCE_LIST_PATH,
    SleepRhythmGateDecision,
    clear_sleep_rhythm_catalog_cache,
    evaluate_sleep_rhythm_sensor_gate,
    fetch_sleep_rhythm_supported_models,
)
from mi_health_link.special_health import PROJECT_DATA_BY_TIME_PATH
from mi_health_link.xiaomi import XiaomiResponse


def _xr(payload: dict, *, status_code: int = 200) -> XiaomiResponse:
    return XiaomiResponse(
        status_code=status_code,
        json_data=payload,
        text=json.dumps(payload),
        request_id="req",
    )


class _GateFakeClient:
    def __init__(self, handler, *, base_url: str = "https://hlth.io.mi.com") -> None:
        self._handler = handler
        self.base_url = base_url
        self.calls: list[tuple[str, dict]] = []

    def encrypted_post(self, path: str, payload: dict) -> XiaomiResponse:
        self.calls.append((path, payload))
        return self._handler(path, payload)


@pytest.fixture(autouse=True)
def _reset_catalog_cache():
    clear_sleep_rhythm_catalog_cache()
    yield
    clear_sleep_rhythm_catalog_cache()


def test_gate_stops_at_precondition_1_when_no_active_sleep_plan() -> None:
    def handler(path: str, payload: dict) -> XiaomiResponse:
        if path == PROJECT_DATA_BY_TIME_PATH:
            # Expired plan from >30 days ago and disabled plan status=0
            return _xr({
                "code": 0,
                "result": {
                    "data_list": [
                        {
                            "key": "sleep_wake_circle",
                            "time": 1_700_000_000,
                            "value": json.dumps({"status": 1, "cycle_day": 15}),
                        },
                        {
                            "key": "sleep_wake_circle",
                            "time": 1_750_000_000,
                            "value": json.dumps({"status": 0, "cycle_day": 15}),
                        },
                    ]
                },
            })
        raise AssertionError(f"must not call {path} when no active sleep plan")

    client = _GateFakeClient(handler)
    decision = evaluate_sleep_rhythm_sensor_gate(
        client=client,
        start_time=1_750_000_000,
        end_time=1_750_086_400,
    )

    assert decision.eligible_keys == ()
    assert decision.reason == "no_active_sleep_plan"
    assert decision.active_plan is False
    assert decision.supported_device is False
    assert [path for path, _ in client.calls] == [PROJECT_DATA_BY_TIME_PATH]


def test_gate_stops_at_precondition_2_when_bound_device_lacks_sleep_rhythm_feature() -> None:
    def handler(path: str, payload: dict) -> XiaomiResponse:
        if path == PROJECT_DATA_BY_TIME_PATH:
            return _xr({
                "code": 0,
                "result": {
                    "data_list": [{
                        "key": "sleep_wake_circle",
                        "time": 1_750_000_000,
                        "value": json.dumps({"status": 1, "cycle_day": 15}),
                    }]
                },
            })
        if path == SOURCE_LIST_PATH:
            return _xr({
                "code": 0,
                "result": {
                    "list": [
                        {"model": "miwear.watch.o63", "sid": "111", "status": 1},
                    ]
                },
            })
        if path == PRODUCT_CONFIG_PATH:
            return _xr({
                "code": 0,
                "result": {
                    "list": [
                        {"model": "miwear.watch.o63", "feature": ["sleep_goal", "temperature"]},
                        {"model": "miwear.watch.n66tc", "feature": ["sleep_goal", "sleep_rhythm"]},
                    ]
                },
            })
        raise AssertionError(f"must not probe latest when device unsupported: {path}")

    client = _GateFakeClient(handler)
    decision = evaluate_sleep_rhythm_sensor_gate(
        client=client,
        start_time=1_750_100_000,
        end_time=1_750_186_400,
    )

    assert decision.eligible_keys == ()
    assert decision.reason == "no_supported_device"
    assert decision.active_plan is True
    assert decision.supported_device is False
    assert [path for path, _ in client.calls] == [
        PROJECT_DATA_BY_TIME_PATH,
        SOURCE_LIST_PATH,
        PRODUCT_CONFIG_PATH,
    ]


def test_gate_dynamically_recognizes_new_cloud_model_and_filters_per_key_positive_probe() -> None:
    def handler(path: str, payload: dict) -> XiaomiResponse:
        if path == PROJECT_DATA_BY_TIME_PATH:
            return _xr({
                "code": 0,
                "result": {
                    "data_list": [{
                        "key": "sleep_wake_circle",
                        "time": 1_750_000_000,
                        "value": json.dumps({"status": 1, "cycle_day": 15}),
                    }]
                },
            })
        if path == SOURCE_LIST_PATH:
            return _xr({
                "code": 0,
                "result": {
                    "list": [
                        # Brand new future model never hardcoded in repo
                        {"model": "miwear.watch.future99", "sid": "sid-supported", "status": 1},
                        {"model": "miwear.watch.o63", "sid": "sid-unsupported", "status": 1},
                    ]
                },
            })
        if path == PRODUCT_CONFIG_PATH:
            return _xr({
                "code": 0,
                "result": {
                    "list": [
                        {"model": "miwear.watch.future99", "feature": ["sleep_rhythm"]},
                        {"model": "miwear.watch.o63", "feature": ["temperature"]},
                    ]
                },
            })
        if path == LATEST_FITNESS_PATH:
            key = payload["params"][0]["key"]
            if key == "body_momentum":
                return _xr({
                    "code": 0,
                    "result": {
                        "data_list": [
                            {
                                "key": "body_momentum",
                                "sid": "sid-supported",
                                "time": 1_750_120_000,
                                "value": json.dumps({"time": 1_750_120_000, "body_momentum": 0}),
                            },
                            {
                                "key": "body_momentum",
                                "sid": "sid-supported",
                                "time": 1_750_120_060,
                                "value": json.dumps({"time": 1_750_120_060, "body_momentum": 872}),
                            },
                        ]
                    },
                })
            # light_sensitivity_value only has 0 and -1 placeholders (plus a positive from unsupported sid)
            return _xr({
                "code": 0,
                "result": {
                    "data_list": [
                        {
                            "key": "light_sensitivity_value",
                            "sid": "sid-supported",
                            "time": 1_750_120_000,
                            "value": json.dumps({"time": 1_750_120_000, "light_sensitivity_value": 0}),
                        },
                        {
                            "key": "light_sensitivity_value",
                            "sid": "sid-supported",
                            "time": 1_750_120_060,
                            "value": json.dumps({"time": 1_750_120_060, "light_sensitivity_value": -1}),
                        },
                        {
                            "key": "light_sensitivity_value",
                            "sid": "sid-unsupported",
                            "time": 1_750_120_120,
                            "value": json.dumps({"time": 1_750_120_120, "light_sensitivity_value": 100}),
                        },
                    ]
                },
            })
        raise AssertionError(f"unexpected path {path}")

    client = _GateFakeClient(handler)
    decision = evaluate_sleep_rhythm_sensor_gate(
        client=client,
        start_time=1_750_100_000,
        end_time=1_750_186_400,
    )

    assert decision.active_plan is True
    assert decision.supported_device is True
    assert decision.matched_models == ("miwear.watch.future99",)
    assert decision.eligible_keys == ("body_momentum",)
    assert decision.skipped_keys == ("light_sensitivity_value",)
    assert decision.reason == "eligible"


def test_dynamic_product_catalog_caches_until_ttl_and_auto_refreshes() -> None:
    calls = 0

    def handler(path: str, payload: dict) -> XiaomiResponse:
        nonlocal calls
        calls += 1
        models = (
            [{"model": "miwear.watch.v1", "feature": ["sleep_rhythm"]}]
            if calls == 1
            else [
                {"model": "miwear.watch.v1", "feature": ["sleep_rhythm"]},
                {"model": "miwear.watch.v2", "feature": ["sleep_rhythm"]},
            ]
        )
        return _xr({"code": 0, "result": {"list": models}})

    client = _GateFakeClient(handler)
    first = fetch_sleep_rhythm_supported_models(client, now_monotonic=100.0, cache_ttl_seconds=60.0)
    second = fetch_sleep_rhythm_supported_models(client, now_monotonic=150.0, cache_ttl_seconds=60.0)
    third = fetch_sleep_rhythm_supported_models(client, now_monotonic=200.0, cache_ttl_seconds=60.0)

    assert calls == 2
    assert first == frozenset({"miwear.watch.v1"})
    assert second == frozenset({"miwear.watch.v1"})
    assert third == frozenset({"miwear.watch.v1", "miwear.watch.v2"})


def test_normalize_data_item_drops_zero_and_negative_sleep_rhythm_sensors() -> None:
    for key in ("body_momentum", "light_sensitivity_value"):
        for bad_val in (0, -1, -200, 0.0, "0", "-5", None, True, "bad"):
            item = {
                "key": key,
                "sid": "watch-1",
                "time": 1_750_120_000,
                "value": json.dumps({"time": 1_750_120_000, key: bad_val}),
            }
            assert normalize_data_item(item) is None

        good_item = {
            "key": key,
            "sid": "watch-1",
            "time": 1_750_120_000,
            "value": json.dumps({"time": 1_750_120_000, key: 42}),
        }
        normalized = normalize_data_item(good_item)
        assert normalized is not None
        assert normalized["metrics"][key] == 42

    # Unrelated regular metrics (e.g., steps=0) are NOT filtered out
    steps_zero = normalize_data_item({
        "key": "steps",
        "sid": "watch-1",
        "time": 1_750_120_000,
        "value": json.dumps({"time": 1_750_120_000, "steps": 0}),
    })
    assert steps_zero is not None


def test_run_recent_sync_invokes_gated_sensors_only_when_gate_passes() -> None:
    health_calls: list[dict] = []

    class HealthRunner:
        def __init__(self, **kwargs):
            pass

        def sync_recent(self, **kwargs):
            health_calls.append(kwargs)
            return type("R", (), {"discovered_keys": ["sleep"], "new_keys": [], "errors": {}})()

    class NoopRunner:
        def __init__(self, **kwargs):
            pass

        def sync_window(self, **kwargs):
            return {"records": 0}

    # 1. Gate returns eligible body_momentum -> second sync_recent call runs with selected_keys=("body_momentum",)
    res = run_recent_sync(
        client=object(),
        store=object(),
        recent_window_seconds=3600,
        now_seconds=1_750_200_000,
        health_runner_class=HealthRunner,
        diet_runner_class=NoopRunner,
        workout_runner_class=NoopRunner,
        special_sync_fn=lambda **kwargs: 0,
        sleep_rhythm_gate_fn=lambda **kwargs: SleepRhythmGateDecision(
            eligible_keys=("body_momentum",),
            skipped_keys=("light_sensitivity_value",),
            reason="eligible",
            active_plan=True,
            supported_device=True,
            matched_models=("miwear.watch.n66tc",),
            probed_positive_keys=("body_momentum",),
        ),
    )

    assert len(health_calls) == 2
    assert health_calls[0]["selected_keys"] is None
    assert health_calls[1]["selected_keys"] == ("body_momentum",)
    assert res.sleep_rhythm_sensors is not None
    assert res.sleep_rhythm_sensors["eligible_keys"] == ["body_momentum"]

    # 2. Gate auth expiry propagates immediately
    with pytest.raises(XiaomiAuthExpiredError):
        run_recent_sync(
            client=object(),
            store=object(),
            recent_window_seconds=3600,
            now_seconds=1_750_200_000,
            health_runner_class=HealthRunner,
            diet_runner_class=NoopRunner,
            workout_runner_class=NoopRunner,
            special_sync_fn=lambda **kwargs: 0,
            sleep_rhythm_gate_fn=lambda **kwargs: (_ for _ in ()).throw(
                XiaomiAuthExpiredError("expired")
            ),
        )
