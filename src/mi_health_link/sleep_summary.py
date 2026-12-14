from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
import importlib
import math
from typing import Any
from zoneinfo import ZoneInfo


SHANGHAI_TZ = ZoneInfo("Asia/Shanghai")
LONG_SLEEP_MIN_MINUTES = 180
REGULARITY_WINDOW_DAYS = 7
REGULARITY_MIN_DAYS = 4
SECONDS_IN_DAY = 86400
SECONDS_IN_HALF_DAY = 43200
REGULARITY_MIN_IQR_FENCE_SECONDS = SECONDS_IN_HALF_DAY / 4  # 10800s = 3h


def _js_round(value: float) -> int:
    """JavaScript Math.round semantics (half toward +infinity)."""
    return int(math.floor(value + 0.5))


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _to_int(value: Any) -> int | None:
    if not _is_number(value):
        return None
    return _js_round(float(value))


def _to_non_negative_int(value: Any) -> int | None:
    parsed = _to_int(value)
    if parsed is None or parsed < 0:
        return None
    return parsed


def _parse_iso_epoch(value: Any) -> int | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=SHANGHAI_TZ)
    return int(parsed.timestamp())


def _format_hhmm(epoch_seconds: int, tz: ZoneInfo) -> str:
    return datetime.fromtimestamp(epoch_seconds, tz=tz).strftime("%H:%M")


def _format_iso(epoch_seconds: int, tz: ZoneInfo) -> str:
    return datetime.fromtimestamp(epoch_seconds, tz=tz).isoformat()


def _format_duration_zh(minutes: int) -> str:
    hours, mins = divmod(minutes, 60)
    return f"{hours} 小时 {mins} 分钟"


def _offset_sec_to_hhmm(offset_seconds: int) -> str:
    normalized = ((offset_seconds % SECONDS_IN_DAY) + SECONDS_IN_DAY) % SECONDS_IN_DAY
    hours = normalized // 3600
    minutes = (normalized % 3600) // 60
    return f"{hours:02d}:{minutes:02d}"


def compute_bed_offset(bedtime_epoch: int, tz: ZoneInfo = SHANGHAI_TZ) -> int:
    """Seconds since local midnight, wrapping times before 12:00 into [43200, 129600)."""
    local_dt = datetime.fromtimestamp(bedtime_epoch, tz=tz)
    midnight = local_dt.replace(hour=0, minute=0, second=0, microsecond=0)
    offset = bedtime_epoch - int(midnight.timestamp())
    if offset < SECONDS_IN_HALF_DAY:
        offset += SECONDS_IN_DAY
    return offset


def _linear_percentile(sorted_values: Sequence[float], ratio: float) -> float:
    index = (len(sorted_values) - 1) * ratio
    lower = math.floor(index)
    upper = math.ceil(index)
    if lower == upper:
        return float(sorted_values[lower])
    return float(
        sorted_values[lower]
        + (sorted_values[upper] - sorted_values[lower]) * (index - lower)
    )


def round_percents_to_sum_100(
    values: Sequence[float],
    tie_priority: Sequence[int] | None = None,
) -> list[int]:
    """Largest-remainder rounding at tenths precision (Skytree he-1821)."""
    count = len(values)
    if count == 0:
        return []
    floors: list[int] = []
    tenths: list[int] = []
    floor_sum = 0
    for value in values:
        scaled = _js_round(10.0 * value)
        base = scaled // 10
        floors.append(base)
        tenths.append(scaled % 10)
        floor_sum += base

    remainder = 100 - floor_sum
    if remainder <= 0 or remainder > count:
        return floors

    order = sorted(
        range(count),
        key=lambda idx: (
            -tenths[idx],
            tie_priority[idx] if tie_priority is not None else idx,
        ),
    )
    for idx in order[:remainder]:
        floors[idx] += 1
    return floors


def compute_stage_percentages(
    deep_minutes: int,
    light_minutes: int,
    rem_minutes: int,
) -> dict[str, Any]:
    """Compute stage display percentages matching Skytree he-1820/he-1821."""
    total = deep_minutes + light_minutes + rem_minutes
    if total <= 0:
        return {
            "method": "largest_remainder_tenths",
            "deep": None,
            "light": None,
            "rem": None,
            "exact": None,
        }
    exact_deep = deep_minutes / total * 100.0
    exact_light = light_minutes / total * 100.0
    exact_rem = rem_minutes / total * 100.0
    # Skytree he-1820 order: [rem, light, deep] with tie priority [1, 2, 0]
    # (deep wins ties first, then rem, then light).
    rem_pct, light_pct, deep_pct = round_percents_to_sum_100(
        [exact_rem, exact_light, exact_deep],
        [1, 2, 0],
    )
    return {
        "method": "largest_remainder_tenths",
        "deep": deep_pct,
        "light": light_pct,
        "rem": rem_pct,
        "exact": {
            "deep": round(exact_deep, 2),
            "light": round(exact_light, 2),
            "rem": round(exact_rem, 2),
        },
    }


def grade_sleep_score(score: int | None) -> dict[str, str] | None:
    """Map integer sleep score to Xiaomi Health quality level (Skytree he-1847)."""
    if score is None or isinstance(score, bool) or not isinstance(score, int) or score <= 0:
        return None
    if score >= 90:
        return {"level": "EXCELLENT", "short_label": "优", "title": "睡眠质量优"}
    if score >= 80:
        return {"level": "GOOD", "short_label": "良好", "title": "睡眠质量良好"}
    if score >= 60:
        return {"level": "FAIR", "short_label": "一般", "title": "睡眠质量一般"}
    return {"level": "POOR", "short_label": "有待提高", "title": "睡眠质量有待提高"}


def resolve_is_new_deep_algorithm(
    *,
    algorithm_version: int | None,
    has_rem: bool,
) -> bool:
    """Match Skytree he-1819 resolveIsNewSleepAlgorithm."""
    if algorithm_version is None:
        return bool(has_rem)
    return algorithm_version == 1


@dataclass(frozen=True)
class _ParsedSession:
    row: dict[str, Any]
    sleep_day: date
    bedtime_epoch: int
    wake_epoch: int
    duration_minutes: int
    deep_minutes: int | None
    light_minutes: int | None
    rem_minutes: int | None
    awake_minutes: int | None
    awake_count: int | None
    sleep_efficiency_percent: float | None
    sleep_trace_minutes: int | None
    is_incomplete: bool
    sleep_source: str
    device_priority: int
    has_stages: bool
    sleep_algorithm_version: int | None
    stored_score: int | None
    update_time: int
    avg_hr: float | None
    avg_spo2: float | None
    avg_hrv_ms: float | None
    breathing_rate_per_min: float | None
    breathing_score: int | None
    stored_evaluation_codes: dict[str, Any]

    @property
    def is_long_sleep(self) -> bool:
        return self.duration_minutes >= LONG_SLEEP_MIN_MINUTES

    @property
    def has_rem(self) -> bool:
        return self.rem_minutes is not None and self.rem_minutes > 0


def _infer_sleep_source_and_priority(
    raw: Mapping[str, Any],
    metrics: Mapping[str, Any],
    *,
    has_stages: bool,
) -> tuple[str, int]:
    sleep_source = str(raw.get("sleep_source") or "").strip().lower()
    sid = str(raw.get("sid") or "").strip()

    if sleep_source == "manual" or sid.lower() in {"manual", "manual_record"}:
        return "manual", 6
    if sleep_source == "watch":
        return "watch", 4
    if sleep_source == "band":
        return "band", 3
    if sleep_source in {"apple", "apple_watch", "third_party"}:
        return sleep_source, 2
    if sleep_source == "phone" or sid.startswith("hlth.gen_"):
        return "phone", 1

    segments = metrics.get("segments")
    if (
        isinstance(segments, list)
        and segments
        and all(isinstance(seg, Mapping) and seg.get("state") == 6 for seg in segments)
    ):
        return "phone", 1
    if has_stages:
        return "watch", 4
    return "unknown", 0


def _metric_duration_minutes(
    metrics: Mapping[str, Any],
    *keys: str,
) -> int | None:
    """Read a Xiaomi sleep duration field in minutes.

    Note: ``metric_mapping.SLEEP_FIELDS`` maps Xiaomi minute-valued sleep fields
    (``duration``, ``sleep_deep_duration``, etc.) under ``*_seconds`` keys.
    """
    for key in keys:
        value = metrics.get(key)
        parsed = _to_non_negative_int(value)
        if parsed is not None:
            return parsed
    return None


def _parse_sleep_row(row: Mapping[str, Any], tz: ZoneInfo) -> _ParsedSession | None:
    raw = row.get("raw")
    raw_dict = raw if isinstance(raw, Mapping) else {}
    metrics = raw_dict.get("metrics")
    metrics_dict = metrics if isinstance(metrics, Mapping) else {}

    bedtime_epoch = _to_int(metrics_dict.get("bedtime"))
    if bedtime_epoch is None:
        bedtime_epoch = _parse_iso_epoch(row.get("start_at"))
    wake_epoch = _to_int(metrics_dict.get("wake_time"))
    if wake_epoch is None:
        wake_epoch = _to_int(metrics_dict.get("wake_up_time"))
    if wake_epoch is None:
        wake_epoch = _parse_iso_epoch(row.get("end_at"))

    if bedtime_epoch is None or wake_epoch is None:
        return None
    if wake_epoch <= bedtime_epoch:
        return None

    # Always derive Shanghai sleep day from wake_epoch first so records with
    # missing zone_offset in storage still map to the true Shanghai sleep day.
    sleep_day = datetime.fromtimestamp(wake_epoch, tz=tz).date()

    deep_minutes = _metric_duration_minutes(
        metrics_dict, "deep_sleep_minutes", "deep_sleep_seconds", "sleep_deep_duration"
    )
    light_minutes = _metric_duration_minutes(
        metrics_dict, "light_sleep_minutes", "light_sleep_seconds", "sleep_light_duration"
    )
    rem_minutes = _metric_duration_minutes(
        metrics_dict, "rem_sleep_minutes", "rem_sleep_seconds", "sleep_rem_duration"
    )
    awake_minutes = _metric_duration_minutes(
        metrics_dict, "awake_minutes", "awake_seconds", "sleep_awake_duration"
    )
    awake_count = _to_non_negative_int(
        metrics_dict.get("awake_count")
        if metrics_dict.get("awake_count") is not None
        else metrics_dict.get("wake_count")
    )
    duration_minutes = _metric_duration_minutes(
        metrics_dict,
        "total_sleep_minutes",
        "total_sleep_seconds",
        "duration",
        "total_duration",
        "sleep_duration",
    )
    if duration_minutes is None:
        if any(v is not None for v in (deep_minutes, light_minutes, rem_minutes)):
            duration_minutes = (deep_minutes or 0) + (light_minutes or 0) + (rem_minutes or 0)
        else:
            duration_minutes = max(0, _js_round((wake_epoch - bedtime_epoch) / 60.0))

    if duration_minutes <= 0:
        return None

    has_stages = (
        (deep_minutes is not None and deep_minutes > 0)
        or (light_minutes is not None and light_minutes > 0)
        or (rem_minutes is not None and rem_minutes > 0)
    )
    sleep_source, device_priority = _infer_sleep_source_and_priority(
        raw_dict,
        metrics_dict,
        has_stages=has_stages,
    )

    sleep_eff_raw = metrics_dict.get("sleep_efficiency_percent")
    if sleep_eff_raw is None:
        sleep_eff_raw = metrics_dict.get("sleep_efficiency")
    sleep_eff = float(sleep_eff_raw) if _is_number(sleep_eff_raw) and float(sleep_eff_raw) > 0 else None

    trace_minutes = _metric_duration_minutes(
        metrics_dict, "sleep_trace_minutes", "sleep_trace_seconds", "sleep_trace_duration"
    )

    algo_raw = metrics_dict.get("sleep_algorithm_version")
    algo_version = _to_int(algo_raw) if algo_raw is not None else None

    score_raw = row.get("score")
    if score_raw is None:
        score_raw = metrics_dict.get("sleep_score")
    stored_score = _to_int(score_raw)
    if stored_score is not None and not (1 <= stored_score <= 100):
        stored_score = None

    update_time = _to_int(raw_dict.get("update_time")) or 0
    is_incomplete = bool(metrics_dict.get("is_incomplete") is True)

    avg_hr_raw = row.get("avg_hr")
    if avg_hr_raw is None:
        avg_hr_raw = metrics_dict.get("avg_sleep_heart_rate_bpm")
    avg_hr = float(avg_hr_raw) if _is_number(avg_hr_raw) and float(avg_hr_raw) > 0 else None

    avg_spo2_raw = row.get("avg_spo2")
    if avg_spo2_raw is None:
        avg_spo2_raw = metrics_dict.get("avg_sleep_spo2_percent")
    avg_spo2 = float(avg_spo2_raw) if _is_number(avg_spo2_raw) and float(avg_spo2_raw) > 0 else None

    avg_hrv_raw = row.get("avg_hrv_ms")
    if avg_hrv_raw is None:
        avg_hrv_raw = metrics_dict.get("avg_sleep_hrv_ms")
    avg_hrv_ms = float(avg_hrv_raw) if _is_number(avg_hrv_raw) and float(avg_hrv_raw) > 0 else None

    breath_raw = metrics_dict.get("breathing_rate_per_min")
    breathing_rate = float(breath_raw) if _is_number(breath_raw) and float(breath_raw) > 0 else None

    breath_score_raw = metrics_dict.get("breathing_score")
    breathing_score = _to_int(breath_score_raw) if _is_number(breath_score_raw) else None

    stored_codes: dict[str, Any] = {}
    for code_key in ("sleep_stage", "long_sleep_evaluation", "day_sleep_evaluation"):
        if metrics_dict.get(code_key) is not None:
            stored_codes[code_key] = metrics_dict[code_key]

    return _ParsedSession(
        row=dict(row),
        sleep_day=sleep_day,
        bedtime_epoch=bedtime_epoch,
        wake_epoch=wake_epoch,
        duration_minutes=duration_minutes,
        deep_minutes=deep_minutes,
        light_minutes=light_minutes,
        rem_minutes=rem_minutes,
        awake_minutes=awake_minutes,
        awake_count=awake_count,
        sleep_efficiency_percent=sleep_eff,
        sleep_trace_minutes=trace_minutes,
        is_incomplete=is_incomplete,
        sleep_source=sleep_source,
        device_priority=device_priority,
        has_stages=has_stages,
        sleep_algorithm_version=algo_version,
        stored_score=stored_score,
        update_time=update_time,
        avg_hr=avg_hr,
        avg_spo2=avg_spo2,
        avg_hrv_ms=avg_hrv_ms,
        breathing_rate_per_min=breathing_rate,
        breathing_score=breathing_score,
        stored_evaluation_codes=stored_codes,
    )


def _session_rank(session: _ParsedSession) -> tuple[int, int, int, int, int, int]:
    """Compare overlapping sessions (Skytree he-1554 aggregateDaySleep)."""
    return (
        session.device_priority,
        1 if session.has_stages else 0,
        session.duration_minutes,
        0 if session.is_incomplete else 1,
        session.wake_epoch,
        session.update_time,
    )


def _deduplicate_day_sessions(
    sessions: Sequence[_ParsedSession],
) -> tuple[list[_ParsedSession], int]:
    """Deduplicate overlapping sleep records within one Shanghai sleep day."""
    if not sessions:
        return [], 0
    if len(sessions) == 1:
        return [sessions[0]], 0

    ordered = sorted(
        sessions,
        key=lambda item: (
            -item.wake_epoch,
            -item.device_priority,
            -(1 if item.has_stages else 0),
            -item.duration_minutes,
            1 if item.is_incomplete else 0,
            item.bedtime_epoch,
        ),
    )

    kept: list[_ParsedSession] = []
    dropped_count = 0
    current = ordered[0]
    for candidate in ordered[1:]:
        if current.bedtime_epoch < candidate.wake_epoch:
            dropped_count += 1
            if _session_rank(candidate) > _session_rank(current):
                current = candidate
        else:
            kept.append(current)
            current = candidate
    kept.append(current)

    kept.sort(key=lambda item: (item.bedtime_epoch, item.wake_epoch))
    return kept, dropped_count


def _compute_regularity(
    *,
    target_day: date,
    daily_sessions: Mapping[date, Sequence[_ParsedSession]],
    tz: ZoneInfo,
) -> dict[str, Any]:
    """Compute 7-day bedtime regularity with IQR filtering (Skytree he-1857/he-1849)."""
    window_start = target_day - timedelta(days=REGULARITY_WINDOW_DAYS - 1)
    earliest_by_day: dict[date, int] = {}
    for offset in range(REGULARITY_WINDOW_DAYS):
        current_day = target_day - timedelta(days=offset)
        long_bedtimes = [
            session.bedtime_epoch
            for session in daily_sessions.get(current_day, ())
            if session.is_long_sleep and session.bedtime_epoch > 0
        ]
        if long_bedtimes:
            earliest_by_day[current_day] = min(long_bedtimes)

    base: dict[str, Any] = {
        "window_days": REGULARITY_WINDOW_DAYS,
        "window_start": window_start.isoformat(),
        "window_end": target_day.isoformat(),
        "required_days": REGULARITY_MIN_DAYS,
        "sample_days": len(earliest_by_day),
        "retained_days": 0,
        "filtered_outlier_days": 0,
        "missing_days": max(0, REGULARITY_MIN_DAYS - len(earliest_by_day)),
        "deviation_minutes": None,
        "direction": None,
        "bucket": None,
        "label": None,
        "label_type": None,
        "display_text": None,
        "average_bedtime_hhmm": None,
        "iqr_minutes": None,
    }

    if target_day not in earliest_by_day:
        return {
            **base,
            "status": "no_long_sleep_on_day",
            "reason": "no_long_sleep_on_target_day",
        }

    today_bedtime = earliest_by_day[target_day]
    prev_bedtimes = [
        earliest_by_day[day]
        for day in sorted(earliest_by_day.keys(), reverse=True)
        if day != target_day
    ]
    history_bedtimes = [today_bedtime, *prev_bedtimes]

    if len(history_bedtimes) < REGULARITY_MIN_DAYS:
        return {
            **base,
            "status": "insufficient_history",
            "reason": f"requires_{REGULARITY_MIN_DAYS}_long_sleep_days_in_7d_window",
        }

    today_offset = compute_bed_offset(today_bedtime, tz)
    all_offsets = [today_offset] + [compute_bed_offset(ts, tz) for ts in prev_bedtimes]

    iqr_seconds = 0.0
    retained = all_offsets
    if len(all_offsets) >= 3:
        sorted_offsets = sorted(all_offsets)
        q1 = _linear_percentile(sorted_offsets, 0.25)
        q3 = _linear_percentile(sorted_offsets, 0.75)
        iqr_seconds = q3 - q1
        fence = max(REGULARITY_MIN_IQR_FENCE_SECONDS, 1.5 * iqr_seconds)
        lower = q1 - fence
        upper = q3 + fence
        retained = [today_offset] + [
            value for value in all_offsets[1:] if lower <= value <= upper
        ]

    if len(retained) <= 1:
        avg_offset_sec = today_offset
        dev_min = 0
    else:
        avg_offset_sec = _js_round(sum(retained) / len(retained))
        diff_sec = today_offset - avg_offset_sec
        sign = 1 if diff_sec >= 0 else -1
        dev_min = sign * (abs(diff_sec) // 60)

    if -30 <= dev_min <= 30:
        bucket = "regular"
        label = "规律"
        label_type = "normal"
    elif dev_min > 120:
        bucket = "severe"
        label = "极不规律"
        label_type = "danger"
    else:
        bucket = "mild"
        label = "较不规律"
        label_type = "warning"

    abs_min = abs(dev_min)
    if abs_min == 0:
        direction = "on_time"
        display_text = "无偏差"
    else:
        hours, mins = divmod(abs_min, 60)
        if dev_min > 0:
            direction = "later"
            display_text = (
                f"晚 {hours} 小时 {mins} 分钟" if hours > 0 else f"晚 {mins} 分钟"
            )
        else:
            direction = "earlier"
            display_text = (
                f"早 {hours} 小时 {mins} 分钟" if hours > 0 else f"早 {mins} 分钟"
            )

    return {
        **base,
        "status": "available",
        "retained_days": len(retained),
        "filtered_outlier_days": len(all_offsets) - len(retained),
        "missing_days": 0,
        "deviation_minutes": dev_min,
        "direction": direction,
        "bucket": bucket,
        "label": label,
        "label_type": label_type,
        "display_text": display_text,
        "average_bedtime_hhmm": _offset_sec_to_hhmm(avg_offset_sec),
        "iqr_minutes": round(iqr_seconds / 60.0, 2),
        "reason": None,
    }


def _judge_deep_percent(deep_percent: int, is_new_deep_algorithm: bool) -> str:
    high_threshold = 20 if is_new_deep_algorithm else 40
    low_threshold = 15 if is_new_deep_algorithm else 20
    if deep_percent > high_threshold:
        return "high"
    if deep_percent >= low_threshold:
        return "normal"
    return "low"


def _judge_efficiency_percent(efficiency_percent: int) -> str:
    return "normal" if efficiency_percent >= 85 else "low"


def _build_factor_evaluations(
    *,
    total_sleep_minutes: int | None,
    bedtime_epoch: int | None,
    stage_percents: Mapping[str, Any],
    awake_count: int | None,
    efficiency_percent: int | None,
    regularity: Mapping[str, Any],
    is_high_accuracy: bool,
    has_long_sleep: bool,
    is_new_deep_algorithm: bool,
    tz: ZoneInfo,
) -> dict[str, dict[str, Any]]:
    """Build Skytree-verified support factor labels and descriptions (he-1849/he-1850)."""

    def strip_labels(item: dict[str, Any]) -> dict[str, Any]:
        return {
            **item,
            "label": None,
            "label_key": None,
            "label_type": None,
            "description": None,
        }

    # 1. duration
    if total_sleep_minutes is None:
        duration_factor: dict[str, Any] = {
            "title": "睡眠总时长",
            "value": None,
            "label": None,
            "label_key": None,
            "label_type": None,
            "description": None,
        }
    else:
        value_str = _format_duration_zh(total_sleep_minutes)
        if total_sleep_minutes < 360:
            duration_factor = {
                "title": "睡眠总时长",
                "value": value_str,
                "label": "偏低",
                "label_key": "low",
                "label_type": "danger",
                "description": "表明“睡眠总时长”偏低，属于睡眠不足，可能导致疲劳和健康风险。",
            }
        elif total_sleep_minutes < 420:
            duration_factor = {
                "title": "睡眠总时长",
                "value": value_str,
                "label": "略低",
                "label_key": "slightlyLow",
                "label_type": "warning",
                "description": "表明“睡眠总时长”略低于成人推荐水平，可能对一些人来说稍显不足，影响日间功能。",
            }
        elif total_sleep_minutes <= 540:
            duration_factor = {
                "title": "睡眠总时长",
                "value": value_str,
                "label": "正常",
                "label_key": "normal",
                "label_type": "normal",
                "description": "表明“睡眠总时长”正常，在公认的理想范围内，有利于身心恢复。",
            }
        elif total_sleep_minutes <= 600:
            duration_factor = {
                "title": "睡眠总时长",
                "value": value_str,
                "label": "略高",
                "label_key": "slightlyHigh",
                "label_type": "warning",
                "description": "表明“睡眠总时长”略高于正常值，可能适用于个别需求，但过多可能提示过度睡眠。",
            }
        else:
            duration_factor = {
                "title": "睡眠总时长",
                "value": value_str,
                "label": "偏高",
                "label_key": "high",
                "label_type": "danger",
                "description": "表明“睡眠总时长”偏高，属于过度睡眠范畴，建议留意是否与身体恢复的特殊需要或生活习惯有关，如果睡眠时长长期显著偏长，并伴有白天嗜睡、乏力、头晕等不适，建议结合自身感受，必要时咨询专业人士进行综合评估。",
            }
    if not (is_high_accuracy and has_long_sleep):
        duration_factor = strip_labels(duration_factor)

    # 2. onset
    if bedtime_epoch is None:
        onset_factor: dict[str, Any] = {
            "title": "入睡时间",
            "value": None,
            "label": None,
            "label_key": None,
            "label_type": None,
            "description": None,
        }
    else:
        dt = datetime.fromtimestamp(bedtime_epoch, tz=tz)
        hhmm = dt.strftime("%H:%M")
        hour_float = dt.hour + dt.minute / 60.0
        if hour_float >= 20.0 or hour_float == 0.0:
            onset_factor = {
                "title": "入睡时间",
                "value": hhmm,
                "label": "正常",
                "label_key": "normal",
                "label_type": "normal",
                "description": "表明“入睡时间”正常，符合人体生物钟的自然节律，有助于获得高质量睡眠。",
            }
        elif 0.0 < hour_float <= 1.0:
            onset_factor = {
                "title": "入睡时间",
                "value": hhmm,
                "label": "偏晚",
                "label_key": "onsetLate",
                "label_type": "warning",
                "description": "表明“入睡时间”偏晚于常规节律，建议尝试提前入睡，向自然生物钟靠近，有助于改善睡眠。",
            }
        elif 1.0 < hour_float <= 6.0:
            onset_factor = {
                "title": "入睡时间",
                "value": hhmm,
                "label": "过晚",
                "label_key": "onsetVeryLate",
                "label_type": "danger",
                "description": "表明“入睡时间”过晚，不利于身体恢复，尤其是长期入睡时间过晚对健康造成负面影响，建议尝试逐步提前入睡，恢复自然节律。",
            }
        else:
            onset_factor = {
                "title": "入睡时间",
                "value": hhmm,
                "label": None,
                "label_key": None,
                "label_type": None,
                "description": None,
            }
    if not (is_high_accuracy and has_long_sleep):
        onset_factor = strip_labels(onset_factor)

    # 3. deep
    deep_pct = stage_percents.get("deep")
    if deep_pct is None:
        deep_factor: dict[str, Any] = {
            "title": "深睡占比",
            "value": None,
            "label": None,
            "label_key": None,
            "label_type": None,
            "description": None,
        }
    else:
        deep_bucket = _judge_deep_percent(int(deep_pct), is_new_deep_algorithm)
        if deep_bucket == "high":
            deep_factor = {
                "title": "深睡占比",
                "value": f"{deep_pct}%",
                "label": "偏高",
                "label_key": "high",
                "label_type": "warning",
                "description": "表明“深睡占比”偏高，建议留意是否与运动量激增或长期欠睡后有关。如果深睡比例长期显著偏高，同时伴有白天嗜睡、乏力、打鼾严重等情况，建议结合自身感受，必要时咨询专业人士进行综合评估。",
            }
        elif deep_bucket == "normal":
            deep_factor = {
                "title": "深睡占比",
                "value": f"{deep_pct}%",
                "label": "正常",
                "label_key": "normal",
                "label_type": "normal",
                "description": "表明“深睡占比”正常，处于成年人理想的深度睡眠范围，有利于机体高效复原。",
            }
        else:
            deep_factor = {
                "title": "深睡占比",
                "value": f"{deep_pct}%",
                "label": "偏低",
                "label_key": "low",
                "label_type": "warning",
                "description": "表明“深睡占比”偏低，影响睡眠质量与身体修复。",
            }
    if not is_high_accuracy:
        deep_factor = strip_labels(deep_factor)

    # 4. awake
    if awake_count is None:
        awake_factor: dict[str, Any] = {
            "title": "清醒次数",
            "value": None,
            "label": None,
            "label_key": None,
            "label_type": None,
            "description": None,
        }
    elif awake_count <= 2:
        awake_factor = {
            "title": "清醒次数",
            "value": f"{awake_count} 次",
            "label": "正常",
            "label_key": "normal",
            "label_type": "normal",
            "description": "表明“清醒次数”正常，睡眠结构相对稳固，能够维持较好的睡眠连续性。",
        }
    else:
        awake_factor = {
            "title": "清醒次数",
            "value": f"{awake_count} 次",
            "label": "偏高",
            "label_key": "high",
            "label_type": "warning",
            "description": "表明“清醒次数”偏高，提示睡眠连续性可能受影响，建议留意睡前放松、减少干扰，逐步改善睡眠环境。",
        }
    if not is_high_accuracy:
        awake_factor = strip_labels(awake_factor)

    # 5. efficiency
    if efficiency_percent is None or not (is_high_accuracy and has_long_sleep):
        efficiency_factor: dict[str, Any] = {
            "title": "睡眠效率",
            "value": f"{efficiency_percent}%" if efficiency_percent is not None else None,
            "label": None,
            "label_key": None,
            "label_type": None,
            "description": None,
        }
    elif _judge_efficiency_percent(efficiency_percent) == "normal":
        efficiency_factor = {
            "title": "睡眠效率",
            "value": f"{efficiency_percent}%",
            "label": "正常",
            "label_key": "normal",
            "label_type": "normal",
            "description": "表明“睡眠效率”较高，卧床的大部分时间都处于有效睡眠中，有助于身体充分恢复。",
        }
    else:
        efficiency_factor = {
            "title": "睡眠效率",
            "value": f"{efficiency_percent}%",
            "label": "偏低",
            "label_key": "low",
            "label_type": "warning",
            "description": "表明“睡眠效率”较低，可能存在入睡困难、睡中容易清醒、卧床时间过长等问题，导致实际睡眠时间相比于卧床时长的占比降低。",
        }

    # 6. regularity
    reg_bucket = regularity.get("bucket")
    if regularity.get("status") != "available" or not reg_bucket:
        regularity_factor: dict[str, Any] = {
            "title": "入睡规律性",
            "value": None,
            "label": None,
            "label_key": None,
            "label_type": None,
            "description": None,
        }
    elif reg_bucket == "regular":
        regularity_factor = {
            "title": "入睡规律性",
            "value": regularity.get("display_text"),
            "label": "规律",
            "label_key": "regular",
            "label_type": "normal",
            "description": "表明昨日入睡时间接近最近 7 日平均入睡时间，这是身体建立良好生物钟的表现。",
        }
    elif reg_bucket == "mild":
        regularity_factor = {
            "title": "入睡规律性",
            "value": regularity.get("display_text"),
            "label": "较不规律",
            "label_key": "mildIrregular",
            "label_type": "warning",
            "description": "表明昨日入睡时间较最近 7 日平均入睡时间有轻度波动，偶尔发生身体能自然适应；若频繁出现，建议保持规律作息。",
        }
    else:
        regularity_factor = {
            "title": "入睡规律性",
            "value": regularity.get("display_text"),
            "label": "极不规律",
            "label_key": "severeIrregular",
            "label_type": "danger",
            "description": "表明昨日入睡时间较最近 7 日平均入睡时间波动较大，若非特殊情况影响，建议保持规律作息，帮助生物钟恢复稳定。",
        }
    if not is_high_accuracy:
        regularity_factor = strip_labels(regularity_factor)

    return {
        "duration": duration_factor,
        "onset": onset_factor,
        "deep": deep_factor,
        "awake": awake_factor,
        "efficiency": efficiency_factor,
        "regularity": regularity_factor,
    }


def _build_problem_tags_and_preview(
    *,
    total_sleep_minutes: int | None,
    bedtime_epoch: int | None,
    stage_percents: Mapping[str, Any],
    has_rem: bool,
    awake_count: int | None,
    is_new_deep_algorithm: bool,
    score_value: int | None,
    has_long_sleep: bool,
    tz: ZoneInfo,
) -> tuple[list[dict[str, Any]], str | None]:
    """Replicate Skytree he-1852 problem dimension checks (A-F) and preview text."""
    if not has_long_sleep or total_sleep_minutes is None:
        return [], None

    deep_pct = stage_percents.get("deep")
    light_pct = stage_percents.get("light")
    rem_pct = stage_percents.get("rem")
    has_stage_pcts = deep_pct is not None and light_pct is not None and rem_pct is not None

    bed_day_start: int | None = None
    if bedtime_epoch is not None:
        bed_dt = datetime.fromtimestamp(bedtime_epoch, tz=tz)
        bed_day_start = int(bed_dt.replace(hour=0, minute=0, second=0, microsecond=0).timestamp())

    problems: list[dict[str, Any]] = []

    # A: sleepDuration < 420
    if total_sleep_minutes < 420:
        sev_key = "slightly_low" if total_sleep_minutes >= 360 else "low"
        problems.append({
            "id": "A",
            "title": "睡眠时间短",
            "severity_key": sev_key,
            "severity_tag": "略低" if sev_key == "slightly_low" else "偏低",
        })

    # B: sleepDuration > 600
    if total_sleep_minutes > 600:
        problems.append({
            "id": "B",
            "title": "睡眠时间长",
            "severity_key": "long",
            "severity_tag": "偏长",
        })

    # C: deep/light ratio abnormal
    if has_stage_pcts:
        d_val = int(deep_pct)
        l_val = int(light_pct)
        if is_new_deep_algorithm:
            c_hit = d_val < 15 or d_val > 20 or (
                (l_val < 55 or l_val > 75) if has_rem else (l_val < 80 or l_val > 85)
            )
            c_dir = "low" if d_val < 15 else ("high" if d_val > 20 else None)
        else:
            c_hit = (
                d_val < 20
                or (d_val > 40 if has_rem else d_val > 60)
                or ((l_val < 20 or l_val > 60) if has_rem else (l_val < 60 or l_val > 80))
            )
            c_dir = (
                "low"
                if d_val < 20
                else ("high" if ((has_rem and d_val > 40) or (not has_rem and d_val > 60)) else None)
            )
        if c_hit:
            problems.append({
                "id": "C",
                "title": "深浅睡比例异常",
                "severity_key": c_dir,
                "severity_tag": "偏低" if c_dir == "low" else ("偏高" if c_dir == "high" else None),
            })

    # D: REM ratio abnormal
    if has_stage_pcts and has_rem:
        r_val = int(rem_pct)
        if is_new_deep_algorithm:
            d_dir = "low" if r_val < 20 else ("high" if r_val > 25 else None)
        else:
            d_dir = "low" if r_val < 10 else ("high" if r_val > 30 else None)
        if d_dir is not None:
            problems.append({
                "id": "D",
                "title": "快速眼动比例异常",
                "severity_key": d_dir,
                "severity_tag": "偏低" if d_dir == "low" else "偏高",
            })

    # E: bedtime between 00:00 and 09:00 local
    if bedtime_epoch is not None and bed_day_start is not None:
        if bed_day_start <= bedtime_epoch <= bed_day_start + 32400:
            if bed_day_start < bedtime_epoch <= bed_day_start + 3600:
                e_sev = "slightly_late"
                e_tag = "偏晚"
            elif bed_day_start + 3600 < bedtime_epoch <= bed_day_start + 21600:
                e_sev = "too_late"
                e_tag = "过晚"
            else:
                e_sev = None
                e_tag = None
            problems.append({
                "id": "E",
                "title": "入睡时间晚",
                "severity_key": e_sev,
                "severity_tag": e_tag,
            })

    # F: awake count >= 3
    if awake_count is not None and awake_count >= 3:
        problems.append({
            "id": "F",
            "title": "清醒次数过多",
            "severity_key": "many",
            "severity_tag": "偏多",
        })

    if score_value is None:
        return problems, None

    hit_count = len(problems)
    if score_value >= 80 and hit_count == 0:
        return problems, "昨晚睡眠质量良好，各项指标正常"

    if score_value >= 80:
        prefix = f"昨晚整体睡得不错，但有 {hit_count} 点需留意"
    elif score_value >= 70:
        prefix = f"昨晚睡眠质量一般，{hit_count} 项指标异常"
    else:
        prefix = "昨晚睡眠质量欠佳，需重点关注"

    if hit_count == 0:
        return problems, prefix

    first = problems[0]
    first_id = first["id"]
    first_sev = first.get("severity_key")
    hours, mins = divmod(total_sleep_minutes, 60)
    detail = ""
    if first_id == "A":
        suffix = "时长略短" if first_sev == "slightly_low" else "时长偏短"
        detail = f"仅睡了 {hours} 小时 {mins} 分钟，{suffix}"
    elif first_id == "B":
        detail = f"睡了 {hours} 小时 {mins} 分钟，时长偏长"
    elif first_id == "C" and deep_pct is not None:
        if first_sev == "high":
            detail = f"深睡占 {deep_pct}%，占比偏高"
        elif first_sev == "low":
            detail = f"深睡仅占 {deep_pct}%，占比偏低"
    elif first_id == "D" and rem_pct is not None:
        if first_sev == "high":
            detail = f"快速眼动占 {rem_pct}%，占比偏高"
        elif first_sev == "low":
            detail = f"快速眼动占 {rem_pct}%，占比偏低"
    elif first_id == "E" and bedtime_epoch is not None:
        hhmm = _format_hhmm(bedtime_epoch, tz)
        if first_sev == "slightly_late":
            detail = f"{hhmm} 才入睡，入睡偏晚"
        elif first_sev == "too_late":
            detail = f"{hhmm} 才入睡，入睡过晚"
    elif first_id == "F":
        detail = f"夜间醒来 {awake_count or 0} 次，清醒次数偏高"

    preview = f"{prefix}，{detail}" if detail else prefix
    return problems, preview


def _extract_evaluation_codes(payload: Mapping[str, Any]) -> dict[str, Any]:
    codes: dict[str, Any] = {}
    nested = payload.get("evaluation_codes")
    if isinstance(nested, Mapping):
        for key, value in nested.items():
            if value is not None:
                codes[str(key)] = value

    alias_map = (
        ("sleep_stage", ("sleep_stage", "stage")),
        (
            "long_sleep_evaluation",
            ("long_sleep_evaluation", "long_sleep_comment_code", "longSleepCommentCode"),
        ),
        (
            "day_sleep_evaluation",
            ("day_sleep_evaluation", "day_comment_code", "dayCommentCode", "comment_code"),
        ),
    )
    for canonical, aliases in alias_map:
        if canonical in codes:
            continue
        for alias in aliases:
            value = payload.get(alias)
            if value is not None:
                codes[canonical] = value
                break
    return codes


def _call_optional_sleep_replay(
    today_rows: list[dict[str, Any]],
    yesterday_rows: list[dict[str, Any]],
) -> dict[str, Any]:
    """Lazily import and invoke ``.sleep_replay.replay_sleep_score``."""
    try:
        module = importlib.import_module(".sleep_replay", __package__)
    except ImportError:
        return {
            "score": None,
            "source": "unavailable",
            "reason": "sleep_replay_module_unavailable",
            "evaluation_codes": {},
        }
    except Exception as exc:
        return {
            "score": None,
            "source": "error",
            "reason": f"sleep_replay_import_error:{type(exc).__name__}",
            "evaluation_codes": {},
        }

    replay_fn = getattr(module, "replay_sleep_score", None)
    if not callable(replay_fn):
        return {
            "score": None,
            "source": "unavailable",
            "reason": "replay_sleep_score_not_found",
            "evaluation_codes": {},
        }

    try:
        raw_result = replay_fn(today_rows, yesterday_rows)
    except Exception as exc:
        return {
            "score": None,
            "source": "error",
            "reason": f"sleep_replay_failed:{type(exc).__name__}",
            "evaluation_codes": {},
        }

    if not isinstance(raw_result, Mapping):
        return {
            "score": None,
            "source": "error",
            "reason": "sleep_replay_invalid_return_type",
            "evaluation_codes": {},
        }

    raw_score = raw_result.get("score")
    score_val: int | None = None
    if _is_number(raw_score):
        candidate = _js_round(float(raw_score))
        if 1 <= candidate <= 100:
            score_val = candidate

    source = str(raw_result.get("source") or ("sleep_replay" if score_val is not None else "unavailable"))
    reason = raw_result.get("reason")
    reason_str = str(reason) if reason is not None and str(reason).strip() else None
    if score_val is None and reason_str is None:
        reason_str = "sleep_replay_returned_no_valid_score"

    return {
        "score": score_val,
        "source": source,
        "reason": reason_str,
        "evaluation_codes": _extract_evaluation_codes(raw_result),
    }


def _call_optional_sleep_peer(score: int | None) -> dict[str, Any]:
    """Lazily import and invoke ``.sleep_peer.sleep_peer_percentage`` only for valid scores."""
    if score is None or isinstance(score, bool) or not isinstance(score, int) or not (1 <= score <= 100):
        return {
            "percent": None,
            "text": None,
            "source": "skipped",
            "reason": "no_valid_sleep_score",
        }

    try:
        module = importlib.import_module(".sleep_peer", __package__)
    except ImportError:
        return {
            "percent": None,
            "text": None,
            "source": "unavailable",
            "reason": "sleep_peer_module_unavailable",
        }
    except Exception as exc:
        return {
            "percent": None,
            "text": None,
            "source": "error",
            "reason": f"sleep_peer_import_error:{type(exc).__name__}",
        }

    peer_fn = getattr(module, "sleep_peer_percentage", None)
    if not callable(peer_fn):
        return {
            "percent": None,
            "text": None,
            "source": "unavailable",
            "reason": "sleep_peer_percentage_not_found",
        }

    try:
        raw_result = peer_fn(score)
    except Exception as exc:
        return {
            "percent": None,
            "text": None,
            "source": "error",
            "reason": f"sleep_peer_failed:{type(exc).__name__}",
        }

    if not isinstance(raw_result, Mapping):
        return {
            "percent": None,
            "text": None,
            "source": "error",
            "reason": "sleep_peer_invalid_return_type",
        }

    raw_percent = raw_result.get("percent")
    percent_val: int | None = None
    if _is_number(raw_percent):
        candidate = int(float(raw_percent))
        if 0 <= candidate <= 100:
            percent_val = candidate

    source = str(raw_result.get("source") or ("sleep_peer" if percent_val is not None else "unavailable"))
    reason = raw_result.get("reason")
    reason_str = str(reason) if reason is not None and str(reason).strip() else None
    if percent_val is None and reason_str is None:
        reason_str = "sleep_peer_returned_no_valid_percent"

    return {
        "percent": percent_val,
        "text": f"高于 {percent_val}% 同龄用户" if percent_val is not None else None,
        "source": source,
        "reason": reason_str,
    }


def _query_sleep_records(
    reader: Any,
    *,
    start_at: str,
    end_at: str,
) -> list[dict[str, Any]]:
    if hasattr(reader, "query_all") and callable(reader.query_all):
        payload = reader.query_all("sleep", start_at=start_at, end_at=end_at)
    else:
        payload = reader.query("sleep", start_at=start_at, end_at=end_at, limit=500)
    rows = payload.get("records") if isinstance(payload, Mapping) else []
    if not isinstance(rows, list):
        return []
    return [dict(row) for row in rows if isinstance(row, Mapping)]


def _sanitize_session(session: _ParsedSession, tz: ZoneInfo) -> dict[str, Any]:
    return {
        "category": "long" if session.is_long_sleep else "nap",
        "sleep_source": session.sleep_source,
        "bedtime": _format_iso(session.bedtime_epoch, tz),
        "wake_time": _format_iso(session.wake_epoch, tz),
        "bedtime_hhmm": _format_hhmm(session.bedtime_epoch, tz),
        "wake_time_hhmm": _format_hhmm(session.wake_epoch, tz),
        "duration_minutes": session.duration_minutes,
        "deep_minutes": session.deep_minutes,
        "light_minutes": session.light_minutes,
        "rem_minutes": session.rem_minutes,
        "awake_minutes": session.awake_minutes,
        "awake_count": session.awake_count,
        "is_incomplete": session.is_incomplete,
    }


def _aggregate_vitals(sessions: Sequence[_ParsedSession]) -> dict[str, Any]:
    hrs = [s.avg_hr for s in sessions if s.avg_hr is not None]
    spo2s = [s.avg_spo2 for s in sessions if s.avg_spo2 is not None]
    hrvs = [s.avg_hrv_ms for s in sessions if s.avg_hrv_ms is not None]
    breaths = [s.breathing_rate_per_min for s in sessions if s.breathing_rate_per_min is not None]
    breath_scores = [s.breathing_score for s in sessions if s.breathing_score is not None]
    return {
        "avg_hr_bpm": round(sum(hrs) / len(hrs), 1) if hrs else None,
        "avg_spo2_percent": round(sum(spo2s) / len(spo2s), 1) if spo2s else None,
        "avg_hrv_ms": round(sum(hrvs) / len(hrvs), 1) if hrvs else None,
        "breathing_rate_per_min": round(sum(breaths) / len(breaths), 1) if breaths else None,
        "breathing_score": breath_scores[0] if breath_scores else None,
    }


def build_sleep_summary(
    *,
    reader: Any,
    day: date | str | None = None,
    timezone: ZoneInfo = SHANGHAI_TZ,
) -> dict[str, Any]:
    """Build a Xiaomi Health-compatible daily sleep summary for a Shanghai sleep day."""
    if day is None or (isinstance(day, str) and not day.strip()):
        target_day = datetime.now(timezone).date()
    elif isinstance(day, date) and not isinstance(day, datetime):
        target_day = day
    elif isinstance(day, str):
        try:
            target_day = date.fromisoformat(day.strip())
        except ValueError as exc:
            raise ValueError("day must be an ISO date (YYYY-MM-DD)") from exc
    else:
        raise ValueError("day must be an ISO date (YYYY-MM-DD)")

    # Query extra days before the 7-day regularity window because reader.query('sleep')
    # filters by start_at while sleep day is anchored to Shanghai wake-up time.
    query_start = datetime.combine(
        target_day - timedelta(days=REGULARITY_WINDOW_DAYS + 1),
        time.min,
        tzinfo=timezone,
    ).isoformat()
    query_end = datetime.combine(
        target_day + timedelta(days=1),
        time.max,
        tzinfo=timezone,
    ).isoformat()

    raw_rows = _query_sleep_records(reader, start_at=query_start, end_at=query_end)

    grouped_raw: dict[date, list[_ParsedSession]] = defaultdict(list)
    for row in raw_rows:
        parsed = _parse_sleep_row(row, timezone)
        if parsed is not None:
            grouped_raw[parsed.sleep_day].append(parsed)

    deduped_by_day: dict[date, list[_ParsedSession]] = {}
    dropped_by_day: dict[date, int] = {}
    for current_day, items in grouped_raw.items():
        kept, dropped = _deduplicate_day_sessions(items)
        deduped_by_day[current_day] = kept
        dropped_by_day[current_day] = dropped

    day_sessions = deduped_by_day.get(target_day, [])
    yesterday_day = target_day - timedelta(days=1)
    yesterday_sessions = deduped_by_day.get(yesterday_day, [])

    regularity = _compute_regularity(
        target_day=target_day,
        daily_sessions=deduped_by_day,
        tz=timezone,
    )

    missing: list[str] = []

    if not day_sessions:
        missing.append("no_sleep_records_for_day")
        return {
            "day": target_day.isoformat(),
            "timezone": timezone.key,
            "has_data": False,
            "quality_state": "NO_DATA",
            "sleep_algorithm": {"version": None, "is_new_deep_algorithm": False},
            "times": {
                "bedtime": None,
                "wake_time": None,
                "bedtime_hhmm": None,
                "wake_time_hhmm": None,
                "bedtime_epoch": None,
                "wake_time_epoch": None,
                "in_bed_minutes": None,
                "cross_day": False,
            },
            "duration": {
                "total_sleep_minutes": 0,
                "main_sleep_minutes": 0,
                "nap_minutes": 0,
                "nap_count": 0,
                "long_sleep_count": 0,
                "display_text": None,
            },
            "stages": {
                "has_stage_data": False,
                "has_rem": False,
                "deep_minutes": None,
                "light_minutes": None,
                "rem_minutes": None,
                "awake_minutes": None,
                "percentages": {
                    "method": "largest_remainder_tenths",
                    "deep": None,
                    "light": None,
                    "rem": None,
                    "exact": None,
                },
            },
            "awake": {"minutes": None, "count": None, "display_text": None},
            "efficiency": {
                "percent": None,
                "sleep_minutes": None,
                "in_bed_minutes": None,
                "source": "unavailable",
                "reason": "no_sleep_records_for_day",
            },
            "regularity": regularity,
            "score": {
                "value": None,
                "grade": None,
                "source": "no_data",
                "reason": "no_sleep_records_for_day",
                "evaluation_codes": {},
            },
            "peer_comparison": {
                "percent": None,
                "text": None,
                "source": "skipped",
                "reason": "no_valid_sleep_score",
            },
            "evaluations": {
                "factors": {},
                "problems": [],
                "preview_text": None,
            },
            "vitals": _aggregate_vitals(()),
            "records": {
                "raw_count": 0,
                "deduplicated_count": 0,
                "dropped_overlap_count": 0,
                "incomplete_kept_count": 0,
                "sessions": [],
            },
            "sources": {
                "records": "normalized_sleep_sessions",
                "duration_unit_note": "raw.metrics.*_seconds sleep duration fields store Xiaomi minute values",
                "stages": "unavailable",
                "efficiency": "unavailable",
                "regularity": "computed_7d_earliest_long_sleep_iqr",
                "score": "no_data",
                "peer_comparison": "skipped",
                "evaluations": "skytree_rules",
            },
            "missing": missing,
        }

    long_sleeps = [s for s in day_sessions if s.is_long_sleep]
    naps = [s for s in day_sessions if not s.is_long_sleep]
    has_long_sleep = bool(long_sleeps)
    primary_sleep = long_sleeps[0] if long_sleeps else day_sessions[0]

    total_sleep_minutes = sum(s.duration_minutes for s in day_sessions)
    main_sleep_minutes = sum(s.duration_minutes for s in long_sleeps)
    nap_minutes = sum(s.duration_minutes for s in naps)

    stage_source_sessions = long_sleeps if long_sleeps else day_sessions
    has_stage_data = any(s.has_stages for s in stage_source_sessions)
    has_rem = any(s.has_rem for s in long_sleeps) if long_sleeps else any(s.has_rem for s in day_sessions)

    if has_stage_data:
        deep_minutes: int | None = sum(s.deep_minutes or 0 for s in stage_source_sessions)
        light_minutes: int | None = sum(s.light_minutes or 0 for s in stage_source_sessions)
        rem_minutes: int | None = sum(s.rem_minutes or 0 for s in stage_source_sessions)
        stage_percents = compute_stage_percentages(deep_minutes, light_minutes, rem_minutes)
    else:
        deep_minutes = None
        light_minutes = None
        rem_minutes = None
        stage_percents = {
            "method": "largest_remainder_tenths",
            "deep": None,
            "light": None,
            "rem": None,
            "exact": None,
        }

    if has_long_sleep:
        awake_vals = [s.awake_minutes for s in long_sleeps if s.awake_minutes is not None]
        awake_minutes: int | None = sum(awake_vals) if awake_vals else None
        awake_cnt_vals = [s.awake_count for s in long_sleeps if s.awake_count is not None]
        if len(long_sleeps) >= 2:
            awake_count: int | None = sum(awake_cnt_vals) + (len(long_sleeps) - 1) if awake_cnt_vals else (len(long_sleeps) - 1)
        else:
            awake_count = primary_sleep.awake_count
    else:
        awake_minutes = None
        awake_count = None

    # Primary sleep times (earliest bedtime to wake_time; for single long sleep, exact segment span)
    bedtime_epoch = primary_sleep.bedtime_epoch
    wake_epoch = long_sleeps[-1].wake_epoch if long_sleeps else primary_sleep.wake_epoch
    primary_span_minutes = max(0, _js_round((primary_sleep.wake_epoch - primary_sleep.bedtime_epoch) / 60.0))
    bedtime_local_day = datetime.fromtimestamp(bedtime_epoch, tz=timezone).date()
    cross_day = bedtime_local_day != target_day

    # Sleep algorithm version (Skytree he-1819)
    algo_version = primary_sleep.sleep_algorithm_version
    is_new_deep_algorithm = resolve_is_new_deep_algorithm(
        algorithm_version=algo_version,
        has_rem=has_rem,
    )

    # Sleep efficiency (Skytree he-1846/he-1849)
    efficiency_percent: int | None = None
    efficiency_in_bed_minutes: int | None = None
    efficiency_sleep_minutes: int | None = primary_sleep.duration_minutes if has_long_sleep else None
    efficiency_source = "unavailable"
    efficiency_reason: str | None = None

    if not has_long_sleep:
        efficiency_reason = "no_long_sleep_on_target_day"
    elif primary_sleep.sleep_source == "phone" and not has_stage_data:
        efficiency_reason = "phone_only_sleep_record"
    elif primary_sleep.sleep_efficiency_percent is not None and primary_sleep.sleep_efficiency_percent <= 100:
        efficiency_percent = _js_round(primary_sleep.sleep_efficiency_percent)
        efficiency_in_bed_minutes = primary_span_minutes or primary_sleep.sleep_trace_minutes
        efficiency_source = "record_field"
    else:
        trace_minutes = primary_span_minutes if primary_span_minutes > 0 else primary_sleep.sleep_trace_minutes
        efficiency_in_bed_minutes = trace_minutes
        if trace_minutes and trace_minutes > 0:
            ratio = primary_sleep.duration_minutes / trace_minutes
            if ratio <= 1.0:
                efficiency_percent = _js_round(ratio * 100.0)
                efficiency_source = (
                    "computed_from_bed_wake_span"
                    if primary_span_minutes > 0
                    else "computed_from_trace_duration"
                )
            else:
                efficiency_reason = "sleep_duration_exceeds_in_bed_span"
        else:
            efficiency_reason = "missing_in_bed_span"

    # Optional score replay (lazy import) + stored score fallback
    today_raw_rows = [s.row for s in day_sessions]
    yesterday_raw_rows = [s.row for s in yesterday_sessions]
    replay_result = _call_optional_sleep_replay(today_raw_rows, yesterday_raw_rows)

    stored_scores = [s.stored_score for s in day_sessions if s.stored_score is not None]
    stored_codes: dict[str, Any] = {}
    for session in day_sessions:
        stored_codes.update(session.stored_evaluation_codes)

    evaluation_codes = {**stored_codes, **replay_result["evaluation_codes"]}
    score_value: int | None = replay_result["score"]
    score_source: str = replay_result["source"]
    score_reason: str | None = replay_result["reason"]

    if score_value is None and stored_scores:
        score_value = stored_scores[0]
        score_source = "stored_record"
        score_reason = replay_result["reason"]

    score_grade = grade_sleep_score(score_value)

    # Optional peer percentage (lazy import; strictly skipped without valid score)
    peer_comparison = _call_optional_sleep_peer(score_value)

    # Quality state (Skytree he-1845/he-1846)
    all_phone_only = all(s.sleep_source == "phone" for s in day_sessions)
    if all_phone_only or (not has_long_sleep and score_value is None):
        quality_state = "PHONE_ONLY"
    elif has_long_sleep and has_rem:
        quality_state = "HIGH_ACCURACY"
    else:
        quality_state = "NO_HIGH_ACCURACY"
    is_high_accuracy = quality_state == "HIGH_ACCURACY"

    factors = _build_factor_evaluations(
        total_sleep_minutes=total_sleep_minutes,
        bedtime_epoch=bedtime_epoch if has_long_sleep else None,
        stage_percents=stage_percents,
        awake_count=awake_count,
        efficiency_percent=efficiency_percent,
        regularity=regularity,
        is_high_accuracy=is_high_accuracy,
        has_long_sleep=has_long_sleep,
        is_new_deep_algorithm=is_new_deep_algorithm,
        tz=timezone,
    )
    problems, preview_text = _build_problem_tags_and_preview(
        total_sleep_minutes=total_sleep_minutes,
        bedtime_epoch=bedtime_epoch if has_long_sleep else None,
        stage_percents=stage_percents,
        has_rem=has_rem,
        awake_count=awake_count,
        is_new_deep_algorithm=is_new_deep_algorithm,
        score_value=score_value,
        has_long_sleep=has_long_sleep,
        tz=timezone,
    )

    incomplete_kept_count = sum(1 for s in day_sessions if s.is_incomplete)
    if not has_stage_data:
        missing.append("sleep_stage_breakdown_unavailable")
    if efficiency_percent is None and efficiency_reason:
        missing.append(f"efficiency_unavailable:{efficiency_reason}")
    if regularity.get("status") != "available" and regularity.get("reason"):
        missing.append(f"regularity_unavailable:{regularity['reason']}")
    if score_value is None and score_reason:
        missing.append(f"sleep_score_unavailable:{score_reason}")
    if peer_comparison.get("percent") is None and peer_comparison.get("reason"):
        missing.append(f"peer_comparison_unavailable:{peer_comparison['reason']}")
    if incomplete_kept_count > 0:
        missing.append("kept_session_marked_incomplete")
    if evaluation_codes:
        missing.append("evaluation_code_text_mapping_unverified")

    return {
        "day": target_day.isoformat(),
        "timezone": timezone.key,
        "has_data": True,
        "quality_state": quality_state,
        "sleep_algorithm": {
            "version": algo_version,
            "is_new_deep_algorithm": is_new_deep_algorithm,
        },
        "times": {
            "bedtime": _format_iso(bedtime_epoch, timezone),
            "wake_time": _format_iso(wake_epoch, timezone),
            "bedtime_hhmm": _format_hhmm(bedtime_epoch, timezone),
            "wake_time_hhmm": _format_hhmm(wake_epoch, timezone),
            "bedtime_epoch": bedtime_epoch,
            "wake_time_epoch": wake_epoch,
            "in_bed_minutes": primary_span_minutes,
            "cross_day": cross_day,
        },
        "duration": {
            "total_sleep_minutes": total_sleep_minutes,
            "main_sleep_minutes": main_sleep_minutes,
            "nap_minutes": nap_minutes,
            "nap_count": len(naps),
            "long_sleep_count": len(long_sleeps),
            "display_text": _format_duration_zh(total_sleep_minutes),
        },
        "stages": {
            "has_stage_data": has_stage_data,
            "has_rem": has_rem,
            "deep_minutes": deep_minutes,
            "light_minutes": light_minutes,
            "rem_minutes": rem_minutes,
            "awake_minutes": awake_minutes,
            "percentages": stage_percents,
        },
        "awake": {
            "minutes": awake_minutes,
            "count": awake_count,
            "display_text": f"{awake_count} 次" if awake_count is not None else None,
        },
        "efficiency": {
            "percent": efficiency_percent,
            "sleep_minutes": efficiency_sleep_minutes,
            "in_bed_minutes": efficiency_in_bed_minutes,
            "source": efficiency_source,
            "reason": efficiency_reason,
        },
        "regularity": regularity,
        "score": {
            "value": score_value,
            "grade": score_grade,
            "source": score_source,
            "reason": score_reason,
            "evaluation_codes": evaluation_codes,
        },
        "peer_comparison": peer_comparison,
        "evaluations": {
            "factors": factors,
            "problems": problems,
            "preview_text": preview_text,
        },
        "vitals": _aggregate_vitals(stage_source_sessions),
        "records": {
            "raw_count": len(grouped_raw.get(target_day, ())),
            "deduplicated_count": len(day_sessions),
            "dropped_overlap_count": dropped_by_day.get(target_day, 0),
            "incomplete_kept_count": incomplete_kept_count,
            "sessions": [_sanitize_session(s, timezone) for s in day_sessions],
        },
        "sources": {
            "records": "normalized_sleep_sessions",
            "duration_unit_note": "raw.metrics.*_seconds sleep duration fields store Xiaomi minute values",
            "stages": "normalized_sleep_sessions" if has_stage_data else "unavailable",
            "efficiency": efficiency_source,
            "regularity": "computed_7d_earliest_long_sleep_iqr",
            "score": score_source,
            "peer_comparison": peer_comparison["source"],
            "evaluations": "skytree_rules",
        },
        "missing": missing,
    }
