from __future__ import annotations

from datetime import datetime, timezone
import json
import math
from typing import Any

from .metric_mapping import map_health_value


# Reject smartwatch RTC-unset / factory-default clock anomalies (e.g., 1970 or
# 2000-12-31) before they can pollute normalized health tables.
MIN_VALID_RECORD_EPOCH = 1_262_304_000  # 2010-01-01T00:00:00Z

# Sleep-plan minute sensors where Xiaomi writes 0 or negative placeholders
# whenever no real activity/light reading exists; only strictly > 0 values
# are persisted into storage.
POSITIVE_ONLY_METRIC_FIELDS: dict[str, str] = {
    "body_momentum": "body_momentum",
    "light_sensitivity_value": "light_sensitivity_value",
}

_GRADE_PREDICTION_FIELDS: tuple[str, ...] = (
    "five_kilometre_grade_prediction_duration",
    "ten_kilometre_grade_prediction_duration",
    "half_marathon_grade_prediction_duration",
    "full_marathon_grade_prediction_duration",
)

_RUNNING_ABILITY_FIELDS: tuple[str, ...] = (
    "running_ability_index",
    "running_ability_level",
)

# Single-reading metrics with strict physiological bounds (min exclusive, max inclusive).
_BOUNDED_SINGLE_METRICS: dict[str, tuple[str, float, float]] = {
    "single_heart_rate": ("heart_rate_bpm", 0.0, 250.0),
    "single_spo2": ("spo2_percent", 0.0, 100.0),
    "single_stress": ("stress", 0.0, 100.0),
}

# Continuous sample payloads with strict physiological bounds when the key is present.
_BOUNDED_SAMPLE_VALUES: dict[str, tuple[str, float, float]] = {
    "heart_rate": ("bpm", 0.0, 250.0),
    "spo2": ("spo2", 0.0, 100.0),
}


def _parse_finite_number(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return float(value)
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, str):
        stripped = value.strip()
        if not stripped:
            return None
        try:
            parsed = float(stripped)
        except ValueError:
            return None
        return parsed if math.isfinite(parsed) else None
    return None


def _is_positive_number(value: Any) -> bool:
    parsed = _parse_finite_number(value)
    return parsed is not None and parsed > 0


def _is_in_range(value: Any, *, min_exclusive: float, max_inclusive: float) -> bool:
    parsed = _parse_finite_number(value)
    return parsed is not None and min_exclusive < parsed <= max_inclusive


def _parse_epoch_seconds(value: Any) -> float | None:
    numeric = _parse_finite_number(value)
    if numeric is not None:
        return numeric / 1000.0 if abs(numeric) >= 10_000_000_000 else numeric
    if isinstance(value, str):
        stripped = value.strip()
        if not stripped:
            return None
        try:
            parsed = datetime.fromisoformat(stripped.replace("Z", "+00:00"))
        except ValueError:
            return None
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.timestamp()
    return None


def _is_clock_anomaly_time(value: Any) -> bool:
    if value is None:
        return False
    epoch = _parse_epoch_seconds(value)
    return epoch is not None and epoch < MIN_VALID_RECORD_EPOCH


def _parse_value(value: Any) -> Any:
    if isinstance(value, str):
        try:
            return json.loads(value)
        except json.JSONDecodeError:
            return value
    return value


def _is_invalid_record(key_str: str, parsed_value: Any, metrics: Any) -> bool:
    positive_field = POSITIVE_ONLY_METRIC_FIELDS.get(key_str)
    if positive_field is not None:
        metric_value = metrics.get(positive_field) if isinstance(metrics, dict) else None
        return not _is_positive_number(metric_value)

    if key_str == "grade_prediction" and isinstance(parsed_value, dict):
        return not any(_is_positive_number(parsed_value.get(f)) for f in _GRADE_PREDICTION_FIELDS)

    if key_str == "running_ability_index" and isinstance(parsed_value, dict):
        return not any(_is_positive_number(parsed_value.get(f)) for f in _RUNNING_ABILITY_FIELDS)

    single_bounds = _BOUNDED_SINGLE_METRICS.get(key_str)
    if single_bounds is not None and isinstance(metrics, dict):
        field_name, lo, hi = single_bounds
        return not _is_in_range(metrics.get(field_name), min_exclusive=lo, max_inclusive=hi)

    sample_bounds = _BOUNDED_SAMPLE_VALUES.get(key_str)
    if sample_bounds is not None and isinstance(parsed_value, dict):
        field_name, lo, hi = sample_bounds
        if field_name in parsed_value:
            return not _is_in_range(parsed_value.get(field_name), min_exclusive=lo, max_inclusive=hi)

    if key_str == "weight" and isinstance(parsed_value, dict):
        if "weight" in parsed_value or "weight_kg" in parsed_value:
            weight_val = metrics.get("weight_kg") if isinstance(metrics, dict) else None
            if not _is_positive_number(weight_val):
                return True

    return False


def normalize_data_item(item: Any) -> dict[str, Any] | None:
    if not isinstance(item, dict):
        return None

    if _is_clock_anomaly_time(item.get("time")):
        return None

    key = item.get("key")
    key_str = str(key or "")
    parsed_value = _parse_value(item.get("value"))
    metrics = map_health_value(key_str, parsed_value)

    if _is_invalid_record(key_str, parsed_value, metrics):
        return None

    return {
        "sid": item.get("sid"),
        "tag": item.get("tag"),
        "key": key,
        "time": item.get("time"),
        "update_time": item.get("update_time"),
        "watermark": item.get("watermark"),
        "zone_offset": item.get("zone_offset"),
        "zone_name": item.get("zone_name"),
        "value": parsed_value,
        "value_raw": parsed_value,
        "metrics": metrics,
        "raw_item": dict(item),
    }
