from __future__ import annotations

from collections import Counter
from collections.abc import Mapping, Sequence
from datetime import date, datetime, time, timedelta
from itertools import pairwise
from typing import Any
from zoneinfo import ZoneInfo

from .algo_curse import (
    ALGO_CURSE_COMPATIBLE_APK_VERSION,
    APP_EXPORT_SOURCE,
    DEFAULT_ALGO_CURSE_MAX_AGE_DAYS,
    NATIVE_REPLAY_SOURCE,
    VerifiedAlgoCurseRow,
    validate_algo_curse_rows,
)


SHANGHAI = ZoneInfo("Asia/Shanghai")
_BOUNDARY_TYPES = {"period_start", "period_end"}
TEMPERATURE_WINDOW_DAYS = 60
TEMPERATURE_TREND_STATUS_LABELS: dict[int, str] = {
    0: "normal",
    1: "low_anomaly",
    2: "high_anomaly",
    8: "no_data",
    9: "invalid_sample",
    10: "insufficient_baseline",
}
_ALGO_UNCONFIRMED_NOTE = (
    "algo_curse 表不含已确认/回顾/预测区分标志；排卵日早于 as_of 仅表示时间已过去，不代表已确认排卵。"
)
_APK_PRIORITY_RULE = (
    "APK 3.62.0 CurseManager.initInterval/initInDays：>=4条记录采用历史计算(getCalcValue)，"
    "<4条才回退云端 curse 配置；原生输入 userMenstrualCycle/Duration 沿用该结果。"
)


def _strict_int(value: Any) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool):
        return int(value)
    return None


def normalize_curse_setting(raw: Mapping[str, Any] | None) -> dict[str, Any] | None:
    """Extract only safe non-PII cycle setting fields from cloud fetch or replay metadata."""
    if not isinstance(raw, Mapping):
        return None
    has_signal = any(
        key in raw
        for key in (
            "available",
            "cloud_setting_available",
            "status",
            "cloud_setting_status",
            "configured_cycle_days",
            "configured_period_days",
            "prediction_enabled",
            "algo_prediction_enabled",
        )
    )
    if not has_signal:
        return None

    configured_cycle = _strict_int(raw.get("configured_cycle_days"))
    if configured_cycle is not None and not (1 <= configured_cycle <= 120):
        configured_cycle = None
    configured_period = _strict_int(raw.get("configured_period_days"))
    if configured_period is not None and not (1 <= configured_period <= 30):
        configured_period = None

    pred_enabled = raw.get("prediction_enabled")
    pred_flag = pred_enabled if isinstance(pred_enabled, bool) else None
    algo_enabled = raw.get("algo_prediction_enabled")
    algo_flag = algo_enabled if isinstance(algo_enabled, bool) else None

    available_raw = raw.get("cloud_setting_available")
    if not isinstance(available_raw, bool):
        available_raw = raw.get("available")
    if isinstance(available_raw, bool):
        available = available_raw
    else:
        available = any(
            v is not None
            for v in (configured_cycle, configured_period, pred_flag, algo_flag)
        )

    status_raw = raw.get("cloud_setting_status") or raw.get("status")
    status = (
        str(status_raw).strip()
        if isinstance(status_raw, str) and status_raw.strip()
        else ("ok" if available else "unavailable")
    )
    error_raw = raw.get("cloud_setting_error") or raw.get("error")
    error = (
        str(error_raw).strip()
        if isinstance(error_raw, str) and error_raw.strip()
        else None
    )

    out: dict[str, Any] = {
        "available": available,
        "status": status,
        "configured_cycle_days": configured_cycle,
        "configured_period_days": configured_period,
        "prediction_enabled": pred_flag,
        "algo_prediction_enabled": algo_flag,
    }
    if error is not None:
        out["error"] = error
    return out


def _build_cycle_settings_summary(
    *,
    effective_cycle_days: int,
    effective_period_days: int,
    cycle_days_source: str,
    period_days_source: str,
    curse_setting: Mapping[str, Any] | None,
    origin: str | None = None,
    meta: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    meta_map = meta if isinstance(meta, Mapping) else {}
    setting = normalize_curse_setting(curse_setting)

    if origin == APP_EXPORT_SOURCE:
        return {
            "source": "xiaomi_app_algo_curse",
            "effective_cycle_days": effective_cycle_days,
            "effective_period_days": effective_period_days,
            "cycle_days_source": "app_algo_curse",
            "period_days_source": "app_algo_curse",
            "cloud_setting_available": False,
            "cloud_setting_status": "not_applicable",
            "app_active_prediction_engine": "xiaomi_algo_curse",
            "note": "来自小米 App 本地 algo_curse 表导出。",
        }

    cloud_available = bool(setting and setting.get("available"))
    cloud_status = str(setting.get("status")) if setting else "not_fetched"
    cloud_error = setting.get("error") if setting else None
    configured_cycle = setting.get("configured_cycle_days") if setting else None
    configured_period = setting.get("configured_period_days") if setting else None
    pred_enabled = setting.get("prediction_enabled") if setting else None
    algo_enabled = setting.get("algo_prediction_enabled") if setting else None

    if cloud_available:
        if cycle_days_source == "cloud_setting" and period_days_source == "cloud_setting":
            source = "xiaomi_cloud_setting"
        elif cycle_days_source == "cloud_setting" or period_days_source == "cloud_setting":
            source = "mixed_history_and_cloud_setting"
        else:
            source = "history_calc_with_cloud_setting"
    else:
        meta_source = meta_map.get("cycle_settings_source")
        source = (
            str(meta_source).strip()
            if isinstance(meta_source, str) and meta_source.strip()
            else "inferred_from_history"
        )

    if pred_enabled is False:
        app_active_engine = "disabled"
    elif algo_enabled is False:
        app_active_engine = "xiaomi_calendar_compatible"
    elif algo_enabled is True and pred_enabled is True:
        app_active_engine = "xiaomi_algo_curse"
    else:
        app_active_engine = "unknown_cloud_setting_unavailable"

    if cloud_available:
        parts: list[str] = []
        if cycle_days_source == "history_calc":
            if configured_cycle is not None and configured_cycle != effective_cycle_days:
                parts.append(
                    f"周期长度按 APK 3.62.0 规则采用历史计算({effective_cycle_days}天，>=4次起点优先于云端配置{configured_cycle}天)"
                )
            else:
                parts.append(f"周期长度采用历史计算({effective_cycle_days}天，与云端配置一致)")
        else:
            parts.append(f"周期长度因历史不足4次起点回退云端配置({effective_cycle_days}天)")

        if period_days_source == "history_calc":
            if configured_period is not None and configured_period != effective_period_days:
                parts.append(
                    f"经期长度采用历史计算({effective_period_days}天，>=4次已结束经期优先于云端配置{configured_period}天)"
                )
            else:
                parts.append(f"经期长度采用历史计算({effective_period_days}天，与云端配置一致)")
        else:
            parts.append(f"经期长度因历史不足4次已结束经期回退云端配置({effective_period_days}天)")

        if pred_enabled is False:
            parts.append("App 经期预测总开关(intelligentPrediction)已关闭，当前仅提供参考估计")
        elif algo_enabled is False:
            parts.append("App 算法智能预测开关(algoIntelligentPrediction)未开启，App 当前使用日历预测而非算法预测")
        elif algo_enabled is True:
            parts.append("App 经期预测与算法智能预测开关均已开启")
        note = "；".join(parts) + "。"
    else:
        meta_note = meta_map.get("cycle_settings_note")
        if isinstance(meta_note, str) and meta_note.strip():
            note = meta_note.strip()
        elif setting is not None:
            note = (
                f"云端 curse 设置不可用(status={cloud_status})，已降级为历史经期记录推算；"
                "App 智能预测开关状态未核实。"
            )
        else:
            note = "周期长度与经期长度由历史经期记录按小米日历规则推算（未加载云端 curse 设置，App 开关状态未核实）。"

    summary: dict[str, Any] = {
        "source": source,
        "effective_cycle_days": effective_cycle_days,
        "effective_period_days": effective_period_days,
        "cycle_days_source": cycle_days_source,
        "period_days_source": period_days_source,
        "cloud_setting_available": cloud_available,
        "cloud_setting_status": cloud_status,
        "prediction_enabled": pred_enabled,
        "algo_prediction_enabled": algo_enabled,
        "app_active_prediction_engine": app_active_engine,
        "apk_priority_rule": _APK_PRIORITY_RULE,
        "note": note,
    }
    if cloud_error is not None:
        summary["cloud_setting_error"] = cloud_error
    if cloud_available:
        summary["configured_cycle_days"] = configured_cycle
        summary["configured_period_days"] = configured_period
        summary["config_matches_effective"] = {
            "cycle_days_matches_config": (
                configured_cycle == effective_cycle_days
                if configured_cycle is not None
                else None
            ),
            "period_days_matches_config": (
                configured_period == effective_period_days
                if configured_period is not None
                else None
            ),
        }
    return summary


def _local_date(value: Any, tz: ZoneInfo = SHANGHAI) -> date | None:
    if isinstance(value, date) and not isinstance(value, datetime):
        return value
    if isinstance(value, int) and not isinstance(value, bool):
        if 946_684_800 <= value <= 4_102_444_800:
            return datetime.fromtimestamp(value, tz=tz).date()
        return None
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        try:
            return date.fromisoformat(value.strip())
        except ValueError:
            return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=tz)
    return parsed.astimezone(tz).date()


def local_midnight_epoch(day: date, tz: ZoneInfo = SHANGHAI) -> int:
    return int(datetime.combine(day, time.min, tzinfo=tz).timestamp())


def _temporal_position(target: date | None, as_of: date) -> str | None:
    if target is None:
        return None
    if target < as_of:
        return "past"
    if target == as_of:
        return "today"
    return "future"


def _fertile_window(ovulation: date | None) -> dict[str, str] | None:
    if ovulation is None:
        return None
    return {
        "start": (ovulation - timedelta(days=5)).isoformat(),
        "end": (ovulation + timedelta(days=4)).isoformat(),
    }


def parse_paired_periods(
    records: Sequence[Mapping[str, Any]],
    *,
    tz: ZoneInfo = SHANGHAI,
) -> tuple[list[date], list[tuple[date, date]]]:
    """Return sorted period starts and completed (start, end) date pairs in local timezone."""
    boundaries: set[tuple[str, date]] = set()
    for record in records:
        if not isinstance(record, Mapping):
            continue
        kind = record.get("record_type")
        day = _local_date(record.get("start_at"), tz)
        if kind in _BOUNDARY_TYPES and day is not None:
            boundaries.add((str(kind), day))

    starts = sorted(day for kind, day in boundaries if kind == "period_start")
    ends = sorted(day for kind, day in boundaries if kind == "period_end")
    pairs: list[tuple[date, date]] = []
    for index, start in enumerate(starts):
        next_start = starts[index + 1] if index + 1 < len(starts) else None
        matching_end = next(
            (
                end
                for end in ends
                if end >= start and (next_start is None or end < next_start)
            ),
            None,
        )
        if matching_end is not None:
            pairs.append((start, matching_end))
    return starts, pairs


def extract_recent_paired_periods(
    records: Sequence[Mapping[str, Any]],
    *,
    as_of: date,
    window_days: int = TEMPERATURE_WINDOW_DAYS,
    tz: ZoneInfo = SHANGHAI,
) -> tuple[list[int], list[int]]:
    """Return recent paired (starts, ends) within the last window_days as local-midnight Unix seconds."""
    _, pairs = parse_paired_periods(records, tz=tz)
    window_start = as_of - timedelta(days=window_days - 1)
    recent_starts: list[int] = []
    recent_ends: list[int] = []
    for start_day, end_day in pairs:
        if end_day < window_start or start_day > as_of:
            continue
        recent_starts.append(local_midnight_epoch(start_day, tz))
        recent_ends.append(local_midnight_epoch(end_day, tz))
    return recent_starts, recent_ends


def _parse_cycles(
    records: Sequence[Mapping[str, Any]],
    *,
    tz: ZoneInfo = SHANGHAI,
) -> tuple[list[date], list[int]]:
    starts, pairs = parse_paired_periods(records, tz=tz)
    durations = [(end - start).days + 1 for start, end in pairs]
    return starts, durations


def _xiaomi_value(values: Sequence[int]) -> int:
    a, b, c = values[-3:]
    if a == b or a == c:
        return a
    if b == c:
        return b
    return (a + b + c) // 3


def _ovulation_index(cycle_days: int) -> int | None:
    if 12 <= cycle_days <= 19:
        return 6
    if 20 <= cycle_days <= 59:
        return cycle_days - 13
    return None


def _extract_record_payload(record: Mapping[str, Any]) -> dict[str, Any]:
    raw_value = record.get("value")
    if isinstance(raw_value, Mapping):
        return dict(raw_value)
    metrics = record.get("metrics")
    if isinstance(metrics, Mapping):
        return dict(metrics)
    return {}


def _extract_record_day(record: Mapping[str, Any], tz: ZoneInfo) -> date | None:
    for field in ("measured_at", "start_at", "time"):
        day = _local_date(record.get(field), tz)
        if day is not None:
            return day
    payload = _extract_record_payload(record)
    for field in ("time", "measurement_time"):
        day = _local_date(payload.get(field), tz)
        if day is not None:
            return day
    return None


def summarize_skin_temperature_coverage(
    *,
    as_of: date,
    temperature_trend_records: Sequence[Mapping[str, Any]] = (),
    temperature_characteristic_records: Sequence[Mapping[str, Any]] = (),
    algo_curse_status: Mapping[str, Any] | None = None,
    timezone: ZoneInfo = SHANGHAI,
    window_days: int = TEMPERATURE_WINDOW_DAYS,
) -> dict[str, Any]:
    """Report factual 60-day skin-temperature coverage and missing reasons without estimating ovulation."""
    window_end = as_of
    window_start = as_of - timedelta(days=window_days - 1)

    trend_days: set[date] = set()
    trend_fields: set[str] = set()
    trend_status_counts: Counter[str] = Counter()
    trend_in_window = 0

    for record in temperature_trend_records:
        if not isinstance(record, Mapping):
            continue
        day = _extract_record_day(record, timezone)
        if day is None or day < window_start or day > window_end:
            continue
        trend_in_window += 1
        trend_days.add(day)
        payload = _extract_record_payload(record)
        trend_fields.update(str(k) for k in payload.keys() if k != "unmapped")
        status_code = payload.get("status")
        if status_code is None and isinstance(record.get("metrics"), Mapping):
            status_code = record["metrics"].get("status_code")
        if isinstance(status_code, int) and not isinstance(status_code, bool):
            label = TEMPERATURE_TREND_STATUS_LABELS.get(status_code, f"code_{status_code}")
            trend_status_counts[label] += 1

    char_days: set[date] = set()
    char_fields: set[str] = set()
    char_in_window = 0
    char_has_payload_beyond_time = False

    for record in temperature_characteristic_records:
        if not isinstance(record, Mapping):
            continue
        day = _extract_record_day(record, timezone)
        if day is None or day < window_start or day > window_end:
            continue
        char_in_window += 1
        char_days.add(day)
        payload = _extract_record_payload(record)
        observed = {str(k) for k in payload.keys() if k != "unmapped"}
        if isinstance(payload.get("unmapped"), Mapping):
            observed.update(str(k) for k in payload["unmapped"].keys())
        char_fields.update(observed)
        if any(field not in {"time", "measurement_time"} for field in observed):
            char_has_payload_beyond_time = True

    algo_meta = (
        algo_curse_status.get("metadata")
        if isinstance(algo_curse_status, Mapping)
        and isinstance(algo_curse_status.get("metadata"), Mapping)
        else {}
    )
    replay_verified = bool(
        isinstance(algo_curse_status, Mapping)
        and algo_curse_status.get("valid")
        and algo_curse_status.get("origin") == NATIVE_REPLAY_SOURCE
    )
    replay_feature_count = (
        int(algo_meta["feature_count"])
        if isinstance(algo_meta.get("feature_count"), int)
        and not isinstance(algo_meta.get("feature_count"), bool)
        else None
    )

    missing_reasons: list[str] = []
    if not replay_verified:
        missing_reasons.append("raw_temperature_fds_file_not_in_normalized_db")
    if char_in_window == 0:
        missing_reasons.append("no_temperature_characteristic_in_60d_window")
    elif not char_has_payload_beyond_time:
        missing_reasons.append("temperature_characteristic_time_only_index")

    if trend_in_window == 0:
        missing_reasons.append("no_temperature_trend_in_60d_window")
    elif len(trend_days) < 25:
        missing_reasons.append("fewer_than_25_trend_days_in_60d_window")

    if isinstance(algo_curse_status, Mapping) and not algo_curse_status.get("valid"):
        reason = algo_curse_status.get("reason")
        if isinstance(reason, str) and reason and reason not in missing_reasons:
            missing_reasons.append(reason)

    sorted_trend_days = sorted(trend_days)
    sorted_char_days = sorted(char_days)

    return {
        "window_days": window_days,
        "window_start": window_start.isoformat(),
        "window_end": window_end.isoformat(),
        "raw_temperature_file": {
            "available_in_normalized_db": False,
            "consumed_by_native_replay": replay_verified,
            "replay_feature_count": replay_feature_count if replay_verified else None,
            "required_by_native_algo": True,
            "source_method": "FitnessFDSDataGetter.getTemperatureFileData",
            "reason": (
                None
                if replay_verified
                else "raw_temperature_fds_file_not_in_normalized_db"
            ),
        },
        "temperature_trend": {
            "record_count": trend_in_window,
            "valid_days": len(sorted_trend_days),
            "first_day": sorted_trend_days[0].isoformat() if sorted_trend_days else None,
            "latest_day": sorted_trend_days[-1].isoformat() if sorted_trend_days else None,
            "status_counts": dict(sorted(trend_status_counts.items())),
            "fields_observed": sorted(trend_fields),
            "can_substitute_raw_temperature_file": False,
        },
        "temperature_characteristic": {
            "record_count": char_in_window,
            "valid_days": len(sorted_char_days),
            "first_day": sorted_char_days[0].isoformat() if sorted_char_days else None,
            "latest_day": sorted_char_days[-1].isoformat() if sorted_char_days else None,
            "has_payload_beyond_time": char_has_payload_beyond_time,
            "fields_observed": sorted(char_fields),
        },
        "missing_reasons": missing_reasons,
        "notice": (
            "仅报告近60天皮温相关记录的真实覆盖与缺失原因；"
            "不以 temperature_trend 冒充小米原生 60 天温度文件，不自行估计排卵日。"
        ),
    }


def _extract_manual_ovulation(
    manual_ovulation_records: Sequence[Mapping[str, Any]] | None,
    *,
    cycle_start: date | None,
    cycle_end_exclusive: date | None,
    tz: ZoneInfo,
) -> date | None:
    if not manual_ovulation_records:
        return None
    candidates: list[date] = []
    for record in manual_ovulation_records:
        if not isinstance(record, Mapping):
            continue
        day = None
        for field in ("ovulation_date", "date", "start_at", "measured_at"):
            day = _local_date(record.get(field), tz)
            if day is not None:
                break
        if day is None:
            continue
        if cycle_start is not None and day < cycle_start:
            continue
        if cycle_end_exclusive is not None and day >= cycle_end_exclusive:
            continue
        candidates.append(day)
    return max(candidates) if candidates else None


def _build_calendar_result(
    starts: list[date],
    completed_durations: list[int],
    *,
    as_of: date,
    fallback_reason: str | None,
    curse_setting: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    setting = normalize_curse_setting(curse_setting)
    configured_cycle = (
        setting["configured_cycle_days"]
        if setting and setting.get("available")
        else None
    )
    configured_period = (
        setting["configured_period_days"]
        if setting and setting.get("available")
        else None
    )

    if not starts:
        return {
            "engine": "xiaomi_calendar_compatible",
            "available": False,
            "reason": "insufficient_history",
            "start_count": 0,
        }

    # APK 3.62.0 CurseManager.initInterval: >=4 starts -> getCalcValue; <4 starts -> CurseSetting.menstrualCycle
    if len(starts) >= 4:
        cycle_days = _xiaomi_value(
            [(right - left).days for left, right in pairwise(starts[-4:])]
        )
        cycle_days_source = "history_calc"
    elif configured_cycle is not None:
        cycle_days = int(configured_cycle)
        cycle_days_source = "cloud_setting"
    else:
        return {
            "engine": "xiaomi_calendar_compatible",
            "available": False,
            "reason": "insufficient_history",
            "start_count": len(starts),
        }

    # APK 3.62.0 CurseManager.initInDays: >=4 ended periods -> getCalcValue; <4 -> CurseSetting.estimatedMenstrualDays
    # If cloud setting is unavailable, degrade to >=3 ended periods history calc for compatibility.
    if len(completed_durations) >= 4:
        period_days = _xiaomi_value(completed_durations[-3:])
        period_days_source = "history_calc"
    elif configured_period is not None:
        period_days = int(configured_period)
        period_days_source = "cloud_setting"
    elif len(completed_durations) >= 3:
        period_days = _xiaomi_value(completed_durations[-3:])
        period_days_source = "history_calc_fallback_without_setting"
    else:
        return {
            "engine": "xiaomi_calendar_compatible",
            "available": False,
            "reason": "insufficient_history",
            "start_count": len(starts),
        }

    latest_recorded_start = starts[-1]
    gap_days = (as_of - latest_recorded_start).days
    rolled_over_cycles = max(0, gap_days // cycle_days) if cycle_days > 0 else 0
    current_period_start = latest_recorded_start + timedelta(
        days=rolled_over_cycles * cycle_days
    )
    next_period_start = current_period_start + timedelta(days=cycle_days)
    next_period_end = next_period_start + timedelta(days=period_days - 1)
    days_until_period = (next_period_start - as_of).days

    ovulation_idx = _ovulation_index(cycle_days)
    current_ovulation = (
        current_period_start + timedelta(days=ovulation_idx - 1)
        if ovulation_idx is not None
        else None
    )
    next_ovulation = (
        next_period_start + timedelta(days=ovulation_idx - 1)
        if ovulation_idx is not None
        else None
    )

    current_fertile = _fertile_window(current_ovulation)
    next_fertile = _fertile_window(next_ovulation)
    cycle_settings = _build_cycle_settings_summary(
        effective_cycle_days=cycle_days,
        effective_period_days=period_days,
        cycle_days_source=cycle_days_source,
        period_days_source=period_days_source,
        curse_setting=setting,
    )

    if setting and setting.get("prediction_enabled") is False:
        notice = (
            "App 经期预测开关未开启；此处仅为本地日历参考估计，不代表 App 当前启用预测，"
            "仅供健康记录参考，不用于避孕或诊断。"
        )
    elif setting and setting.get("algo_prediction_enabled") is False:
        notice = (
            "App 算法智能预测开关未开启，当前采用小米日历规则预测（未将原生算法回放标为 App 当前预测）；"
            "仅供健康记录参考，不用于避孕或诊断；即使日期已过去也不代表已确认排卵。"
        )
    else:
        notice = "日历回退估计，仅供健康记录参考，不用于避孕或诊断；即使日期已过去也不代表已确认排卵。"

    return {
        "engine": "xiaomi_calendar_compatible",
        "compatible_apk_version": ALGO_CURSE_COMPATIBLE_APK_VERSION,
        "available": True,
        "source": "calendar_fallback",
        "is_official_algo": False,
        "fallback_reason": fallback_reason,
        "cycle_settings": cycle_settings,
        "cycle_days": cycle_days,
        "period_days": period_days,
        "predicted_period": {
            "start": next_period_start.isoformat(),
            "end": next_period_end.isoformat(),
        },
        "days_until_period": days_until_period,
        "reminder": {
            "active": 0 <= days_until_period <= 7,
            "lead_days": 7,
        },
        "ovulation_date": current_ovulation.isoformat() if current_ovulation else None,
        "fertile_window": current_fertile,
        "ovulation": {
            "date": current_ovulation.isoformat() if current_ovulation else None,
            "fertile_window": current_fertile,
            "source": "calendar_fallback",
            "kind": "calendar_estimate" if current_ovulation else None,
            "temporal_position": _temporal_position(current_ovulation, as_of),
            "confirmed": False,
            "is_official_algo": False,
            "fallback_reason": fallback_reason,
        },
        "current_cycle": {
            "cycle_start": current_period_start.isoformat(),
            "latest_recorded_period_start": latest_recorded_start.isoformat(),
            "rolled_over_cycles": rolled_over_cycles,
            "ovulation_date": current_ovulation.isoformat() if current_ovulation else None,
            "fertile_window": current_fertile,
            "source": "calendar_fallback",
            "kind": "calendar_estimate" if current_ovulation else None,
            "temporal_position": _temporal_position(current_ovulation, as_of),
            "confirmed": False,
            "is_official_algo": False,
        },
        "next_cycle": {
            "cycle_start": next_period_start.isoformat(),
            "predicted_period": {
                "start": next_period_start.isoformat(),
                "end": next_period_end.isoformat(),
            },
            "ovulation_date": next_ovulation.isoformat() if next_ovulation else None,
            "fertile_window": next_fertile,
            "source": "calendar_fallback",
            "kind": "calendar_estimate" if next_ovulation else None,
            "temporal_position": _temporal_position(next_ovulation, as_of),
            "confirmed": False,
            "is_official_algo": False,
        },
        "notice": notice,
    }


def _build_algo_curse_result(
    validated: Mapping[str, Any],
    *,
    as_of: date,
    calendar_result: Mapping[str, Any],
    latest_recorded_start: date | None,
    curse_setting: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    rows: dict[int, VerifiedAlgoCurseRow] = validated["rows"]
    row0, row1, row2 = rows[0], rows[1], rows[2]
    cycle_days = int(validated["menstrual_period"])
    period_days = int(validated["curse_period"])
    cycle_match = str(validated["cycle_match"])
    origin = str(validated.get("origin") or APP_EXPORT_SOURCE)
    meta = dict(validated.get("metadata") or {})

    current_cycle: dict[str, Any]
    next_cycle: dict[str, Any] | None
    second_cycle: dict[str, Any] | None
    predicted_period: dict[str, str]
    ovulation_date: date | None
    ovulation_source = origin
    ovulation_kind: str | None = None
    ovulation_is_official = True
    ovulation_fallback_reason: str | None = None

    if cycle_match == "upcoming_first_prediction_cycle" and as_of < row0.start_date:
        predicted_period = {
            "start": row0.start_date.isoformat(),
            "end": row0.end_date.isoformat(),
        }
        if (
            row0.ovulation_date is not None
            and latest_recorded_start is not None
            and latest_recorded_start <= row0.ovulation_date < row0.start_date
        ):
            ovulation_date = row0.ovulation_date
            ovulation_kind = (
                "algo_retrospective_or_past_estimate"
                if ovulation_date < as_of
                else "algo_predicted"
            )
            current_cycle = {
                "id": row0.row_id,
                "slot": "current",
                "cycle_start": latest_recorded_start.isoformat(),
                "ovulation_date": ovulation_date.isoformat(),
                "fertile_window": _fertile_window(ovulation_date),
                "source": origin,
                "kind": ovulation_kind,
                "temporal_position": _temporal_position(ovulation_date, as_of),
                "confirmed": False,
                "is_official_algo": True,
            }
            next_cycle = row1.as_cycle_dict(as_of=as_of, origin=origin)
            second_cycle = row2.as_cycle_dict(as_of=as_of, origin=origin)
        else:
            next_cycle = row0.as_cycle_dict(as_of=as_of, origin=origin)
            second_cycle = row1.as_cycle_dict(as_of=as_of, origin=origin)
            cal_ovu_iso = (
                calendar_result.get("ovulation_date")
                if calendar_result.get("available")
                else None
            )
            ovulation_date = _local_date(cal_ovu_iso) if isinstance(cal_ovu_iso, str) else None
            ovulation_source = "calendar_fallback" if ovulation_date else origin
            ovulation_kind = "calendar_estimate" if ovulation_date else None
            ovulation_is_official = False
            ovulation_fallback_reason = "algo_curse_current_cycle_ovulation_absent"
            current_cycle = {
                "cycle_start": latest_recorded_start.isoformat() if latest_recorded_start else None,
                "ovulation_date": ovulation_date.isoformat() if ovulation_date else None,
                "fertile_window": _fertile_window(ovulation_date),
                "source": ovulation_source,
                "kind": ovulation_kind,
                "temporal_position": _temporal_position(ovulation_date, as_of),
                "confirmed": False,
                "is_official_algo": False,
                "fallback_reason": ovulation_fallback_reason,
            }
    else:
        if as_of < row1.start_date:
            active_row = row0
            next_row: VerifiedAlgoCurseRow | None = row1
            second_row: VerifiedAlgoCurseRow | None = row2
            predicted_period = {
                "start": row1.start_date.isoformat(),
                "end": row1.end_date.isoformat(),
            }
        elif as_of < row2.start_date:
            active_row = row1
            next_row = row2
            second_row = None
            predicted_period = {
                "start": row2.start_date.isoformat(),
                "end": row2.end_date.isoformat(),
            }
        else:
            active_row = row2
            next_row = None
            second_row = None
            extrap_start = row2.start_date + timedelta(days=cycle_days)
            extrap_end = extrap_start + timedelta(days=period_days - 1)
            predicted_period = {
                "start": extrap_start.isoformat(),
                "end": extrap_end.isoformat(),
            }

        ovulation_date = active_row.ovulation_date
        if ovulation_date is not None:
            if active_row.row_id == 0 and ovulation_date < as_of:
                ovulation_kind = "algo_retrospective_or_past_estimate"
            else:
                ovulation_kind = "algo_predicted"
        current_cycle = active_row.as_cycle_dict(as_of=as_of, origin=origin)
        next_cycle = next_row.as_cycle_dict(as_of=as_of, origin=origin) if next_row else None
        second_cycle = second_row.as_cycle_dict(as_of=as_of, origin=origin) if second_row else None

    next_period_start = date.fromisoformat(predicted_period["start"])
    days_until_period = (next_period_start - as_of).days
    fertile_window = _fertile_window(ovulation_date)

    algo_summary: dict[str, Any] = {
        "valid": True,
        "status": "verified",
        "origin": origin,
        "compatible_apk_version": validated["compatible_apk_version"],
        "cycle_match": cycle_match,
        "cache_day": validated.get("cache_day"),
        "prediction_end_date": validated["prediction_end_date"],
        "cycles": [
            row0.as_cycle_dict(as_of=as_of, origin=origin),
            row1.as_cycle_dict(as_of=as_of, origin=origin),
            row2.as_cycle_dict(as_of=as_of, origin=origin),
        ],
    }
    if meta:
        algo_summary["metadata"] = meta

    if origin == NATIVE_REPLAY_SOURCE:
        cal_settings = (
            calendar_result.get("cycle_settings")
            if isinstance(calendar_result.get("cycle_settings"), Mapping)
            else {}
        )
        cycle_days_source = str(
            meta.get("cycle_days_source")
            or cal_settings.get("cycle_days_source")
            or "history_calc"
        )
        period_days_source = str(
            meta.get("period_days_source")
            or cal_settings.get("period_days_source")
            or "history_calc"
        )
        effective_setting = normalize_curse_setting(curse_setting or meta)
        cycle_settings = _build_cycle_settings_summary(
            effective_cycle_days=cycle_days,
            effective_period_days=period_days,
            cycle_days_source=cycle_days_source,
            period_days_source=period_days_source,
            curse_setting=effective_setting,
            origin=origin,
            meta=meta,
        )
        engine = NATIVE_REPLAY_SOURCE
        if cycle_settings.get("cloud_setting_available"):
            notice = (
                "小米原生算法本地回放结果（已核对云端 curse 设置，智能预测开关已开启，"
                "输入长度遵循 APK 3.62.0 优先级），仅供健康记录参考，不用于避孕或诊断；"
                "排卵日早于 as_of 不代表已确认排卵。"
            )
        else:
            notice = (
                "小米原生算法本地回放结果（云端 curse 设置未获取/不可用，输入由历史记录推算且未核实 App 开关状态），"
                "仅供健康记录参考，不用于避孕或诊断；排卵日早于 as_of 不代表已确认排卵。"
            )
    else:
        cycle_settings = _build_cycle_settings_summary(
            effective_cycle_days=cycle_days,
            effective_period_days=period_days,
            cycle_days_source="app_algo_curse",
            period_days_source="app_algo_curse",
            curse_setting=None,
            origin=origin,
            meta=meta,
        )
        engine = "xiaomi_algo_curse"
        notice = (
            "小米 App 本地算法表 algo_curse 透传结果，"
            "仅供健康记录参考，不用于避孕或诊断；排卵日早于 as_of 不代表已确认排卵。"
        )

    result: dict[str, Any] = {
        "engine": engine,
        "compatible_apk_version": ALGO_CURSE_COMPATIBLE_APK_VERSION,
        "available": True,
        "source": origin,
        "is_official_algo": True,
        "fallback_reason": None,
        "cycle_settings": cycle_settings,
        "cycle_days": cycle_days,
        "period_days": period_days,
        "predicted_period": predicted_period,
        "days_until_period": days_until_period,
        "reminder": {
            "active": 0 <= days_until_period <= 7,
            "lead_days": 7,
        },
        "ovulation_date": ovulation_date.isoformat() if ovulation_date else None,
        "fertile_window": fertile_window,
        "ovulation": {
            "date": ovulation_date.isoformat() if ovulation_date else None,
            "fertile_window": fertile_window,
            "source": ovulation_source,
            "kind": ovulation_kind,
            "temporal_position": _temporal_position(ovulation_date, as_of),
            "confirmed": False,
            "is_official_algo": ovulation_is_official,
            "fallback_reason": ovulation_fallback_reason,
            "schema_note": (
                _ALGO_UNCONFIRMED_NOTE
                if ovulation_source in {NATIVE_REPLAY_SOURCE, APP_EXPORT_SOURCE}
                else None
            ),
        },
        "current_cycle": current_cycle,
        "next_cycle": next_cycle,
        "second_cycle": second_cycle,
        "algo_curse": algo_summary,
        "notice": notice,
    }
    if calendar_result.get("available"):
        result["calendar_fallback"] = {
            "cycle_days": calendar_result["cycle_days"],
            "period_days": calendar_result["period_days"],
            "predicted_period": calendar_result["predicted_period"],
            "ovulation_date": calendar_result["ovulation_date"],
            "fertile_window": calendar_result["fertile_window"],
            "next_cycle": calendar_result["next_cycle"],
        }
    return result


def predict_xiaomi_cycle(
    records: Sequence[Mapping[str, Any]],
    *,
    as_of: date,
    algo_curse_rows: Sequence[Mapping[str, Any]] | None = None,
    algo_curse_load: Mapping[str, Any] | None = None,
    algo_curse_metadata: Mapping[str, Any] | None = None,
    algo_curse_max_age_days: int | None = DEFAULT_ALGO_CURSE_MAX_AGE_DAYS,
    curse_setting: Mapping[str, Any] | None = None,
    temperature_trend_records: Sequence[Mapping[str, Any]] | None = None,
    temperature_characteristic_records: Sequence[Mapping[str, Any]] | None = None,
    manual_ovulation_records: Sequence[Mapping[str, Any]] | None = None,
    timezone: ZoneInfo = SHANGHAI,
) -> dict[str, Any]:
    starts, completed_durations = _parse_cycles(records, tz=timezone)

    extended_mode = any(
        value is not None
        for value in (
            algo_curse_rows,
            algo_curse_load,
            algo_curse_metadata,
            curse_setting,
            temperature_trend_records,
            temperature_characteristic_records,
            manual_ovulation_records,
        )
    )

    algo_curse_status: dict[str, Any]
    validated_algo: dict[str, Any] | None = None

    if algo_curse_rows is not None:
        validated_algo = validate_algo_curse_rows(
            algo_curse_rows,
            as_of=as_of,
            recorded_starts=starts,
            timezone=timezone,
            metadata=algo_curse_metadata,
            max_age_days=algo_curse_max_age_days,
        )
        algo_curse_status = {
            "configured": True,
            "valid": bool(validated_algo["valid"]),
            "origin": validated_algo.get("origin"),
            "status": "verified" if validated_algo["valid"] else "rejected",
            "reason": validated_algo["reason"],
            **({"details": validated_algo["details"]} if validated_algo.get("details") else {}),
            **({"metadata": validated_algo["metadata"]} if validated_algo.get("metadata") else {}),
        }
    elif algo_curse_load is not None:
        if algo_curse_load.get("loaded") and isinstance(algo_curse_load.get("rows"), Sequence):
            validated_algo = validate_algo_curse_rows(
                algo_curse_load["rows"],
                as_of=as_of,
                recorded_starts=starts,
                timezone=timezone,
                metadata=algo_curse_load.get("metadata"),
                max_age_days=algo_curse_max_age_days,
            )
            algo_curse_status = {
                "configured": True,
                "valid": bool(validated_algo["valid"]),
                "origin": validated_algo.get("origin"),
                "status": "verified" if validated_algo["valid"] else "rejected",
                "reason": validated_algo["reason"],
                **({"details": validated_algo["details"]} if validated_algo.get("details") else {}),
                **({"metadata": validated_algo["metadata"]} if validated_algo.get("metadata") else {}),
            }
        else:
            algo_curse_status = {
                "configured": bool(algo_curse_load.get("configured")),
                "valid": False,
                "origin": None,
                "status": "unconfigured" if not algo_curse_load.get("configured") else "load_failed",
                "reason": str(algo_curse_load.get("reason") or "algo_curse_not_configured"),
            }
    else:
        algo_curse_status = {
            "configured": False,
            "valid": False,
            "origin": None,
            "status": "unconfigured",
            "reason": "algo_curse_not_configured",
        }

    metadata_for_setting = (
        algo_curse_metadata
        if isinstance(algo_curse_metadata, Mapping)
        else (
            algo_curse_load.get("metadata")
            if isinstance(algo_curse_load, Mapping)
            and isinstance(algo_curse_load.get("metadata"), Mapping)
            else None
        )
    )
    effective_curse_setting = normalize_curse_setting(curse_setting or metadata_for_setting)

    app_switch_block_reason: str | None = None
    if (
        validated_algo is not None
        and validated_algo.get("valid")
        and validated_algo.get("origin") == NATIVE_REPLAY_SOURCE
        and effective_curse_setting is not None
        and effective_curse_setting.get("available")
    ):
        if effective_curse_setting.get("prediction_enabled") is False:
            app_switch_block_reason = "app_prediction_disabled"
        elif effective_curse_setting.get("algo_prediction_enabled") is False:
            app_switch_block_reason = "algo_prediction_disabled_in_app"

    if app_switch_block_reason is not None:
        algo_curse_status = {
            **algo_curse_status,
            "valid": False,
            "active_in_app": False,
            "replay_rows_valid": True,
            "status": "disabled_in_app_setting",
            "reason": app_switch_block_reason,
        }

    fallback_reason = None if algo_curse_status["valid"] else algo_curse_status["reason"]
    calendar_result = _build_calendar_result(
        starts,
        completed_durations,
        as_of=as_of,
        fallback_reason=fallback_reason,
        curse_setting=effective_curse_setting,
    )

    if (
        validated_algo is not None
        and validated_algo.get("valid")
        and app_switch_block_reason is None
    ):
        result = _build_algo_curse_result(
            validated_algo,
            as_of=as_of,
            calendar_result=calendar_result,
            latest_recorded_start=starts[-1] if starts else None,
            curse_setting=effective_curse_setting,
        )
    else:
        result = calendar_result
        if extended_mode:
            result["algo_curse"] = algo_curse_status

    if manual_ovulation_records is not None and result.get("available"):
        current_start = _local_date(
            (result.get("current_cycle") or {}).get("cycle_start")
            if isinstance(result.get("current_cycle"), Mapping)
            else None,
            timezone,
        ) or (starts[-1] if starts else None)
        next_start = _local_date(
            (result.get("predicted_period") or {}).get("start")
            if isinstance(result.get("predicted_period"), Mapping)
            else None,
            timezone,
        )
        manual_day = _extract_manual_ovulation(
            manual_ovulation_records,
            cycle_start=current_start,
            cycle_end_exclusive=next_start,
            tz=timezone,
        )
        if manual_day is not None:
            manual_window = _fertile_window(manual_day)
            result["ovulation_date"] = manual_day.isoformat()
            result["fertile_window"] = manual_window
            result["ovulation"] = {
                "date": manual_day.isoformat(),
                "fertile_window": manual_window,
                "source": "manual",
                "kind": "manual",
                "temporal_position": _temporal_position(manual_day, as_of),
                "confirmed": True,
                "is_official_algo": False,
                "fallback_reason": None,
            }
            if isinstance(result.get("current_cycle"), dict):
                result["current_cycle"] = {
                    **result["current_cycle"],
                    "ovulation_date": manual_day.isoformat(),
                    "fertile_window": manual_window,
                    "source": "manual",
                    "kind": "manual",
                    "temporal_position": _temporal_position(manual_day, as_of),
                    "confirmed": True,
                    "is_official_algo": False,
                }

    if temperature_trend_records is not None or temperature_characteristic_records is not None:
        result["skin_temperature_coverage"] = summarize_skin_temperature_coverage(
            as_of=as_of,
            temperature_trend_records=temperature_trend_records or (),
            temperature_characteristic_records=temperature_characteristic_records or (),
            algo_curse_status=algo_curse_status,
            timezone=timezone,
        )

    return result
