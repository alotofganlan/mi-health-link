from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
import json
import os
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo


SHANGHAI = ZoneInfo("Asia/Shanghai")
ALGO_CURSE_COMPATIBLE_APK_VERSION = "3.62.0"
DEFAULT_ALGO_CURSE_MAX_AGE_DAYS = 7
DEFAULT_ALGO_CURSE_CACHE_PATH = (
    Path.home() / ".local" / "state" / "mi-health-link" / "algo_curse_replay_cache.json"
)
REQUIRED_ROW_IDS = (0, 1, 2)
SLOT_NAMES: dict[int, str] = {0: "current", 1: "next", 2: "second"}
REQUIRED_INT_FIELDS = (
    "id",
    "startTime",
    "endTime",
    "ovulationTime",
    "cursePeriod",
    "menstrualPeriod",
    "status",
)
# Valid Unix-second bounds: [2000-01-01T00:00:00Z, 2100-01-01T00:00:00Z]
MIN_VALID_EPOCH_SECONDS = 946_684_800
MAX_VALID_EPOCH_SECONDS = 4_102_444_800
MILLISECOND_THRESHOLD = 10_000_000_000
MAX_ALGO_CURSE_FILE_BYTES = 1_048_576
NATIVE_REPLAY_SOURCE = "xiaomi_native_replay"
APP_EXPORT_SOURCE = "xiaomi_app_export"

_SAFE_METADATA_STR_KEYS = (
    "exported_at",
    "generated_at",
    "generated_day",
    "apk_version",
    "source",
    "cycle_settings_source",
    "cycle_settings_note",
    "cycle_days_source",
    "period_days_source",
    "cloud_setting_status",
    "cloud_setting_error",
    "timezone",
    "latest_temperature_characteristic_at",
    "latest_menstruation_at",
)
_SAFE_METADATA_INT_KEYS = (
    "as_of",
    "feature_count",
    "configured_cycle_days",
    "configured_period_days",
)
_SAFE_METADATA_BOOL_KEYS = (
    "cloud_setting_available",
    "prediction_enabled",
    "algo_prediction_enabled",
)


def resolve_algo_curse_file_env() -> str | None:
    """Read configured algo_curse cache/export path from environment."""
    for name in ("MI_HEALTH_ALGO_CURSE_FILE", "XIAOMI_ALGO_CURSE_FILE"):
        value = (os.getenv(name) or "").strip()
        if value:
            return value
    return None


def resolve_algo_curse_max_age_days_env() -> int:
    raw = (os.getenv("MI_HEALTH_ALGO_CURSE_MAX_AGE_DAYS") or "").strip()
    if not raw:
        return DEFAULT_ALGO_CURSE_MAX_AGE_DAYS
    try:
        parsed = int(raw)
    except ValueError as exc:
        raise ValueError("MI_HEALTH_ALGO_CURSE_MAX_AGE_DAYS must be an integer") from exc
    if parsed < 0:
        raise ValueError("MI_HEALTH_ALGO_CURSE_MAX_AGE_DAYS must be non-negative")
    return parsed


def _temporal_position(target: date | None, as_of: date) -> str | None:
    if target is None:
        return None
    if target < as_of:
        return "past"
    if target == as_of:
        return "today"
    return "future"


@dataclass(frozen=True)
class VerifiedAlgoCurseRow:
    row_id: int
    slot: str
    start_time: int
    end_time: int
    ovulation_time: int
    start_date: date
    end_date: date
    ovulation_date: date | None
    curse_period: int
    menstrual_period: int
    status: int

    def as_cycle_dict(
        self,
        *,
        as_of: date,
        origin: str = APP_EXPORT_SOURCE,
    ) -> dict[str, Any]:
        ovulation_iso = self.ovulation_date.isoformat() if self.ovulation_date else None
        fertile_window = (
            {
                "start": (self.ovulation_date - timedelta(days=5)).isoformat(),
                "end": (self.ovulation_date + timedelta(days=4)).isoformat(),
            }
            if self.ovulation_date
            else None
        )
        temporal = _temporal_position(self.ovulation_date, as_of)
        ovulation_kind: str | None = None
        if self.ovulation_date is not None:
            if self.row_id == 0 and self.ovulation_date < as_of:
                ovulation_kind = "algo_retrospective_or_past_estimate"
            else:
                ovulation_kind = "algo_predicted"
        return {
            "id": self.row_id,
            "slot": self.slot,
            "cycle_start": self.start_date.isoformat(),
            "predicted_period": {
                "start": self.start_date.isoformat(),
                "end": self.end_date.isoformat(),
            },
            "ovulation_date": ovulation_iso,
            "fertile_window": fertile_window,
            "source": origin,
            "kind": ovulation_kind,
            "temporal_position": temporal,
            "confirmed": False,
            "is_official_algo": True,
        }


def _is_strict_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _check_epoch_seconds(value: int, *, allow_zero_or_negative: bool = False) -> str | None:
    if value >= MILLISECOND_THRESHOLD or value <= -MILLISECOND_THRESHOLD:
        return "invalid_time_unit_milliseconds"
    if allow_zero_or_negative and value <= 0:
        return None
    if value < MIN_VALID_EPOCH_SECONDS or value > MAX_VALID_EPOCH_SECONDS:
        return "invalid_timestamp_range"
    return None


def _seconds_to_local_date(epoch_seconds: int, tz: ZoneInfo) -> date:
    return datetime.fromtimestamp(epoch_seconds, tz=tz).date()


def _parse_metadata_cache_day(metadata: Mapping[str, Any], tz: ZoneInfo) -> date | None:
    generated_day = metadata.get("generated_day")
    if isinstance(generated_day, str) and generated_day.strip():
        try:
            return date.fromisoformat(generated_day.strip())
        except ValueError:
            pass
    as_of_ts = metadata.get("as_of")
    if _is_strict_int(as_of_ts) and MIN_VALID_EPOCH_SECONDS <= int(as_of_ts) <= MAX_VALID_EPOCH_SECONDS:
        return _seconds_to_local_date(int(as_of_ts), tz)
    for key in ("generated_at", "exported_at"):
        raw = metadata.get(key)
        if isinstance(raw, str) and raw.strip():
            try:
                parsed = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
            except ValueError:
                try:
                    return date.fromisoformat(raw.strip())
                except ValueError:
                    continue
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=tz)
            return parsed.astimezone(tz).date()
    return None


def load_algo_curse_file(path: str | Path | None) -> dict[str, Any]:
    """Safely read a local algo_curse JSON cache or user-exported JSON file."""
    if path is None or not str(path).strip():
        return {
            "configured": False,
            "loaded": False,
            "reason": "algo_curse_not_configured",
            "rows": None,
            "metadata": {},
        }

    file_path = Path(str(path).strip())
    if not file_path.exists():
        return {
            "configured": True,
            "loaded": False,
            "reason": "algo_curse_file_not_found",
            "rows": None,
            "metadata": {},
        }
    if not file_path.is_file():
        return {
            "configured": True,
            "loaded": False,
            "reason": "algo_curse_not_regular_file",
            "rows": None,
            "metadata": {},
        }

    try:
        size = file_path.stat().st_size
    except OSError:
        return {
            "configured": True,
            "loaded": False,
            "reason": "algo_curse_file_unreadable",
            "rows": None,
            "metadata": {},
        }
    if size > MAX_ALGO_CURSE_FILE_BYTES:
        return {
            "configured": True,
            "loaded": False,
            "reason": "algo_curse_file_too_large",
            "rows": None,
            "metadata": {},
        }

    try:
        raw_text = file_path.read_text(encoding="utf-8")
        payload = json.loads(raw_text)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return {
            "configured": True,
            "loaded": False,
            "reason": "algo_curse_invalid_json",
            "rows": None,
            "metadata": {},
        }

    metadata: dict[str, Any] = {}
    if isinstance(payload, list):
        rows = payload
    elif isinstance(payload, dict):
        rows = payload.get("rows")
        if rows is None:
            rows = payload.get("algo_curse")
        if not isinstance(rows, list):
            return {
                "configured": True,
                "loaded": False,
                "reason": "algo_curse_missing_rows_list",
                "rows": None,
                "metadata": {},
            }
        for key in _SAFE_METADATA_STR_KEYS:
            value = payload.get(key)
            if isinstance(value, str) and value.strip():
                metadata[key] = value.strip()
        for key in _SAFE_METADATA_INT_KEYS:
            value = payload.get(key)
            if _is_strict_int(value):
                metadata[key] = int(value)
        for key in _SAFE_METADATA_BOOL_KEYS:
            value = payload.get(key)
            if isinstance(value, bool):
                metadata[key] = value
    else:
        return {
            "configured": True,
            "loaded": False,
            "reason": "algo_curse_invalid_root_type",
            "rows": None,
            "metadata": {},
        }

    return {
        "configured": True,
        "loaded": True,
        "reason": None,
        "rows": rows,
        "metadata": metadata,
    }


def validate_algo_curse_structure(
    rows: Sequence[Mapping[str, Any]],
    *,
    timezone: ZoneInfo = SHANGHAI,
) -> dict[str, Any]:
    """Validate structural integrity and Unix-second units of 3 algo_curse rows without checking status==0."""
    def invalid(reason: str, **details: Any) -> dict[str, Any]:
        out: dict[str, Any] = {"valid": False, "reason": reason}
        if details:
            out["details"] = details
        return out

    if not isinstance(rows, Sequence) or isinstance(rows, (str, bytes)):
        return invalid("algo_curse_invalid_rows_type")

    by_id: dict[int, VerifiedAlgoCurseRow] = {}
    statuses: dict[int, int] = {}

    for index, raw in enumerate(rows):
        if not isinstance(raw, Mapping):
            return invalid("algo_curse_invalid_row_type", row_index=index)
        missing = [field for field in REQUIRED_INT_FIELDS if field not in raw]
        if missing:
            return invalid("algo_curse_missing_fields", row_index=index, missing_fields=missing)
        non_int = [field for field in REQUIRED_INT_FIELDS if not _is_strict_int(raw[field])]
        if non_int:
            return invalid("algo_curse_non_integer_fields", row_index=index, fields=non_int)

        row_id = int(raw["id"])
        if row_id not in SLOT_NAMES:
            return invalid("algo_curse_unexpected_row_id", row_id=row_id)
        if row_id in by_id:
            return invalid("algo_curse_duplicate_row_id", row_id=row_id)

        status = int(raw["status"])
        statuses[row_id] = status
        start_time = int(raw["startTime"])
        end_time = int(raw["endTime"])
        ovulation_time = int(raw["ovulationTime"])
        curse_period = int(raw["cursePeriod"])
        menstrual_period = int(raw["menstrualPeriod"])

        allow_empty_times = status != 0
        for field_name, ts, allow_zero in (
            ("startTime", start_time, allow_empty_times),
            ("endTime", end_time, allow_empty_times),
            ("ovulationTime", ovulation_time, True),
        ):
            ts_error = _check_epoch_seconds(ts, allow_zero_or_negative=allow_zero)
            if ts_error is not None:
                return invalid(ts_error, row_id=row_id, field=field_name)

        start_date = _seconds_to_local_date(start_time, timezone) if start_time > 0 else date(1970, 1, 1)
        end_date = _seconds_to_local_date(end_time, timezone) if end_time > 0 else date(1970, 1, 1)
        ovulation_date = (
            _seconds_to_local_date(ovulation_time, timezone)
            if ovulation_time > 0
            else None
        )
        if status == 0:
            if end_date < start_date:
                return invalid(
                    "algo_curse_invalid_cycle_bounds",
                    row_id=row_id,
                    start_date=start_date.isoformat(),
                    end_date=end_date.isoformat(),
                )
            if curse_period <= 0 or menstrual_period <= 0 or curse_period > menstrual_period:
                return invalid(
                    "algo_curse_invalid_period_lengths",
                    row_id=row_id,
                    curse_period=curse_period,
                    menstrual_period=menstrual_period,
                )

        by_id[row_id] = VerifiedAlgoCurseRow(
            row_id=row_id,
            slot=SLOT_NAMES[row_id],
            start_time=start_time,
            end_time=end_time,
            ovulation_time=ovulation_time,
            start_date=start_date,
            end_date=end_date,
            ovulation_date=ovulation_date,
            curse_period=curse_period,
            menstrual_period=menstrual_period,
            status=status,
        )

    if set(by_id.keys()) != set(REQUIRED_ROW_IDS):
        return invalid("algo_curse_incomplete_rows", present_ids=sorted(by_id.keys()))

    return {"valid": True, "rows": by_id, "statuses": statuses}


def validate_algo_curse_rows(
    rows: Sequence[Mapping[str, Any]],
    *,
    as_of: date,
    recorded_starts: Sequence[date] = (),
    timezone: ZoneInfo = SHANGHAI,
    metadata: Mapping[str, Any] | None = None,
    max_age_days: int | None = DEFAULT_ALGO_CURSE_MAX_AGE_DAYS,
) -> dict[str, Any]:
    """Validate Xiaomi 3.62.0 algo_curse rows against schema, units, status, freshness, cycle, and as_of."""
    meta = dict(metadata) if isinstance(metadata, Mapping) else {}
    origin = (
        NATIVE_REPLAY_SOURCE
        if meta.get("source") == NATIVE_REPLAY_SOURCE
        else APP_EXPORT_SOURCE
    )

    def rejected(reason: str, **details: Any) -> dict[str, Any]:
        out: dict[str, Any] = {
            "valid": False,
            "reason": reason,
            "origin": origin,
            "compatible_apk_version": ALGO_CURSE_COMPATIBLE_APK_VERSION,
        }
        if meta:
            out["metadata"] = meta
        if details:
            out["details"] = details
        return out

    structural = validate_algo_curse_structure(rows, timezone=timezone)
    if not structural["valid"]:
        return rejected(str(structural["reason"]), **(structural.get("details") or {}))

    by_id: dict[int, VerifiedAlgoCurseRow] = structural["rows"]
    statuses: dict[int, int] = structural["statuses"]

    if any(by_id[i].status != 0 for i in REQUIRED_ROW_IDS):
        return rejected("algo_status_not_success", statuses=statuses)

    row0, row1, row2 = by_id[0], by_id[1], by_id[2]

    if not (
        row0.curse_period == row1.curse_period == row2.curse_period
        and row0.menstrual_period == row1.menstrual_period == row2.menstrual_period
    ):
        return rejected("algo_curse_inconsistent_period_metadata")

    if not (row0.start_date < row1.start_date < row2.start_date):
        return rejected(
            "algo_curse_non_monotonic_cycles",
            starts=[row0.start_date.isoformat(), row1.start_date.isoformat(), row2.start_date.isoformat()],
        )

    cache_day = _parse_metadata_cache_day(meta, timezone)
    if cache_day is not None and max_age_days is not None:
        age_days = (as_of - cache_day).days
        if age_days > max_age_days:
            return rejected(
                "algo_curse_cache_expired",
                cache_day=cache_day.isoformat(),
                as_of=as_of.isoformat(),
                age_days=age_days,
                max_age_days=max_age_days,
            )

    menstrual_period = row0.menstrual_period
    curse_period = row0.curse_period
    prediction_end_date = row2.start_date + timedelta(days=menstrual_period)

    sorted_starts = sorted(set(recorded_starts))
    latest_start = sorted_starts[-1] if sorted_starts else None

    if latest_start is not None:
        delta_days = (row0.start_date - latest_start).days
        if delta_days == 0:
            cycle_match = "exact_current_cycle"
            min_valid_as_of = row0.start_date
        elif delta_days < 0:
            return rejected(
                "cycle_mismatch_newer_period_recorded",
                algo_current_start=row0.start_date.isoformat(),
                latest_recorded_start=latest_start.isoformat(),
            )
        else:
            max_gap = max(menstrual_period + 15, 60)
            if delta_days > max_gap:
                return rejected(
                    "cycle_mismatch_gap_too_large",
                    algo_current_start=row0.start_date.isoformat(),
                    latest_recorded_start=latest_start.isoformat(),
                    gap_days=delta_days,
                )
            cycle_match = "upcoming_first_prediction_cycle"
            min_valid_as_of = latest_start
    else:
        cycle_match = "no_recorded_boundaries"
        min_valid_as_of = row0.start_date

    if as_of < min_valid_as_of or as_of > prediction_end_date:
        return rejected(
            "as_of_out_of_range",
            as_of=as_of.isoformat(),
            valid_start=min_valid_as_of.isoformat(),
            valid_end=prediction_end_date.isoformat(),
        )

    return {
        "valid": True,
        "reason": None,
        "origin": origin,
        "compatible_apk_version": ALGO_CURSE_COMPATIBLE_APK_VERSION,
        "cycle_match": cycle_match,
        "latest_recorded_start": latest_start.isoformat() if latest_start else None,
        "as_of": as_of.isoformat(),
        "cache_day": cache_day.isoformat() if cache_day else None,
        "prediction_end_date": prediction_end_date.isoformat(),
        "curse_period": curse_period,
        "menstrual_period": menstrual_period,
        "rows": {0: row0, 1: row1, 2: row2},
        "metadata": meta,
    }
