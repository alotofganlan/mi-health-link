from __future__ import annotations

import json
import pytest

from mi_health_link.auto_discovery import XiaomiAuthExpiredError
from mi_health_link.auto_sync import _should_run_cycle_refresh
from mi_health_link.device_capabilities import (
    PRODUCT_CONFIG_PATH,
    SOURCE_LIST_PATH,
    HardwareCapabilityDecision,
    clear_product_catalog_cache,
    evaluate_hardware_capability_exclusions,
    fetch_bound_device_models,
    format_device_capability_guidance,
)
from mi_health_link.recent_sync import run_recent_sync
from mi_health_link.xiaomi import XiaomiResponse


def _xr(payload: dict, *, status_code: int = 200) -> XiaomiResponse:
    return XiaomiResponse(
        status_code=status_code,
        json_data=payload,
        text=json.dumps(payload),
        request_id="req",
    )


class _FakeCapabilityClient:
    def __init__(self, handler, *, base_url: str = "https://hlth.io.mi.com") -> None:
        self._handler = handler
        self.base_url = base_url
        self.calls: list[tuple[str, dict]] = []

    def encrypted_post(self, path: str, payload: dict) -> XiaomiResponse:
        self.calls.append((path, payload))
        return self._handler(path, payload)


@pytest.fixture(autouse=True)
def _reset_cache():
    clear_product_catalog_cache()
    yield
    clear_product_catalog_cache()


def test_capability_gate_excludes_unsupported_hardware_metrics_for_single_watch() -> None:
    def handler(path: str, payload: dict) -> XiaomiResponse:
        if path == SOURCE_LIST_PATH:
            return _xr({
                "code": 0,
                "result": {
                    "list": [
                        {
                            "model": "miwear.watch.o63",
                            "sid": "123",
                            "status": 1,
                            "detail": '{"mac":"AA:BB:CC","sn":"SECRET","token":"TOK"}',
                        }
                    ]
                },
            })
        if path == PRODUCT_CONFIG_PATH:
            return _xr({
                "code": 0,
                "result": {
                    "list": [
                        {
                            "model": "miwear.watch.o63",
                            "feature": ["blood_oxygen_monitor", "running_index", "temperature"],
                        }
                    ]
                },
            })
        raise AssertionError(f"unexpected path {path}")

    client = _FakeCapabilityClient(handler)
    models, sid_map = fetch_bound_device_models(client)
    assert models == {"miwear.watch.o63"}
    assert sid_map == {"123": "miwear.watch.o63"}

    decision = evaluate_hardware_capability_exclusions(client=client)
    assert decision.reason == "evaluated"
    assert decision.bound_models == ("miwear.watch.o63",)
    assert decision.excluded_keys == frozenset({
        "mc_ecg",
        "mc_blood_pressure",
        "pai",
        "body_momentum",
        "light_sensitivity_value",
        "sleep_wake_circle",
        "sleep_diary",
    })


def test_capability_gate_unions_features_across_multiple_bound_devices() -> None:
    def handler(path: str, payload: dict) -> XiaomiResponse:
        if path == SOURCE_LIST_PATH:
            return _xr({
                "code": 0,
                "result": {
                    "list": [
                        {"model": "miwear.watch.o63", "sid": "1", "status": 1},
                        {"model": "miwear.watch.n66tc", "sid": "2", "status": 1},
                        {"model": "hmpace.watch.v7nfc", "sid": "3", "status": 1},
                    ]
                },
            })
        if path == PRODUCT_CONFIG_PATH:
            return _xr({
                "code": 0,
                "result": {
                    "list": [
                        {"model": "miwear.watch.o63", "feature": ["running_index", "temperature"]},
                        {"model": "miwear.watch.n66tc", "feature": ["sleep_rhythm"]},
                        {"model": "hmpace.watch.v7nfc", "feature": ["pai"]},
                    ]
                },
            })
        raise AssertionError(f"unexpected path {path}")

    decision = evaluate_hardware_capability_exclusions(client=_FakeCapabilityClient(handler))
    assert decision.reason == "evaluated"
    assert decision.excluded_keys == frozenset({"mc_ecg", "mc_blood_pressure"})


def test_capability_gate_fails_open_for_uncataloged_new_model() -> None:
    def handler(path: str, payload: dict) -> XiaomiResponse:
        if path == SOURCE_LIST_PATH:
            return _xr({
                "code": 0,
                "result": {
                    "list": [{"model": "miwear.watch.unreleased99", "sid": "9", "status": 1}]
                },
            })
        if path == PRODUCT_CONFIG_PATH:
            return _xr({
                "code": 0,
                "result": {
                    "list": [{"model": "miwear.watch.o63", "feature": ["temperature"]}]
                },
            })
        raise AssertionError(f"unexpected path {path}")

    decision = evaluate_hardware_capability_exclusions(client=_FakeCapabilityClient(handler))
    assert decision.reason == "uncataloged_bound_model"
    assert decision.excluded_keys == frozenset()


def test_guidance_only_mentions_optional_apk_when_temperature_wearable_is_bound() -> None:
    no_temp = HardwareCapabilityDecision(
        excluded_keys=frozenset({"mc_ecg", "temperature_trend", "temperature_characteristic"}),
        bound_models=("miwear.watch.n66tc",),
        active_features=frozenset({"blood_oxygen_monitor", "sleep_rhythm"}),
        reason="evaluated",
    )
    lines_no_temp = format_device_capability_guidance(no_temp, apk_configured=False)
    assert any("miwear.watch.n66tc" in line for line in lines_no_temp)
    assert not any("APK" in line or "MI_HEALTH_MENSTRUAL_APK" in line for line in lines_no_temp)
    assert _should_run_cycle_refresh(None, "/fake.apk", no_temp.excluded_keys) is False

    with_temp = HardwareCapabilityDecision(
        excluded_keys=frozenset({"mc_ecg", "mc_blood_pressure"}),
        bound_models=("miwear.watch.o63",),
        active_features=frozenset({"temperature", "running_index"}),
        reason="evaluated",
    )
    lines_with_temp = format_device_capability_guidance(with_temp, apk_configured=False)
    assert any("MI_HEALTH_MENSTRUAL_APK" in line for line in lines_with_temp)
    lines_already_set = format_device_capability_guidance(with_temp, apk_configured=True)
    assert not any("MI_HEALTH_MENSTRUAL_APK" in line for line in lines_already_set)
    assert _should_run_cycle_refresh(None, "/fake.apk", with_temp.excluded_keys) is True


def test_run_recent_sync_applies_hardware_exclusions_and_allows_explicit_override() -> None:
    health_calls: list[dict] = []
    special_calls: list[str] = []
    rhythm_gate_called = False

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

    def fake_cap_gate(**kwargs):
        return HardwareCapabilityDecision(
            excluded_keys=frozenset({
                "mc_ecg",
                "mc_blood_pressure",
                "pai",
                "body_momentum",
                "light_sensitivity_value",
                "sleep_wake_circle",
                "sleep_diary",
            }),
            bound_models=("miwear.watch.o63",),
            active_features=frozenset({"temperature", "running_index"}),
            reason="evaluated",
        )

    def fake_rhythm_gate(**kwargs):
        nonlocal rhythm_gate_called
        rhythm_gate_called = True
        raise AssertionError("sleep_rhythm_gate should be short-circuited when hardware lacks sleep_rhythm")

    res = run_recent_sync(
        client=object(),
        store=object(),
        recent_window_seconds=3600,
        now_seconds=1_750_200_000,
        health_runner_class=HealthRunner,
        diet_runner_class=NoopRunner,
        workout_runner_class=NoopRunner,
        special_sync_fn=lambda **kwargs: (special_calls.append(kwargs["key"]) or 0),
        capability_gate_fn=fake_cap_gate,
        sleep_rhythm_gate_fn=fake_rhythm_gate,
    )

    assert not rhythm_gate_called
    assert "pai" in health_calls[0]["excluded_keys"]
    assert special_calls == ["sleep_animal"]
    assert res.sleep_rhythm_sensors is not None
    assert res.sleep_rhythm_sensors["reason"] == "no_supported_device"
    assert "mc_ecg" in res.capability_exclusions

    special_calls.clear()
    res_explicit = run_recent_sync(
        client=object(),
        store=object(),
        recent_window_seconds=3600,
        now_seconds=1_750_200_000,
        selected_keys={"mc_ecg"},
        health_runner_class=HealthRunner,
        diet_runner_class=NoopRunner,
        workout_runner_class=NoopRunner,
        special_sync_fn=lambda **kwargs: (special_calls.append(kwargs["key"]) or 0),
        capability_gate_fn=lambda **kwargs: (_ for _ in ()).throw(AssertionError("should not run")),
    )
    assert special_calls == ["mc_ecg"]
    assert res_explicit.capability_exclusions == ()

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
            capability_gate_fn=lambda **kwargs: (_ for _ in ()).throw(XiaomiAuthExpiredError("expired")),
        )
