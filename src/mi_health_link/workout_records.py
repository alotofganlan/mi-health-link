from __future__ import annotations

from datetime import datetime, timezone
import json
import math
from typing import Any


_NON_NEGATIVE_WORKOUT_FIELDS: frozenset[str] = frozenset({
    "max_pace",
    "min_pace",
    "avg_speed",
    "max_speed",
    "avg_cadence",
    "max_cadence",
    "avg_stride",
    "rise_height",
    "fall_height",
    "train_load_level",
    "hrm_recover_rate",
})

_ALTITUDE_WORKOUT_FIELDS: frozenset[str] = frozenset({
    "max_altitude",
    "min_altitude",
    "avg_altitude",
})

# Xiaomi firmware uses -20000 as a "no altitude sensor" sentinel.
_MIN_VALID_ALTITUDE_METERS = -10000

_EXTENDED_WORKOUT_FIELDS: tuple[str, ...] = (
    "max_pace",
    "min_pace",
    "avg_speed",
    "max_speed",
    "avg_cadence",
    "max_cadence",
    "avg_stride",
    "rise_height",
    "fall_height",
    "max_altitude",
    "min_altitude",
    "avg_altitude",
    "train_load_level",
    "hrm_recover_rate",
)

_HR_ZONE_DURATION_FIELDS: tuple[tuple[str, str], ...] = (
    ("hrm_warm_up_duration", "warm_up"),
    ("hrm_fat_burning_duration", "fat_burning"),
    ("hrm_aerobic_duration", "aerobic"),
    ("hrm_anaerobic_duration", "anaerobic"),
    ("hrm_extreme_duration", "extreme"),
    ("hrm_sooth_relax_duration", "sooth_relax"),
)


def _optional_number(
    value: Any,
    *,
    positive_only: bool = False,
    non_negative: bool = False,
) -> int | float | None:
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

    if positive_only and numeric <= 0:
        return None
    if non_negative and numeric < 0:
        return None
    return numeric


def _parse_extended_workout_field(field: str, value: Any) -> int | float | None:
    if field in _NON_NEGATIVE_WORKOUT_FIELDS:
        return _optional_number(value, non_negative=True)
    parsed = _optional_number(value)
    if (
        parsed is not None
        and field in _ALTITUDE_WORKOUT_FIELDS
        and parsed <= _MIN_VALID_ALTITUDE_METERS
    ):
        return None
    return parsed


def _extract_hr_zone_durations(
    primary: dict[str, Any],
    fallback: dict[str, Any] | None = None,
) -> dict[str, int | float] | None:
    zones: dict[str, int | float] = {}
    for source_key, target_key in _HR_ZONE_DURATION_FIELDS:
        raw_val = primary.get(source_key)
        if raw_val is None and fallback is not None:
            raw_val = fallback.get(source_key)
        parsed = _optional_number(raw_val, non_negative=True)
        if parsed is not None:
            zones[target_key] = parsed
    return zones or None


def _parse_value(raw: dict[str, Any]) -> dict[str, Any]:
    value = raw.get("value")
    if isinstance(value, dict):
        return dict(value)
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except json.JSONDecodeError:
            return {}
        if isinstance(parsed, dict):
            return parsed
    return {}


def _source_record_id(raw: dict[str, Any]) -> str:
    watermark = raw.get("watermark")
    if watermark is not None:
        return str(watermark)
    sid = raw.get("sid") or "unknown"
    key = raw.get("key") or raw.get("category") or "workout"
    time = raw.get("time") or "unknown"
    return f"{sid}:{key}:{time}"


def _epoch_iso(value: Any) -> str | None:
    try:
        seconds = int(value)
    except (TypeError, ValueError):
        return None
    return datetime.fromtimestamp(seconds, tz=timezone.utc).isoformat()


def extract_workout_records(payload: Any) -> list[dict[str, Any]]:
    if not isinstance(payload, dict):
        return []
    result = payload.get("result")
    if not isinstance(result, dict):
        return []
    sport_records = result.get("sport_records")
    if not isinstance(sport_records, list):
        return []

    records: list[dict[str, Any]] = []
    for raw in sport_records:
        if not isinstance(raw, dict):
            continue
        value = _parse_value(raw)
        total_calories = value.get("total_cal", raw.get("total_cal"))
        activity_calories = value.get("calories", raw.get("calories"))
        calories = total_calories if total_calories is not None else activity_calories
        vo2_max = _optional_number(
            value.get("vo2_max", raw.get("vo2_max")),
            positive_only=True,
        )
        extended = {
            field: _parse_extended_workout_field(field, value.get(field, raw.get(field)))
            for field in _EXTENDED_WORKOUT_FIELDS
        }
        hr_zone_durations = _extract_hr_zone_durations(value, raw)
        record = {
            "source_record_id": _source_record_id(raw),
            "sport_type": raw.get("key") or value.get("sport_type"),
            "sport_type_code": value.get("sport_type"),
            "category": raw.get("category"),
            "start_time": value.get("start_time", raw.get("time")),
            "end_time": value.get("end_time", raw.get("end_time")),
            "duration": value.get("duration", raw.get("duration")),
            "distance": value.get("distance", raw.get("distance")),
            "calories": calories,
            "total_calories": total_calories,
            "activity_calories": activity_calories,
            "steps": value.get("steps", raw.get("steps")),
            "avg_heart_rate": value.get("avg_hrm", raw.get("avg_hrm", raw.get("avg_heart_rate"))),
            "max_heart_rate": value.get("max_hrm", raw.get("max_hrm", raw.get("max_heart_rate"))),
            "min_heart_rate": value.get("min_hrm", raw.get("min_hrm", raw.get("min_heart_rate"))),
            "avg_pace": value.get("avg_pace", raw.get("avg_pace")),
            "vo2_max": vo2_max,
            "training_load": value.get("train_load", raw.get("train_load")),
            "recover_time": value.get("recover_time", raw.get("recover_time")),
            "train_effect": value.get("train_effect", raw.get("train_effect")),
            "anaerobic_train_effect": value.get(
                "anaerobic_train_effect", raw.get("anaerobic_train_effect")
            ),
            "training_experience": value.get(
                "training_experience", raw.get("training_experience")
            ),
            "vitality": value.get("vitality", raw.get("vitality")),
            **extended,
            "hr_zone_durations": hr_zone_durations,
            "zone_offset": raw.get("zone_offset"),
            "zone_name": raw.get("zone_name"),
            "sid": raw.get("sid"),
            "watermark": raw.get("watermark"),
            "raw_value": value,
            "raw_record": dict(raw),
        }
        records.append(record)
    return records


def workout_table_rows(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for record in records:
        start_at = _epoch_iso(record.get("start_time"))
        end_at = _epoch_iso(record.get("end_time"))
        source_record_id = record.get("source_record_id")
        if start_at is None or end_at is None or source_record_id in (None, ""):
            continue
        raw_value = record.get("raw_value") if isinstance(record.get("raw_value"), dict) else {}
        vo2_max = _optional_number(
            record.get("vo2_max") if record.get("vo2_max") is not None else raw_value.get("vo2_max"),
            positive_only=True,
        )
        raw_payload: dict[str, Any] = {
            "sport_type_code": record.get("sport_type_code"),
            "sport_type": record.get("sport_type"),
            "category": record.get("category"),
            "sid": record.get("sid"),
            "zone_name": record.get("zone_name"),
            "zone_offset": record.get("zone_offset"),
            "total_calories_kcal": record.get("total_calories"),
            "activity_calories_kcal": record.get("activity_calories"),
            "avg_pace": record.get("avg_pace"),
            "recover_time_code": record.get("recover_time"),
            "train_effect": record.get("train_effect"),
            "anaerobic_train_effect": record.get("anaerobic_train_effect"),
            "training_experience": record.get("training_experience"),
            "vitality": record.get("vitality"),
        }
        for field in _EXTENDED_WORKOUT_FIELDS:
            raw_field = record.get(field)
            if raw_field is None:
                raw_field = raw_value.get(field)
            parsed = _parse_extended_workout_field(field, raw_field)
            if parsed is not None:
                raw_payload[field] = parsed

        hr_zones = record.get("hr_zone_durations")
        if isinstance(hr_zones, dict):
            cleaned_zones = {
                str(zone_key): parsed
                for zone_key, zone_val in hr_zones.items()
                if (parsed := _optional_number(zone_val, non_negative=True)) is not None
            }
            hr_zone_durations = cleaned_zones or None
        else:
            hr_zone_durations = _extract_hr_zone_durations(raw_value)
        if hr_zone_durations:
            raw_payload["hr_zone_durations"] = hr_zone_durations

        rows.append({
            "source": "xiaomi",
            "source_record_id": str(source_record_id),
            "activity_type": record.get("sport_type") or record.get("category"),
            "start_at": start_at,
            "end_at": end_at,
            "duration_s": record.get("duration"),
            "distance_m": record.get("distance"),
            "calories_kcal": record.get("calories"),
            "avg_hr": record.get("avg_heart_rate"),
            "max_hr": record.get("max_heart_rate"),
            "min_hr": record.get("min_heart_rate"),
            "steps": record.get("steps"),
            "vo2_max": vo2_max,
            "training_load": record.get("training_load"),
            # Preserve the raw recovery code until its unit is verified.
            "recovery_min": None,
            "route": None,
            "raw": raw_payload,
        })
    return rows
