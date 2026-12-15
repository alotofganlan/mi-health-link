from __future__ import annotations

from dataclasses import dataclass
import json
import math
from typing import Any, Protocol

from .auto_discovery import (
    LATEST_FITNESS_PATH,
    OPT_IN_SYNC_KEYS,
    XiaomiAuthExpiredError,
    _response_data_items,
)
from .device_capabilities import (
    DEFAULT_PRODUCT_CONFIG_APP_VERSION,
    PRODUCT_CATALOG_CACHE_TTL_SECONDS,
    PRODUCT_CONFIG_PATH,
    SOURCE_LIST_PATH,
    clear_product_catalog_cache,
    fetch_bound_device_models,
    fetch_product_feature_catalog,
)
from .special_health import PROJECT_DATA_BY_TIME_PATH
from .xiaomi import XiaomiResponse


SLEEP_RHYTHM_SENSOR_KEYS: frozenset[str] = OPT_IN_SYNC_KEYS
SLEEP_RHYTHM_PLAN_KEY = "sleep_wake_circle"
SLEEP_RHYTHM_FEATURE_NAME = "sleep_rhythm"

DEFAULT_SLEEP_PLAN_CYCLE_DAYS = 15
MAX_SLEEP_PLAN_LOOKBACK_DAYS = 90
SLEEP_PLAN_END_GRACE_SECONDS = 24 * 60 * 60
DEFAULT_PROBE_LIMIT = 100
_MILLISECOND_THRESHOLD = 10_000_000_000


class GateClientLike(Protocol):
    def encrypted_post(self, path: str, payload: dict[str, Any]) -> XiaomiResponse: ...


@dataclass(frozen=True)
class SleepPlanWindow:
    start_time: int
    end_time: int
    cycle_days: int


@dataclass(frozen=True)
class SleepRhythmGateDecision:
    eligible_keys: tuple[str, ...]
    skipped_keys: tuple[str, ...]
    reason: str
    active_plan: bool
    supported_device: bool
    matched_models: tuple[str, ...] = ()
    probed_positive_keys: tuple[str, ...] = ()


def clear_sleep_rhythm_catalog_cache() -> None:
    """Clear the in-memory Xiaomi product-capability cache."""
    clear_product_catalog_cache()


def _to_epoch_seconds(value: Any) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        ts = int(float(value))
    except (TypeError, ValueError):
        return None
    if ts <= 0:
        return None
    if ts >= _MILLISECOND_THRESHOLD:
        ts //= 1000
    return ts


def _to_positive_number(value: Any) -> int | float | None:
    if isinstance(value, bool) or value is None:
        return None
    numeric: int | float
    if isinstance(value, int):
        numeric = value
    elif isinstance(value, float):
        if not math.isfinite(value):
            return None
        numeric = value
    elif isinstance(value, str):
        stripped = value.strip()
        if not stripped:
            return None
        try:
            numeric = int(stripped)
        except ValueError:
            try:
                parsed = float(stripped)
            except ValueError:
                return None
            if not math.isfinite(parsed):
                return None
            numeric = parsed
    else:
        return None
    return numeric if numeric > 0 else None


def _parse_json_dict(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str):
        stripped = raw.strip()
        if not stripped:
            return {}
        try:
            parsed = json.loads(stripped)
        except json.JSONDecodeError:
            return {}
        if isinstance(parsed, dict):
            return parsed
    return {}


def _ok_result(response: XiaomiResponse) -> dict[str, Any] | None:
    if response.status_code == 401:
        raise XiaomiAuthExpiredError(
            "xiaomi_auth_expired: Xiaomi Cloud session expired during sleep rhythm gate"
        )
    if not (200 <= response.status_code < 300):
        return None
    body = response.json_data
    if not isinstance(body, dict):
        return None
    if body.get("code") not in (None, 0):
        return None
    result = body.get("result")
    return result if isinstance(result, dict) else None


def find_active_sleep_plan_window(
    *,
    client: GateClientLike,
    start_time: int,
    end_time: int,
) -> SleepPlanWindow | None:
    """Precondition 1: check whether an active Xiaomi sleep plan overlaps [start_time, end_time]."""
    lookback_start = max(0, int(start_time) - MAX_SLEEP_PLAN_LOOKBACK_DAYS * 86400)
    response = client.encrypted_post(
        PROJECT_DATA_BY_TIME_PATH,
        {
            "key": SLEEP_RHYTHM_PLAN_KEY,
            "start_time": lookback_start,
            "end_time": int(end_time),
            "limit": 30,
        },
    )
    result = _ok_result(response)
    if result is None:
        return None

    data_list = result.get("data_list")
    if not isinstance(data_list, list):
        return None

    best_window: SleepPlanWindow | None = None
    for item in data_list:
        if not isinstance(item, dict):
            continue
        value = _parse_json_dict(item.get("value"))
        status = value.get("status")
        if isinstance(status, bool):
            continue
        try:
            status_int = int(status) if status is not None else None
        except (TypeError, ValueError):
            status_int = None
        if status_int != 1:
            continue

        plan_start = _to_epoch_seconds(item.get("time")) or _to_epoch_seconds(value.get("time"))
        if plan_start is None:
            continue

        raw_days = value.get("cycle_day")
        cycle_days = DEFAULT_SLEEP_PLAN_CYCLE_DAYS
        if not isinstance(raw_days, bool) and raw_days is not None:
            try:
                parsed_days = int(raw_days)
            except (TypeError, ValueError):
                parsed_days = 0
            if 1 <= parsed_days <= MAX_SLEEP_PLAN_LOOKBACK_DAYS:
                cycle_days = parsed_days

        plan_end = plan_start + cycle_days * 86400 + SLEEP_PLAN_END_GRACE_SECONDS
        if plan_start <= int(end_time) and plan_end >= int(start_time):
            candidate = SleepPlanWindow(
                start_time=plan_start,
                end_time=plan_end,
                cycle_days=cycle_days,
            )
            if best_window is None or candidate.start_time > best_window.start_time:
                best_window = candidate

    return best_window


def fetch_sleep_rhythm_supported_models(
    client: GateClientLike,
    *,
    now_monotonic: float | None = None,
    cache_ttl_seconds: float = PRODUCT_CATALOG_CACHE_TTL_SECONDS,
) -> frozenset[str]:
    """Dynamically fetch Xiaomi Cloud product models whose feature list includes 'sleep_rhythm'."""
    catalog = fetch_product_feature_catalog(
        client,
        now_monotonic=now_monotonic,
        cache_ttl_seconds=cache_ttl_seconds,
    )
    return frozenset(
        model
        for model, features in catalog.items()
        if SLEEP_RHYTHM_FEATURE_NAME in features
    )


def probe_sensor_has_positive_data(
    *,
    client: GateClientLike,
    key: str,
    plan_window: SleepPlanWindow,
    start_time: int,
    end_time: int,
    supported_sids: frozenset[str] = frozenset(),
    probe_limit: int = DEFAULT_PROBE_LIMIT,
) -> bool:
    """Precondition 3: lightweight latest probe verifying real >0 readings exist."""
    response = client.encrypted_post(
        LATEST_FITNESS_PATH,
        {"params": [{"key": key, "limit": int(probe_limit)}]},
    )
    result = _ok_result(response)
    if result is None:
        return False

    items = _response_data_items({"result": result})
    earliest_allowed = min(int(start_time), plan_window.start_time)
    for item in items:
        if str(item.get("key") or "") != key:
            continue
        if supported_sids:
            sid = str(item.get("sid") or "").strip()
            if sid and sid not in supported_sids:
                continue
        value = _parse_json_dict(item.get("value"))
        metric_val = _to_positive_number(value.get(key))
        if metric_val is None:
            continue
        item_ts = _to_epoch_seconds(item.get("time")) or _to_epoch_seconds(value.get("time"))
        if item_ts is None:
            continue
        if earliest_allowed <= item_ts <= int(end_time):
            return True
    return False


def evaluate_sleep_rhythm_sensor_gate(
    *,
    client: GateClientLike,
    start_time: int,
    end_time: int,
    candidate_keys: tuple[str, ...] | None = None,
    now_monotonic: float | None = None,
    cache_ttl_seconds: float = PRODUCT_CATALOG_CACHE_TTL_SECONDS,
) -> SleepRhythmGateDecision:
    """Evaluate all 3 fail-closed preconditions before syncing sleep-rhythm sensors.

    1. Active Xiaomi sleep plan (`sleep_wake_circle`) overlaps [start_time, end_time].
    2. At least one bound wearable model is in Xiaomi Cloud's live `sleep_rhythm` product list.
    3. Per-key lightweight `latest` probe finds at least one real positive (> 0) reading.
    """
    keys = tuple(sorted(candidate_keys or SLEEP_RHYTHM_SENSOR_KEYS))

    # Precondition 1: active sleep plan
    plan_window = find_active_sleep_plan_window(
        client=client,
        start_time=start_time,
        end_time=end_time,
    )
    if plan_window is None:
        return SleepRhythmGateDecision(
            eligible_keys=(),
            skipped_keys=keys,
            reason="no_active_sleep_plan",
            active_plan=False,
            supported_device=False,
        )

    # Precondition 2: dynamically-fetched supported device model
    bound_models, sid_to_model = fetch_bound_device_models(client)
    if not bound_models:
        return SleepRhythmGateDecision(
            eligible_keys=(),
            skipped_keys=keys,
            reason="no_bound_devices",
            active_plan=True,
            supported_device=False,
        )

    supported_models = fetch_sleep_rhythm_supported_models(
        client,
        now_monotonic=now_monotonic,
        cache_ttl_seconds=cache_ttl_seconds,
    )
    matched_models = tuple(sorted(bound_models & supported_models))
    if not matched_models:
        return SleepRhythmGateDecision(
            eligible_keys=(),
            skipped_keys=keys,
            reason="no_supported_device",
            active_plan=True,
            supported_device=False,
        )

    supported_sids = frozenset(
        sid for sid, model in sid_to_model.items() if model in supported_models
    )

    # Precondition 3: per-key lightweight positive-value probe
    eligible: list[str] = []
    skipped: list[str] = []
    for key in keys:
        if probe_sensor_has_positive_data(
            client=client,
            key=key,
            plan_window=plan_window,
            start_time=start_time,
            end_time=end_time,
            supported_sids=supported_sids,
        ):
            eligible.append(key)
        else:
            skipped.append(key)

    return SleepRhythmGateDecision(
        eligible_keys=tuple(eligible),
        skipped_keys=tuple(skipped),
        reason="eligible" if eligible else "no_positive_sensor_data",
        active_plan=True,
        supported_device=True,
        matched_models=matched_models,
        probed_positive_keys=tuple(eligible),
    )
