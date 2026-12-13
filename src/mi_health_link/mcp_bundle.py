from __future__ import annotations

from datetime import datetime, timezone
from statistics import fmean
from typing import Any, Callable

from .mcp_coverage import (
    classify_coverage,
    ranges_cover_window,
    successful_range_check_at_or_after,
)
from .metric_mapping import TEMPERATURE_TREND_STATUS_NAMES


SYNC_POLICIES = {"never", "if_needed", "always"}
QUERY_MODES = {"summary", "series", "smart"}
NUMERIC_FIELDS = {
    "heart_rate": "bpm",
    "glucose": "glucose_mmol_l",
    "pai": "total_pai",
    "resting_heart_rate": "bpm",
    "running_ability_index": "running_ability_index",
    "spo2": "percent",
    "training_load": "current_day_train_load",
    "vitality": "latest_accumulated_vitality",
    "weight": "weight_kg",
    "single_temperature": "skin_temperature_c",
}
NUMERIC_FIELD_ALIASES: dict[str, tuple[str, tuple[str, ...]]] = {
    "single_heart_rate": ("heart_rate_bpm", ("heart_rate_bpm", "bpm")),
    "single_spo2": ("spo2_percent", ("spo2_percent", "spo2")),
    "single_stress": ("stress", ("stress",)),
    "body_momentum": ("body_momentum", ("body_momentum",)),
    "light_sensitivity_value": ("light_sensitivity_value", ("light_sensitivity_value",)),
    "max_heart_rate": ("heart_rate_bpm", ("heart_rate_bpm", "bpm")),
    "min_heart_rate": ("heart_rate_bpm", ("heart_rate_bpm", "bpm")),
}
_SENSITIVE_SUMMARY_KEYS = frozenset({
    "sid",
    "user_id",
    "userid",
    "c_user_id",
    "uid",
    "device_id",
    "did",
    "mac",
    "mac_address",
    "token",
    "service_token",
    "pass_token",
    "ssecurity",
    "obj_key",
    "obj_name",
    "url",
    "download_url",
    "pdf_url",
    "file_url",
    "image_url",
    "raw_item",
    "watermark",
    "name",
    "real_name",
    "phone",
    "email",
    "id_card",
    "address",
    "location",
    "lat",
    "lng",
    "latitude",
    "longitude",
})
_FREE_TEXT_SUMMARY_KEYS = frozenset({
    "note",
    "notes",
    "remark",
    "remarks",
    "content",
    "text",
    "diary",
    "comment",
    "comments",
    "memo",
    "description",
})
_VERBOSE_LIST_SUMMARY_KEYS = frozenset({
    "items",
    "segments",
    "samples",
    "segment_details",
    "waveform",
    "ecg_data",
    "raw_data",
    "points",
    "signal",
    "wave",
})


class HealthBundleService:
    """Read multiple normalized health metrics with optional one-shot refresh."""

    def __init__(self, *, reader: Any, sync_runner: Callable[[], dict[str, object]]) -> None:
        self.reader = reader
        self.sync_runner = sync_runner

    def _coverage(self, query: dict[str, Any]) -> dict[str, Any]:
        metric = str(query["metric"])
        start_at = str(query["start_at"])
        end_at = str(query["end_at"])
        local = self.reader.coverage(metric, start_at=start_at, end_at=end_at)
        source_checked_at = None
        sync_failed = False
        if hasattr(self.reader, "source_check"):
            persisted = self.reader.source_check(metric)
            if isinstance(persisted, dict):
                checked_at = persisted.get("source_checked_at")
                if isinstance(checked_at, str):
                    source_checked_at = checked_at
                sync_failed = persisted.get("source_check_status") == "failed"
        checks: list[dict[str, Any]] = []
        if hasattr(self.reader, "range_checks"):
            loaded = self.reader.range_checks(metric, start_at=start_at, end_at=end_at)
            if isinstance(loaded, list):
                checks = [row for row in loaded if isinstance(row, dict)]
        range_complete = ranges_cover_window(checks, start_at, end_at)
        if (
            sync_failed
            and range_complete
            and successful_range_check_at_or_after(checks, source_checked_at)
        ):
            sync_failed = False
        result = classify_coverage(
            metric=metric,
            start_at=start_at,
            end_at=end_at,
            count=int(local.get("count") or 0),
            first_at=local.get("first_at") if isinstance(local.get("first_at"), str) else None,
            latest_at=local.get("latest_at") if isinstance(local.get("latest_at"), str) else None,
            source_checked_at=source_checked_at,
            sync_failed=sync_failed,
            range_checked_complete=range_complete,
        )
        if checks:
            result["checked_ranges"] = checks
        return result

    @staticmethod
    def _should_sync(coverage: dict[str, Any]) -> bool:
        status = coverage.get("status")
        if status in {"not_synced", "partial", "sync_failed"}:
            return True
        if status != "source_empty":
            return False
        if coverage.get("range_checked_complete") is True:
            return False
        next_recheck = coverage.get("next_recheck_at")
        if not isinstance(next_recheck, str):
            return True
        try:
            when = datetime.fromisoformat(next_recheck.replace("Z", "+00:00"))
        except ValueError:
            return True
        if when.tzinfo is None:
            when = when.replace(tzinfo=timezone.utc)
        return when <= datetime.now(timezone.utc)

    @staticmethod
    def _nested_numeric(row: dict[str, Any], field: str) -> float | None:
        direct = row.get(field)
        if isinstance(direct, (int, float)) and not isinstance(direct, bool):
            return float(direct)
        for container_name in ("metrics", "value"):
            container = row.get(container_name)
            if isinstance(container, dict):
                value = container.get(field)
                if isinstance(value, (int, float)) and not isinstance(value, bool):
                    return float(value)
        return None

    @staticmethod
    def _nested_numeric_any(row: dict[str, Any], *fields: str) -> float | None:
        for field in fields:
            value = HealthBundleService._nested_numeric(row, field)
            if value is not None:
                return value
        return None

    @staticmethod
    def _sanitize_value(
        value: Any,
        *,
        redact_free_text: bool = False,
        strip_large_lists: bool = True,
        depth: int = 0,
    ) -> Any:
        if depth > 4:
            return None
        if isinstance(value, dict):
            cleaned: dict[str, Any] = {}
            for raw_key, item in value.items():
                key = str(raw_key)
                lower = key.lower()
                if lower in _SENSITIVE_SUMMARY_KEYS:
                    continue
                if redact_free_text and lower in _FREE_TEXT_SUMMARY_KEYS:
                    continue
                if strip_large_lists and lower in _VERBOSE_LIST_SUMMARY_KEYS and isinstance(item, list):
                    cleaned[f"{key}_count"] = len(item)
                    continue
                sanitized_item = HealthBundleService._sanitize_value(
                    item,
                    redact_free_text=redact_free_text,
                    strip_large_lists=strip_large_lists,
                    depth=depth + 1,
                )
                if sanitized_item is not None or item is None:
                    cleaned[key] = sanitized_item
            return cleaned
        if isinstance(value, list):
            if strip_large_lists and len(value) > 10:
                return None
            return [
                HealthBundleService._sanitize_value(
                    item,
                    redact_free_text=redact_free_text,
                    strip_large_lists=strip_large_lists,
                    depth=depth + 1,
                )
                for item in value
            ]
        return value

    @staticmethod
    def _sanitize_summary_record(
        record: dict[str, Any],
        *,
        redact_free_text: bool = False,
        strip_large_lists: bool = True,
    ) -> dict[str, Any]:
        sanitized = HealthBundleService._sanitize_value(
            record,
            redact_free_text=redact_free_text,
            strip_large_lists=strip_large_lists,
        )
        return sanitized if isinstance(sanitized, dict) else {}

    @staticmethod
    def _dedupe_records_by_key(
        records: list[dict[str, Any]],
        key_fn: Callable[[dict[str, Any], int], str],
        *,
        prefer_watch: bool = False,
    ) -> tuple[list[dict[str, Any]], int]:
        chosen: dict[str, dict[str, Any]] = {}
        duplicates_removed = 0
        for index, row in enumerate(records):
            dedupe_key = key_fn(row, index)
            existing = chosen.get(dedupe_key)
            if existing is None:
                chosen[dedupe_key] = row
                continue
            duplicates_removed += 1
            if prefer_watch:
                existing_phone = str(existing.get("sid") or "").startswith("hlth.gen_")
                candidate_phone = str(row.get("sid") or "").startswith("hlth.gen_")
                if existing_phone and not candidate_phone:
                    chosen[dedupe_key] = row
                    continue
                if not existing_phone and candidate_phone:
                    continue
            existing_updated = str(existing.get("source_updated_at") or "")
            candidate_updated = str(row.get("source_updated_at") or "")
            if candidate_updated >= existing_updated:
                chosen[dedupe_key] = row
        ordered = sorted(
            chosen.values(),
            key=lambda row: str(row.get("measured_at") or row.get("start_at") or ""),
        )
        return ordered, duplicates_removed

    @staticmethod
    def _has_free_text_notes(records: list[dict[str, Any]]) -> bool:
        def walk(obj: Any, depth: int = 0) -> bool:
            if depth > 4:
                return False
            if isinstance(obj, dict):
                for key, val in obj.items():
                    if str(key).lower() in _FREE_TEXT_SUMMARY_KEYS:
                        if isinstance(val, str) and val.strip():
                            return True
                        if isinstance(val, list) and any(
                            isinstance(x, str) and x.strip() for x in val
                        ):
                            return True
                    elif walk(val, depth + 1):
                        return True
            elif isinstance(obj, list):
                return any(walk(item, depth + 1) for item in obj)
            return False

        return any(walk(row) for row in records)

    @staticmethod
    def _steps_summary(records: list[dict[str, Any]]) -> dict[str, Any]:
        chosen: dict[str, dict[str, Any]] = {}
        duplicates_removed = 0
        for index, row in enumerate(records):
            timestamp = str(row.get("measured_at") or f"__row_{index}")
            current = chosen.get(timestamp)
            if current is None:
                chosen[timestamp] = row
                continue
            duplicates_removed += 1
            current_phone = str(current.get("sid") or "").startswith("hlth.gen_")
            candidate_phone = str(row.get("sid") or "").startswith("hlth.gen_")
            if current_phone and not candidate_phone:
                chosen[timestamp] = row

        resolved = sorted(chosen.values(), key=lambda row: str(row.get("measured_at") or ""))
        steps = sum(HealthBundleService._nested_numeric(row, "steps") or 0 for row in resolved)
        distance = sum(HealthBundleService._nested_numeric(row, "distance") or 0 for row in resolved)
        calories = sum(HealthBundleService._nested_numeric(row, "calories") or 0 for row in resolved)
        return {
            "count": len(resolved),
            "raw_count": len(records),
            "latest_record": resolved[-1] if resolved else None,
            "steps": int(round(steps)),
            "distance_m": int(round(distance)),
            "calories_kcal": calories,
            "source_resolution": {
                "policy": "watch_over_phone_same_timestamp",
                "duplicates_removed": duplicates_removed,
            },
        }

    @staticmethod
    def _sleep_summary(records: list[dict[str, Any]]) -> dict[str, Any]:
        by_start: dict[str, dict[str, Any]] = {}
        for index, row in enumerate(records):
            start = str(row.get("start_at") or f"__row_{index}")
            existing = by_start.get(start)
            if existing is None:
                by_start[start] = row
                continue

            def quality(candidate: dict[str, Any]) -> tuple[int, str]:
                raw = candidate.get("raw")
                metrics = raw.get("metrics") if isinstance(raw, dict) else None
                incomplete = bool(metrics.get("is_incomplete")) if isinstance(metrics, dict) else False
                return (0 if incomplete else 1, str(candidate.get("end_at") or ""))

            if quality(row) > quality(existing):
                by_start[start] = row

        sessions = sorted(by_start.values(), key=lambda row: str(row.get("start_at") or ""))
        total_minutes = 0.0
        incomplete_count = 0
        for row in sessions:
            raw = row.get("raw")
            metrics = raw.get("metrics") if isinstance(raw, dict) else None
            if not isinstance(metrics, dict):
                continue
            value = metrics.get("total_sleep_seconds")
            if isinstance(value, (int, float)):
                total_minutes += float(value)
            if metrics.get("is_incomplete") is True:
                incomplete_count += 1

        return {
            "count": len(sessions),
            "session_count": len(sessions),
            "raw_session_count": len(records),
            "total_sleep_minutes": int(round(total_minutes)),
            "incomplete_session_count": incomplete_count,
            "latest_session": sessions[-1] if sessions else None,
        }

    @staticmethod
    def _temperature_trend_summary(records: list[dict[str, Any]]) -> dict[str, Any]:
        summary: dict[str, Any] = {
            "count": len(records),
            "can_substitute_raw_temperature_file": False,
        }
        if not records:
            return summary
        latest = records[-1]
        summary["latest_record"] = latest
        baseline = HealthBundleService._nested_numeric(latest, "baseline_c")
        base_temperature = HealthBundleService._nested_numeric(latest, "base_temperature_c")
        latest_delta = HealthBundleService._nested_numeric(latest, "temperature_delta_c")
        status = HealthBundleService._nested_numeric(latest, "status_code")
        if baseline is not None:
            summary["latest_baseline_c"] = baseline
        if base_temperature is not None:
            summary["latest_base_temperature_c"] = base_temperature
        if latest_delta is not None:
            summary["latest_delta_c"] = latest_delta
        if status is not None:
            status_int = int(status)
            summary["status_code"] = status_int
            status_label = TEMPERATURE_TREND_STATUS_NAMES.get(status_int)
            if status_label is not None:
                summary["status"] = status_label
        deltas = [
            value
            for row in records
            if (value := HealthBundleService._nested_numeric(row, "temperature_delta_c")) is not None
        ]
        if deltas:
            summary["delta_min_c"] = min(deltas)
            summary["delta_max_c"] = max(deltas)
            summary["delta_avg_c"] = fmean(deltas)
        return summary

    @staticmethod
    def _temperature_characteristic_summary(records: list[dict[str, Any]]) -> dict[str, Any]:
        summary: dict[str, Any] = {
            "count": len(records),
            "raw_temperature_file_synced": False,
        }
        if not records:
            return summary
        summary["latest_record"] = records[-1]
        has_beyond_time = False
        for row in records:
            for container_name in ("value", "metrics"):
                container = row.get(container_name)
                if not isinstance(container, dict):
                    continue
                for field in container:
                    if field in {"time", "measurement_time", "unmapped"}:
                        continue
                    has_beyond_time = True
                    break
                unmapped = container.get("unmapped")
                if isinstance(unmapped, dict) and unmapped:
                    has_beyond_time = True
        summary["has_payload_beyond_time"] = has_beyond_time
        return summary

    @staticmethod
    def _diet_summary(records: list[dict[str, Any]]) -> dict[str, Any]:
        summary: dict[str, Any] = {
            "count": len(records),
            "meal_count": len(records),
            "food_item_count": sum(
                len(row.get("diet_food_items") or [])
                for row in records
                if isinstance(row.get("diet_food_items"), list)
            ),
        }
        for field, output in (
            ("total_calorie_kcal", "total_calories_kcal"),
            ("total_protein_g", "total_protein_g"),
            ("total_carbohydrate_g", "total_carbohydrate_g"),
            ("total_fat_g", "total_fat_g"),
        ):
            values = [
                row.get(field)
                for row in records
                if isinstance(row.get(field), (int, float))
                and not isinstance(row.get(field), bool)
            ]
            if values:
                summary[output] = sum(values)
        if records:
            summary["latest_record"] = records[-1]
        return summary

    @staticmethod
    def _abnormal_heartbeat_summary(records: list[dict[str, Any]]) -> dict[str, Any]:
        total_seconds = 0
        for row in records:
            start = HealthBundleService._nested_numeric(row, "start_time")
            end = HealthBundleService._nested_numeric(row, "end_time")
            if start is not None and end is not None and end >= start:
                total_seconds += int(round(end - start))
        return {
            "count": len(records),
            "event_count": len(records),
            "total_event_seconds": total_seconds,
            "latest_event": records[-1] if records else None,
            "interpretation": "observed_events_only",
        }

    @staticmethod
    def _calories_summary(records: list[dict[str, Any]]) -> dict[str, Any]:
        values = [
            value
            for row in records
            if (value := HealthBundleService._nested_numeric(row, "calories"))
            is not None
        ]
        summary: dict[str, Any] = {
            "count": len(records),
            "calories_kcal": sum(values),
        }
        if records:
            summary["latest_record"] = records[-1]
        return summary

    @staticmethod
    def _valid_stand_summary(records: list[dict[str, Any]]) -> dict[str, Any]:
        return {
            "count": len(records),
            "stand_period_count": len(records),
            "latest_record": records[-1] if records else None,
        }

    @staticmethod
    def _intensity_summary(records: list[dict[str, Any]]) -> dict[str, Any]:
        return {
            "count": len(records),
            "active_minutes": len(records),
            "latest_record": records[-1] if records else None,
        }

    @staticmethod
    def _workout_summary(records: list[dict[str, Any]]) -> dict[str, Any]:
        def total(field: str) -> float:
            return sum(
                value
                for row in records
                if (value := HealthBundleService._nested_numeric(row, field)) is not None
            )

        duration_seconds = total("duration_s")
        distance_m = total("distance_m")
        calories_kcal = total("calories_kcal")
        return {
            "count": len(records),
            "workout_count": len(records),
            "total_duration_minutes": duration_seconds / 60,
            "total_distance_m": distance_m,
            "total_calories_kcal": calories_kcal,
            "latest_workout": records[-1] if records else None,
        }

    @staticmethod
    def _heart_rate_alert_summary(metric: str, records: list[dict[str, Any]]) -> dict[str, Any]:
        def event_key(row: dict[str, Any], index: int) -> str:
            start = HealthBundleService._nested_numeric(row, "start_time")
            end = HealthBundleService._nested_numeric(row, "end_time")
            if start is not None and end is not None:
                return f"{int(start)}:{int(end)}"
            return str(row.get("measured_at") or row.get("source_record_id") or f"__row_{index}")

        resolved, duplicates_removed = HealthBundleService._dedupe_records_by_key(
            records,
            event_key,
        )
        total_seconds = 0
        sample_bpms: list[float] = []
        for row in resolved:
            start = HealthBundleService._nested_numeric(row, "start_time")
            end = HealthBundleService._nested_numeric(row, "end_time")
            if start is not None and end is not None and end >= start:
                total_seconds += int(round(end - start))
            for container_name, list_key, val_keys in (
                ("metrics", "samples", ("bpm", "value")),
                ("value", "items", ("value", "bpm")),
            ):
                container = row.get(container_name)
                if not isinstance(container, dict):
                    continue
                samples = container.get(list_key)
                if not isinstance(samples, list):
                    continue
                found_here = False
                for sample in samples:
                    if not isinstance(sample, dict):
                        continue
                    for vk in val_keys:
                        val = sample.get(vk)
                        if isinstance(val, (int, float)) and not isinstance(val, bool):
                            sample_bpms.append(float(val))
                            found_here = True
                            break
                if found_here:
                    break

        summary: dict[str, Any] = {
            "count": len(resolved),
            "raw_count": len(records),
            "event_count": len(resolved),
            "duplicates_removed": duplicates_removed,
            "total_event_seconds": total_seconds,
            "latest_event": (
                HealthBundleService._sanitize_summary_record(resolved[-1])
                if resolved
                else None
            ),
            "interpretation": "observed_events_only",
        }
        if resolved:
            threshold = HealthBundleService._nested_numeric_any(
                resolved[-1], "threshold_bpm", "threshold"
            )
            if threshold is not None:
                summary["latest_threshold_bpm"] = threshold
        if sample_bpms:
            if metric == "high_heart_rate":
                summary["peak_bpm"] = max(sample_bpms)
            else:
                summary["lowest_bpm"] = min(sample_bpms)
        return summary

    @staticmethod
    def _dynamic_summary(records: list[dict[str, Any]]) -> dict[str, Any]:
        def window_key(row: dict[str, Any], index: int) -> str:
            start = HealthBundleService._nested_numeric(row, "start_time")
            end = HealthBundleService._nested_numeric(row, "end_time")
            if start is not None and end is not None:
                return f"{int(start)}:{int(end)}"
            return str(row.get("measured_at") or f"__row_{index}")

        resolved, duplicates_removed = HealthBundleService._dedupe_records_by_key(
            records,
            window_key,
            prefer_watch=True,
        )
        steps = 0.0
        distance = 0.0
        calories = 0.0
        total_duration_seconds = 0
        type_counts: dict[str, int] = {}
        for row in resolved:
            steps += HealthBundleService._nested_numeric(row, "steps") or 0.0
            distance += HealthBundleService._nested_numeric(row, "distance") or 0.0
            calories += HealthBundleService._nested_numeric(row, "calories") or 0.0
            start = HealthBundleService._nested_numeric(row, "start_time")
            end = HealthBundleService._nested_numeric(row, "end_time")
            if start is not None and end is not None and end >= start:
                total_duration_seconds += int(round(end - start))
            type_code = HealthBundleService._nested_numeric_any(row, "activity_type_code", "type")
            if type_code is not None:
                key = str(int(type_code))
                type_counts[key] = type_counts.get(key, 0) + 1

        return {
            "count": len(resolved),
            "raw_count": len(records),
            "segment_count": len(resolved),
            "steps": int(round(steps)),
            "distance": int(round(distance)) if distance.is_integer() else round(distance, 6),
            "calories": int(round(calories)) if calories.is_integer() else round(calories, 6),
            "total_duration_seconds": total_duration_seconds,
            "type_counts": type_counts,
            "overlaps_with": ["steps", "calories"],
            "source_resolution": {
                "policy": "watch_over_phone_same_window",
                "duplicates_removed": duplicates_removed,
            },
            "latest_record": (
                HealthBundleService._sanitize_summary_record(resolved[-1])
                if resolved
                else None
            ),
        }

    @staticmethod
    def _watch_sleep_summary(metric: str, records: list[dict[str, Any]]) -> dict[str, Any]:
        def session_key(row: dict[str, Any], index: int) -> str:
            date_time = HealthBundleService._nested_numeric(row, "date_time")
            if metric == "watch_night_sleep":
                bedtime = HealthBundleService._nested_numeric(row, "bedtime")
                if date_time is not None and bedtime is not None:
                    return f"{int(date_time)}:{int(bedtime)}"
                if date_time is not None:
                    return str(int(date_time))
            return str(row.get("measured_at") or row.get("source_record_id") or f"__row_{index}")

        resolved, duplicates_removed = HealthBundleService._dedupe_records_by_key(
            records,
            session_key,
        )
        total_minutes = sum(
            HealthBundleService._nested_numeric_any(row, "duration_minutes", "duration") or 0.0
            for row in resolved
        )
        summary: dict[str, Any] = {
            "count": len(resolved),
            "session_count": len(resolved),
            "raw_session_count": len(records),
            "duplicates_removed": duplicates_removed,
            "total_duration_minutes": int(round(total_minutes)),
            "overlaps_with_sleep": True,
            "latest_session": (
                HealthBundleService._sanitize_summary_record(resolved[-1])
                if resolved
                else None
            ),
        }
        if metric == "watch_night_sleep":
            for out_field, aliases in (
                ("total_deep_minutes", ("deep_sleep_minutes", "sleep_deep_duration")),
                ("total_light_minutes", ("light_sleep_minutes", "sleep_light_duration")),
                ("total_rem_minutes", ("rem_sleep_minutes", "sleep_rem_duration")),
                ("total_awake_minutes", ("awake_minutes", "sleep_awake_duration")),
            ):
                total_stage = sum(
                    HealthBundleService._nested_numeric_any(row, *aliases) or 0.0
                    for row in resolved
                )
                summary[out_field] = int(round(total_stage))
            if resolved:
                total_score = HealthBundleService._nested_numeric(resolved[-1], "total_score")
                friendly_score = HealthBundleService._nested_numeric(resolved[-1], "friendly_score")
                if total_score is not None:
                    summary["latest_total_score"] = int(round(total_score))
                if friendly_score is not None:
                    summary["latest_friendly_score"] = int(round(friendly_score))
        return summary

    @staticmethod
    def _independent_sleep_summary(metric: str, records: list[dict[str, Any]]) -> dict[str, Any]:
        resolved, duplicates_removed = HealthBundleService._dedupe_records_by_key(
            records,
            lambda row, idx: str(
                row.get("source_record_id") or row.get("measured_at") or f"__row_{idx}"
            ),
        )
        redact_text = metric == "sleep_diary"
        summary: dict[str, Any] = {
            "count": len(resolved),
            "raw_count": len(records),
            "duplicates_removed": duplicates_removed,
            "counts_toward_sleep_duration": False,
            "latest_measured_at": (
                resolved[-1].get("measured_at") if resolved else None
            ),
            "latest_record": (
                HealthBundleService._sanitize_summary_record(
                    resolved[-1],
                    redact_free_text=redact_text,
                    strip_large_lists=True,
                )
                if resolved
                else None
            ),
        }
        if metric == "sleep_diary":
            summary["has_notes"] = HealthBundleService._has_free_text_notes(resolved)
        return summary

    @staticmethod
    def _special_medical_summary(metric: str, records: list[dict[str, Any]]) -> dict[str, Any]:
        resolved, duplicates_removed = HealthBundleService._dedupe_records_by_key(
            records,
            lambda row, idx: str(
                row.get("source_record_id") or row.get("measured_at") or f"__row_{idx}"
            ),
        )
        summary: dict[str, Any] = {
            "count": len(resolved),
            "raw_count": len(records),
            "duplicates_removed": duplicates_removed,
            "latest_measured_at": resolved[-1].get("measured_at") if resolved else None,
            "interpretation": "observed_records_only",
            "latest_record": (
                HealthBundleService._sanitize_summary_record(
                    resolved[-1],
                    redact_free_text=True,
                    strip_large_lists=True,
                )
                if resolved
                else None
            ),
        }
        if metric == "mc_blood_pressure" and resolved:
            for out_key, aliases in (
                ("latest_systolic", ("systolic", "sbp", "high_pressure")),
                ("latest_diastolic", ("diastolic", "dbp", "low_pressure")),
                ("latest_pulse", ("pulse", "bpm", "heart_rate")),
            ):
                val = HealthBundleService._nested_numeric_any(resolved[-1], *aliases)
                if val is not None:
                    summary[out_key] = val
        return summary

    @staticmethod
    def _aliased_numeric_summary(
        metric: str,
        records: list[dict[str, Any]],
        *,
        dedupe_by_day_or_time: bool = False,
    ) -> dict[str, Any]:
        canonical_field, aliases = NUMERIC_FIELD_ALIASES[metric]
        if dedupe_by_day_or_time:
            def row_key(row: dict[str, Any], index: int) -> str:
                date_time = HealthBundleService._nested_numeric(row, "date_time")
                if date_time is not None:
                    return str(int(date_time))
                return str(row.get("measured_at") or f"__row_{index}")

            resolved, duplicates_removed = HealthBundleService._dedupe_records_by_key(
                records,
                row_key,
            )
        else:
            resolved, duplicates_removed = HealthBundleService._dedupe_records_by_key(
                records,
                lambda row, idx: str(
                    row.get("source_record_id") or row.get("measured_at") or f"__row_{idx}"
                ),
            )

        summary: dict[str, Any] = {
            "count": len(resolved),
            "raw_count": len(records),
            "duplicates_removed": duplicates_removed,
        }
        if not resolved:
            return summary

        summary["latest_record"] = HealthBundleService._sanitize_summary_record(resolved[-1])
        values = [
            value
            for row in resolved
            if (value := HealthBundleService._nested_numeric_any(row, *aliases)) is not None
        ]
        if values:
            summary.update(
                {
                    "field": canonical_field,
                    "latest": values[-1],
                    "min": min(values),
                    "max": max(values),
                    "avg": fmean(values),
                }
            )
        return summary

    @staticmethod
    def _summary(metric: str, records: list[dict[str, Any]]) -> dict[str, Any]:
        if metric == "abnormal_heart_beat":
            return HealthBundleService._abnormal_heartbeat_summary(records)
        if metric in ("high_heart_rate", "low_heart_rate"):
            return HealthBundleService._heart_rate_alert_summary(metric, records)
        if metric == "dynamic":
            return HealthBundleService._dynamic_summary(records)
        if metric in ("watch_night_sleep", "watch_daytime_sleep"):
            return HealthBundleService._watch_sleep_summary(metric, records)
        if metric in ("sleep_animal", "sleep_diary", "sleep_wake_circle"):
            return HealthBundleService._independent_sleep_summary(metric, records)
        if metric in ("mc_ecg", "mc_blood_pressure"):
            return HealthBundleService._special_medical_summary(metric, records)
        if metric in NUMERIC_FIELD_ALIASES:
            return HealthBundleService._aliased_numeric_summary(
                metric,
                records,
                dedupe_by_day_or_time=metric in ("max_heart_rate", "min_heart_rate"),
            )
        if metric == "calories":
            return HealthBundleService._calories_summary(records)
        if metric == "diet":
            return HealthBundleService._diet_summary(records)
        if metric == "steps":
            return HealthBundleService._steps_summary(records)
        if metric == "intensity":
            return HealthBundleService._intensity_summary(records)
        if metric == "sleep":
            return HealthBundleService._sleep_summary(records)
        if metric == "temperature_trend":
            return HealthBundleService._temperature_trend_summary(records)
        if metric == "temperature_characteristic":
            return HealthBundleService._temperature_characteristic_summary(records)
        if metric == "valid_stand":
            return HealthBundleService._valid_stand_summary(records)
        if metric == "workout":
            return HealthBundleService._workout_summary(records)

        summary: dict[str, Any] = {"count": len(records)}
        if not records:
            return summary

        summary["latest_record"] = records[-1]
        numeric_field = NUMERIC_FIELDS.get(metric)
        if numeric_field is None and metric == "stress":
            numeric_field = "stress"
        if numeric_field is not None:
            values = [
                value
                for row in records
                if (value := HealthBundleService._nested_numeric(row, numeric_field)) is not None
            ]
            if values:
                summary.update(
                    {
                        "field": numeric_field,
                        "latest": values[-1],
                        "min": min(values),
                        "max": max(values),
                        "avg": fmean(values),
                    }
                )

        if metric == "weight":
            latest = records[-1]
            summary["latest_body_composition"] = {
                key: latest.get(key)
                for key in (
                    "measured_at",
                    "weight_kg",
                    "bmi",
                    "body_fat_pct",
                    "muscle_mass_kg",
                    "bone_mass_kg",
                    "body_water_pct",
                    "basal_metabolism_kcal",
                )
                if latest.get(key) is not None
            }
        return summary

    def _read(self, queries: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        results: list[dict[str, Any]] = []
        coverages: list[dict[str, Any]] = []
        for query in queries:
            metric = str(query["metric"])
            start_at = str(query["start_at"])
            end_at = str(query["end_at"])
            mode = str(query.get("mode") or "summary")
            if mode not in QUERY_MODES:
                raise ValueError("mode must be one of summary, series, smart")

            payload = self.reader.query_all(metric, start_at=start_at, end_at=end_at)
            records = payload.get("records") if isinstance(payload, dict) else []
            if not isinstance(records, list):
                records = []
            clean_records = [row for row in records if isinstance(row, dict)]
            coverage = self._coverage(query)
            coverages.append(coverage)

            item: dict[str, Any] = {
                "metric": metric,
                "start_at": start_at,
                "end_at": end_at,
                "mode": mode,
                "coverage": coverage,
            }
            if mode == "series":
                item["count"] = len(clean_records)
                item["records"] = clean_records
            else:
                item["summary"] = self._summary(metric, clean_records)
                if mode == "smart" and coverage.get("status") not in {"complete", "source_empty"}:
                    item["records"] = clean_records
            results.append(item)
        return results, coverages

    def get_bundle(
        self,
        queries: list[dict[str, Any]],
        *,
        sync_policy: str = "if_needed",
    ) -> dict[str, Any]:
        if sync_policy not in SYNC_POLICIES:
            raise ValueError("sync_policy must be one of never, if_needed, always")
        if not queries:
            raise ValueError("queries must contain at least one metric query")

        initial_results, coverages = self._read(queries)
        sync_needed = sync_policy == "always" or (
            sync_policy == "if_needed" and any(self._should_sync(row) for row in coverages)
        )
        if not sync_needed:
            return {
                "sync_policy": sync_policy,
                "sync": {"performed": False, "reason": None},
                "results": initial_results,
            }

        reason = "always" if sync_policy == "always" else "coverage"
        sync_result = self.sync_runner()
        final_results, _ = self._read(queries)
        return {
            "sync_policy": sync_policy,
            "sync": {"performed": True, "reason": reason, "result": sync_result},
            "results": final_results,
        }
