from __future__ import annotations

from datetime import datetime, timezone
import json
import math
from typing import Any

from .health_records import MIN_VALID_RECORD_EPOCH


# Extended Xiaomi workout metrics persisted only when strictly > 0.
# Zero and negative sentinel placeholders (e.g., -1, -3.6, -1000, -20000) are dropped.
_POSITIVE_ONLY_WORKOUT_FIELDS: tuple[str, ...] = (
    # Pace & speed
    "max_pace",
    "min_pace",
    "avg_speed",
    "max_speed",
    # Cadence, stride & running dynamics
    "avg_cadence",
    "max_cadence",
    "avg_stride",
    "avg_touchdown_air_ratio",
    "min_touchdown_air_ratio",
    # Swimming / rowing stroke frequency
    "avg_stroke_freq",
    "max_stroke_freq",
    # Elevation gain / loss / climbing
    "rise_height",
    "fall_height",
    "total_climbing",
    # Workout SpO2
    "max_spo2",
    "min_spo2",
    # Training load, effect levels, VO2 max level, recovery & running ability
    "train_load_level",
    "aerobic_train_effect_level",
    "anaerobic_train_effect_level",
    "vo2_max_level",
    "hrm_recover_rate",
    "running_ability_index",
    "running_ability_level",
    "training_status",
    "training_pressure",
    # Race time predictions (seconds)
    "five_kilometre_grade_prediction_duration",
    "ten_kilometre_grade_prediction_duration",
    "half_marathon_grade_prediction_duration",
    "full_marathon_grade_prediction_duration",
)

_ALTITUDE_ALIAS_FIELDS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("max_altitude", ("max_altitude", "max_height")),
    ("min_altitude", ("min_altitude", "min_height")),
    ("avg_altitude", ("avg_altitude", "avg_height")),
)

_EXTENDED_WORKOUT_FIELDS: tuple[str, ...] = (
    *_POSITIVE_ONLY_WORKOUT_FIELDS,
    *(target for target, _ in _ALTITUDE_ALIAS_FIELDS),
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
    max_inclusive: float | None = None,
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
    if max_inclusive is not None and numeric > max_inclusive:
        return None
    return numeric


def _parse_extended_workout_field(_field: str, value: Any) -> int | float | None:
    return _optional_number(value, positive_only=True)


def _pick_positive_alias(
    primary: dict[str, Any],
    fallback: dict[str, Any] | None,
    aliases: tuple[str, ...],
) -> int | float | None:
    for alias in aliases:
        parsed = _optional_number(primary.get(alias), positive_only=True)
        if parsed is not None:
            return parsed
    if fallback is not None:
        for alias in aliases:
            parsed = _optional_number(fallback.get(alias), positive_only=True)
            if parsed is not None:
                return parsed
    return None


def _extract_hr_zone_durations(
    primary: dict[str, Any],
    fallback: dict[str, Any] | None = None,
) -> dict[str, int | float] | None:
    zones: dict[str, int | float] = {}
    for source_key, target_key in _HR_ZONE_DURATION_FIELDS:
        raw_val = primary.get(source_key)
        if raw_val is None and fallback is not None:
            raw_val = fallback.get(source_key)
        parsed = _optional_number(raw_val, positive_only=True)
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


def _epoch_seconds(value: Any) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        seconds = int(value)
    except (TypeError, ValueError):
        return None
    if abs(seconds) >= 10_000_000_000:
        seconds = int(seconds / 1000)
    return seconds


def _epoch_iso(value: Any) -> str | None:
    seconds = _epoch_seconds(value)
    if seconds is None:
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
        total_calories = _optional_number(
            value.get("total_cal", raw.get("total_cal")),
            positive_only=True,
        )
        activity_calories = _optional_number(
            value.get("calories", raw.get("calories")),
            positive_only=True,
        )
        calories = total_calories if total_calories is not None else activity_calories
        vo2_max = _optional_number(
            value.get("vo2_max", raw.get("vo2_max")),
            positive_only=True,
        )
        extended = {
            field: _parse_extended_workout_field(field, value.get(field, raw.get(field)))
            for field in _POSITIVE_ONLY_WORKOUT_FIELDS
        }
        for target_field, aliases in _ALTITUDE_ALIAS_FIELDS:
            extended[target_field] = _pick_positive_alias(value, raw, aliases)
        hr_zone_durations = _extract_hr_zone_durations(value, raw)
        record = {
            "source_record_id": _source_record_id(raw),
            "sport_type": raw.get("key") or value.get("sport_type"),
            "sport_type_code": value.get("sport_type"),
            "category": raw.get("category"),
            "start_time": value.get("start_time", raw.get("time")),
            "end_time": value.get("end_time", raw.get("end_time")),
            "duration": _optional_number(value.get("duration", raw.get("duration")), positive_only=True),
            "distance": _optional_number(value.get("distance", raw.get("distance")), positive_only=True),
            "calories": calories,
            "total_calories": total_calories,
            "activity_calories": activity_calories,
            "steps": _optional_number(value.get("steps", raw.get("steps")), positive_only=True),
            "avg_heart_rate": _optional_number(
                value.get("avg_hrm", raw.get("avg_hrm", raw.get("avg_heart_rate"))),
                positive_only=True,
                max_inclusive=250.0,
            ),
            "max_heart_rate": _optional_number(
                value.get("max_hrm", raw.get("max_hrm", raw.get("max_heart_rate"))),
                positive_only=True,
                max_inclusive=250.0,
            ),
            "min_heart_rate": _optional_number(
                value.get("min_hrm", raw.get("min_hrm", raw.get("min_heart_rate"))),
                positive_only=True,
                max_inclusive=250.0,
            ),
            "avg_pace": _optional_number(value.get("avg_pace", raw.get("avg_pace")), positive_only=True),
            "vo2_max": vo2_max,
            "training_load": _optional_number(
                value.get("train_load", raw.get("train_load")),
                non_negative=True,
            ),
            "recover_time": _optional_number(
                value.get("recover_time", raw.get("recover_time")),
                positive_only=True,
            ),
            "train_effect": _optional_number(
                value.get("train_effect", raw.get("train_effect")),
                non_negative=True,
            ),
            "anaerobic_train_effect": _optional_number(
                value.get("anaerobic_train_effect", raw.get("anaerobic_train_effect")),
                non_negative=True,
            ),
            "training_experience": value.get(
                "training_experience", raw.get("training_experience")
            ),
            "vitality": _optional_number(
                value.get("vitality", raw.get("vitality")),
                non_negative=True,
            ),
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
        start_epoch = _epoch_seconds(record.get("start_time"))
        end_epoch = _epoch_seconds(record.get("end_time"))
        source_record_id = record.get("source_record_id")
        if (
            start_epoch is None
            or end_epoch is None
            or start_epoch < MIN_VALID_RECORD_EPOCH
            or end_epoch < MIN_VALID_RECORD_EPOCH
            or end_epoch <= start_epoch
            or source_record_id in (None, "")
        ):
            continue
        raw_duration = record.get("duration")
        duration_s = _optional_number(raw_duration, positive_only=True)
        if raw_duration is not None and duration_s is None:
            continue
        start_at = _epoch_iso(start_epoch)
        end_at = _epoch_iso(end_epoch)
        if start_at is None or end_at is None:
            continue
        raw_value = record.get("raw_value") if isinstance(record.get("raw_value"), dict) else {}
        vo2_max = _optional_number(
            record.get("vo2_max") if record.get("vo2_max") is not None else raw_value.get("vo2_max"),
            positive_only=True,
        )
        total_calories = _optional_number(record.get("total_calories"), positive_only=True)
        activity_calories = _optional_number(record.get("activity_calories"), positive_only=True)
        calories = _optional_number(record.get("calories"), positive_only=True)
        if calories is None:
            calories = total_calories if total_calories is not None else activity_calories
        raw_payload: dict[str, Any] = {
            "sport_type_code": record.get("sport_type_code"),
            "sport_type": record.get("sport_type"),
            "category": record.get("category"),
            "sid": record.get("sid"),
            "zone_name": record.get("zone_name"),
            "zone_offset": record.get("zone_offset"),
            "total_calories_kcal": total_calories,
            "activity_calories_kcal": activity_calories,
            "avg_pace": _optional_number(record.get("avg_pace"), positive_only=True),
            "recover_time_code": _optional_number(record.get("recover_time"), positive_only=True),
            "train_effect": _optional_number(record.get("train_effect"), non_negative=True),
            "anaerobic_train_effect": _optional_number(
                record.get("anaerobic_train_effect"),
                non_negative=True,
            ),
            "training_experience": record.get("training_experience"),
            "vitality": _optional_number(record.get("vitality"), non_negative=True),
        }
        for field in _POSITIVE_ONLY_WORKOUT_FIELDS:
            raw_field = record.get(field)
            if raw_field is None:
                raw_field = raw_value.get(field)
            parsed = _parse_extended_workout_field(field, raw_field)
            if parsed is not None:
                raw_payload[field] = parsed
        for target_field, aliases in _ALTITUDE_ALIAS_FIELDS:
            parsed = _optional_number(record.get(target_field), positive_only=True)
            if parsed is None:
                parsed = _pick_positive_alias(raw_value, None, aliases)
            if parsed is not None:
                raw_payload[target_field] = parsed

        hr_zones = record.get("hr_zone_durations")
        if isinstance(hr_zones, dict):
            cleaned_zones = {
                str(zone_key): parsed
                for zone_key, zone_val in hr_zones.items()
                if (parsed := _optional_number(zone_val, positive_only=True)) is not None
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
            "duration_s": duration_s,
            "distance_m": _optional_number(record.get("distance"), positive_only=True),
            "calories_kcal": calories,
            "avg_hr": _optional_number(
                record.get("avg_heart_rate"),
                positive_only=True,
                max_inclusive=250.0,
            ),
            "max_hr": _optional_number(
                record.get("max_heart_rate"),
                positive_only=True,
                max_inclusive=250.0,
            ),
            "min_hr": _optional_number(
                record.get("min_heart_rate"),
                positive_only=True,
                max_inclusive=250.0,
            ),
            "steps": _optional_number(record.get("steps"), positive_only=True),
            "vo2_max": vo2_max,
            "training_load": _optional_number(record.get("training_load"), non_negative=True),
            # Preserve the raw recovery code until its unit is verified.
            "recovery_min": None,
            "route": None,
            "raw": raw_payload,
        })
    return rows
