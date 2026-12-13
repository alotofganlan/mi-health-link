from dataclasses import dataclass

import httpx
import pytest

from mi_health_link.auto_discovery import DiscoveryError, XiaomiAuthExpiredError
from mi_health_link.recent_sync import run_recent_sync
from mi_health_link.special_health import SPECIAL_KEYS


@dataclass
class _HealthResult:
    discovered_keys: list[str]
    new_keys: list[str]


def _runners(calls):
    class HealthRunner:
        def __init__(self, **kwargs):
            calls.append(("health_init", kwargs))

        def sync_recent(self, **kwargs):
            calls.append(("health", kwargs))
            callback = kwargs.get("on_checked_range")
            if callback is not None:
                callback("sleep", 100, 200)
            return _HealthResult(["sleep"], [])

    class DietRunner:
        def __init__(self, **kwargs):
            calls.append(("diet_init", kwargs))

        def sync_window(self, **kwargs):
            calls.append(("diet", kwargs))
            return {"meals": 1}

    class WorkoutRunner:
        def __init__(self, **kwargs):
            calls.append(("workout_init", kwargs))

        def sync_window(self, **kwargs):
            calls.append(("workout", kwargs))
            return {"records": 2}

    return HealthRunner, DietRunner, WorkoutRunner


def test_all_recent_sources_share_one_window_and_callbacks() -> None:
    calls = []
    checked = []
    health, diet, workout = _runners(calls)

    def special_sync(*, client, store, key, start_time, end_time):
        calls.append(("special", {"key": key, "start_time": start_time, "end_time": end_time}))
        return 1

    result = run_recent_sync(
        client=object(),
        store=object(),
        recent_window_seconds=100,
        latest_limit=7,
        now_seconds=200,
        on_checked_range=lambda *args: checked.append(args),
        health_runner_class=health,
        diet_runner_class=diet,
        workout_runner_class=workout,
        special_sync_fn=special_sync,
    )

    health_call = next(value for name, value in calls if name == "health")
    assert health_call["selected_keys"] is None
    assert health_call["recent_window_seconds"] == 100
    assert health_call["latest_limit"] == 7
    assert next(value for name, value in calls if name == "diet") == {
        "start_time": 100,
        "end_time": 200,
    }
    assert next(value for name, value in calls if name == "workout") == {
        "start_time": 100,
        "end_time": 200,
    }
    special_keys_sorted = sorted(SPECIAL_KEYS)
    assert checked == [
        ("sleep", 100, 200),
        ("workout", 100, 200),
        ("diet", 100, 200),
        *[(key, 100, 200) for key in special_keys_sorted],
    ]
    assert result.health.discovered_keys == ["sleep"]
    assert result.diet == {"meals": 1}
    assert result.workout == {"records": 2}
    assert result.special == {key: 1 for key in special_keys_sorted}


def test_targeted_diet_skips_health_and_workout() -> None:
    calls = []
    checked = []
    health, diet, workout = _runners(calls)

    result = run_recent_sync(
        client=object(),
        store=object(),
        recent_window_seconds=100,
        selected_keys={"diet"},
        now_seconds=200,
        on_checked_range=lambda *args: checked.append(args),
        health_runner_class=health,
        diet_runner_class=diet,
        workout_runner_class=workout,
        special_sync_fn=lambda **kwargs: (_ for _ in ()).throw(AssertionError("special must not run")),
    )

    assert [name for name, _ in calls] == ["diet_init", "diet"]
    assert checked == [("diet", 100, 200)]
    assert result.health is None
    assert result.workout is None
    assert result.special is None
    assert result.diet == {"meals": 1}


def test_targeted_special_key_skips_generic_health_diet_and_workout() -> None:
    calls = []
    checked = []
    health, diet, workout = _runners(calls)

    def special_sync(*, client, store, key, start_time, end_time):
        calls.append(("special", {"key": key, "start_time": start_time, "end_time": end_time}))
        return 3

    result = run_recent_sync(
        client=object(),
        store=object(),
        recent_window_seconds=100,
        selected_keys={"mc_ecg"},
        now_seconds=200,
        on_checked_range=lambda *args: checked.append(args),
        health_runner_class=health,
        diet_runner_class=diet,
        workout_runner_class=workout,
        special_sync_fn=special_sync,
    )

    assert calls == [("special", {"key": "mc_ecg", "start_time": 100, "end_time": 200})]
    assert checked == [("mc_ecg", 100, 200)]
    assert result.health is None
    assert result.workout is None
    assert result.diet is None
    assert result.special == {"mc_ecg": 3}


def test_unscoped_special_transport_error_continues_remaining_special_keys() -> None:
    calls = []
    checked = []
    health, diet, workout = _runners(calls)

    def flaky_special(*, client, store, key, start_time, end_time):
        if key == "mc_ecg":
            raise httpx.ConnectError("transient")
        return 2

    result = run_recent_sync(
        client=object(),
        store=object(),
        recent_window_seconds=100,
        now_seconds=200,
        on_checked_range=lambda *args: checked.append(args),
        health_runner_class=health,
        diet_runner_class=diet,
        workout_runner_class=workout,
        special_sync_fn=flaky_special,
    )

    assert "mc_ecg" not in result.special
    assert result.special == {
        key: 2 for key in sorted(SPECIAL_KEYS) if key != "mc_ecg"
    }
    assert result.special_errors == {"mc_ecg": "ConnectError: transient"}
    assert ("mc_ecg", 100, 200) not in checked
    assert ("sleep_animal", 100, 200) in checked


def test_unscoped_special_non_auth_discovery_error_is_visible_and_isolated() -> None:
    calls = []
    checked = []
    messages = []
    health, diet, workout = _runners(calls)

    def flaky_special(*, client, store, key, start_time, end_time):
        if key == "mc_ecg":
            raise DiscoveryError("special health mc_ecg page 1 HTTP 500")
        return 1

    result = run_recent_sync(
        client=object(),
        store=object(),
        recent_window_seconds=100,
        now_seconds=200,
        progress=messages.append,
        on_checked_range=lambda *args: checked.append(args),
        health_runner_class=health,
        diet_runner_class=diet,
        workout_runner_class=workout,
        special_sync_fn=flaky_special,
    )

    assert "mc_ecg" not in result.special
    assert result.special == {
        key: 1 for key in sorted(SPECIAL_KEYS) if key != "mc_ecg"
    }
    assert "HTTP 500" in result.special_errors["mc_ecg"]
    assert any("failed mc_ecg" in msg for msg in messages)
    assert ("mc_ecg", 100, 200) not in checked
    assert ("sleep", 100, 200) in checked
    assert ("workout", 100, 200) in checked
    assert ("diet", 100, 200) in checked
    assert ("sleep_animal", 100, 200) in checked


@pytest.mark.parametrize(
    "exc",
    [
        DiscoveryError("special health mc_ecg page 1 HTTP 500"),
        httpx.ConnectError("transient"),
    ],
)
def test_targeted_special_failure_raises_and_does_not_mark_checked(exc: Exception) -> None:
    calls = []
    checked = []
    health, diet, workout = _runners(calls)

    def failing_special(*, client, store, key, start_time, end_time):
        raise exc

    with pytest.raises(DiscoveryError, match="mc_ecg"):
        run_recent_sync(
            client=object(),
            store=object(),
            recent_window_seconds=100,
            selected_keys={"mc_ecg"},
            now_seconds=200,
            on_checked_range=lambda *args: checked.append(args),
            health_runner_class=health,
            diet_runner_class=diet,
            workout_runner_class=workout,
            special_sync_fn=failing_special,
        )

    assert checked == []


def test_unscoped_special_auth_expired_error_always_propagates() -> None:
    calls = []
    checked = []
    health, diet, workout = _runners(calls)

    def auth_expired_special(*, client, store, key, start_time, end_time):
        if key == "mc_ecg":
            raise XiaomiAuthExpiredError("xiaomi_auth_expired: session expired")
        return 1

    with pytest.raises(XiaomiAuthExpiredError, match="xiaomi_auth_expired"):
        run_recent_sync(
            client=object(),
            store=object(),
            recent_window_seconds=100,
            now_seconds=200,
            on_checked_range=lambda *args: checked.append(args),
            health_runner_class=health,
            diet_runner_class=diet,
            workout_runner_class=workout,
            special_sync_fn=auth_expired_special,
        )

    assert ("mc_ecg", 100, 200) not in checked
