from __future__ import annotations

import argparse
import asyncio
import base64
from collections.abc import Mapping
from datetime import date, datetime, timedelta, timezone
import hashlib
from importlib.resources import files
import inspect
import json
import logging
import math
import os
import re
import secrets
import sys
import time
from typing import Any, Callable
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from dotenv import find_dotenv, load_dotenv
from mcp.server import MCPServer
from mcp.server.auth.provider import TokenVerifier
from mcp.server.auth.settings import AuthSettings
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import Icon, ToolAnnotations
from pydantic import AnyHttpUrl
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from .config import load_settings
from .daily_reports import DAILY_KEYS, fetch_daily_reports
from .mcp_auth import JWTTokenVerifier, SupabaseTokenVerifier
from .mcp_bundle import HealthBundleService
from .mcp_config import (
    LocalMCPSettings,
    MCPSettings,
    load_local_mcp_settings,
    load_mcp_settings,
)
from .mcp_coverage import (
    classify_coverage,
    ranges_cover_window,
    successful_range_check_at_or_after,
)
from .mcp_health_data import METRIC_SOURCES, NormalizedHealthReader
from .mcp_sync import SyncJobManager, get_default_sync_manager
from .intensity_write import repair_intensity_window
from .morning_health import MorningHealthService
from .oauth_consent import oauth_consent_response, oauth_consent_script_response
from .sleep_summary import build_sleep_summary
from .storage import build_health_reader, build_wake_store
from .wake_context import WakeContextService
from .wake_endpoints import LocationUpdateService, UnlockProbeService
from .wake_payloads import parse_location_update_payload, parse_unlock_payload
from .wake_report import SleepReportService
from .wake_store import WakeStore
from .wake_weather import WakeWeather


logger = logging.getLogger(__name__)

_ICON_FILENAME = "icon.png"
_ICON_MEDIA_TYPE = "image/png"
_ICON_SIZE = "180x180"


def _load_server_icon_bytes() -> bytes:
    return files("mi_health_link").joinpath(f"static/{_ICON_FILENAME}").read_bytes()


def _server_icon_version() -> str:
    return hashlib.sha256(_load_server_icon_bytes()).hexdigest()[:8]


def _server_icon_url(public_url: str) -> str:
    parsed = urlsplit(public_url)
    if not parsed.scheme or not parsed.netloc:
        raise ValueError("MCP_PUBLIC_URL must contain scheme and host")
    return f"{parsed.scheme}://{parsed.netloc}/{_ICON_FILENAME}?v={_server_icon_version()}"


def _server_icons_http(public_url: str) -> list[Icon]:
    return [
        Icon(
            src=_server_icon_url(public_url),
            mime_type=_ICON_MEDIA_TYPE,
            sizes=[_ICON_SIZE],
        )
    ]


def _server_icons_stdio() -> list[Icon]:
    encoded = base64.b64encode(_load_server_icon_bytes()).decode("ascii")
    return [
        Icon(
            src=f"data:{_ICON_MEDIA_TYPE};base64,{encoded}",
            mime_type=_ICON_MEDIA_TYPE,
            sizes=[_ICON_SIZE],
        )
    ]


def _icon_response() -> Response:
    return Response(
        content=_load_server_icon_bytes(),
        media_type=_ICON_MEDIA_TYPE,
        headers={
            "Cache-Control": "public, max-age=86400",
            "X-Content-Type-Options": "nosniff",
        },
    )

XIAOMI_SYNC_METRICS = tuple(
    sorted(
        metric
        for metric, source in METRIC_SOURCES.items()
        if source.source == "xiaomi"
    )
)

SUPPORTED_METRICS = tuple(sorted(METRIC_SOURCES))

MAX_DAILY_REPORT_DAYS = 31
DAILY_REPORTS_FETCH_TIMEOUT_SECONDS = 30.0
SLEEP_DAILY_REPORT_TIMEOUT_SECONDS = 15.0

_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_SAFE_ERROR_CODE_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,80}$")
_DAILY_REPORT_SENSITIVE_KEYS = frozenset({
    "uid",
    "user_id",
    "userid",
    "c_user_id",
    "sid",
    "did",
    "device_id",
    "mac",
    "mac_address",
    "token",
    "service_token",
    "pass_token",
    "ssecurity",
    "cookie",
    "cookies",
    "phone",
    "email",
    "real_name",
    "id_card",
})
_DAILY_REPORT_VERBOSE_LIST_KEYS = frozenset({
    "segment_details",
    "segments",
    "items",
    "samples",
    "points",
    "details",
    "stage_details",
    "raw_data",
    "waveform",
    "ecg_data",
    "signal",
    "wave",
})


def _parse_strict_iso_date(value: Any, field_name: str) -> date:
    if not isinstance(value, str):
        raise ValueError(f"{field_name} must be an ISO date (YYYY-MM-DD)")
    text = value.strip()
    if not _ISO_DATE_RE.fullmatch(text):
        raise ValueError(f"{field_name} must be an ISO date (YYYY-MM-DD)")
    try:
        return date.fromisoformat(text)
    except ValueError as exc:
        raise ValueError(f"{field_name} must be an ISO date (YYYY-MM-DD)") from exc


def _resolve_daily_report_window(
    start_day: str | None,
    end_day: str | None,
    report_timezone: ZoneInfo,
) -> tuple[date, date]:
    has_start = start_day is not None and (not isinstance(start_day, str) or bool(start_day.strip()))
    has_end = end_day is not None and (not isinstance(end_day, str) or bool(end_day.strip()))

    if not has_start and not has_end:
        today = datetime.now(report_timezone).date()
        return today, today
    if not has_start and has_end:
        raise ValueError("start_day is required when end_day is provided")

    resolved_start = _parse_strict_iso_date(start_day, "start_day")
    resolved_end = (
        _parse_strict_iso_date(end_day, "end_day") if has_end else resolved_start
    )
    if resolved_end < resolved_start:
        raise ValueError("end_day must be on or after start_day")
    day_count = (resolved_end - resolved_start).days + 1
    if day_count > MAX_DAILY_REPORT_DAYS:
        raise ValueError(
            f"Date range cannot exceed {MAX_DAILY_REPORT_DAYS} days (inclusive); "
            f"requested {day_count} days"
        )
    return resolved_start, resolved_end


def _validate_daily_report_metrics(metrics: list[str] | None) -> list[str]:
    if metrics is None:
        return list(DAILY_KEYS)
    if not isinstance(metrics, list):
        raise ValueError("metrics must be a list of supported daily report keys")
    if not metrics:
        raise ValueError(
            f"metrics must not be empty; supported metrics: {', '.join(DAILY_KEYS)}"
        )
    supported_set = set(DAILY_KEYS)
    invalid = [repr(item) for item in metrics if not isinstance(item, str) or item not in supported_set]
    if invalid:
        raise ValueError(
            f"Unsupported daily report metric(s): {', '.join(invalid)}. "
            f"Supported metrics: {', '.join(DAILY_KEYS)}"
        )
    return list(dict.fromkeys(metrics))


def _sanitize_error_code(raw_error: Any, default: str = "upstream_fetch_error") -> str:
    if isinstance(raw_error, str):
        candidate = raw_error.strip()
        if _SAFE_ERROR_CODE_RE.fullmatch(candidate):
            return candidate
    return default


def _strip_sensitive_keys(value: Any) -> Any:
    if isinstance(value, Mapping):
        cleaned: dict[str, Any] = {}
        for k, v in value.items():
            if not isinstance(k, str) or k.lower() in _DAILY_REPORT_SENSITIVE_KEYS:
                continue
            cleaned[k] = _strip_sensitive_keys(v)
        return cleaned
    if isinstance(value, list):
        return [_strip_sensitive_keys(item) for item in value]
    return value


def _approx_json_size(value: Any) -> int:
    try:
        return len(json.dumps(value, ensure_ascii=False, separators=(",", ":")))
    except (TypeError, ValueError):
        return 0


def _compact_daily_value(
    value: Any,
    *,
    metric: str,
    multi_day: bool,
    compacted_fields: set[str],
    depth: int = 0,
) -> Any:
    if isinstance(value, Mapping):
        out: dict[str, Any] = {}
        for k, v in value.items():
            if not isinstance(k, str) or k.lower() in _DAILY_REPORT_SENSITIVE_KEYS:
                continue
            if v is None:
                continue
            if isinstance(v, bool):
                out[k] = v
                continue
            if isinstance(v, (int, float)):
                if isinstance(v, float) and not math.isfinite(v):
                    continue
                out[k] = v
                continue
            if isinstance(v, str):
                if v != "":
                    out[k] = v
                continue
            if isinstance(v, Mapping):
                nested = _compact_daily_value(
                    v,
                    metric=metric,
                    multi_day=multi_day,
                    compacted_fields=compacted_fields,
                    depth=depth + 1,
                )
                if isinstance(nested, dict) and nested:
                    out[k] = nested
                continue
            if isinstance(v, list):
                if not v:
                    continue
                key_lower = k.lower()
                is_verbose_key = key_lower in _DAILY_REPORT_VERBOSE_LIST_KEYS
                should_compact = False
                if multi_day:
                    if is_verbose_key or len(v) > 48 or _approx_json_size(v) > 4096:
                        should_compact = True
                else:
                    if depth >= 1 and is_verbose_key and (
                        len(v) > 20 or _approx_json_size(v) > 2048
                    ):
                        should_compact = True
                    elif len(v) > 100 or _approx_json_size(v) > 16384:
                        should_compact = True

                if should_compact:
                    count_key = f"{k}_count"
                    if count_key not in out:
                        out[count_key] = len(v)
                    compacted_fields.add(f"{metric}.{k}")
                    continue

                cleaned_items: list[Any] = []
                for item in v:
                    cleaned_item = _compact_daily_value(
                        item,
                        metric=metric,
                        multi_day=multi_day,
                        compacted_fields=compacted_fields,
                        depth=depth + 1,
                    )
                    if cleaned_item is not None and cleaned_item != {} and cleaned_item != []:
                        cleaned_items.append(cleaned_item)
                if cleaned_items:
                    out[k] = cleaned_items
        return out
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        if isinstance(value, float) and not math.isfinite(value):
            return None
        return value
    if isinstance(value, str):
        return value if value != "" else None
    if isinstance(value, list):
        cleaned_list = [
            item
            for item in (
                _compact_daily_value(
                    el,
                    metric=metric,
                    multi_day=multi_day,
                    compacted_fields=compacted_fields,
                    depth=depth + 1,
                )
                for el in value
            )
            if item is not None and item != {} and item != []
        ]
        return cleaned_list or None
    return None


async def _invoke_daily_report_fetcher(
    fetcher: Callable[[list[str], date, date], Any],
    keys: list[str],
    start_day: date,
    end_day: date,
    *,
    timeout_seconds: float,
) -> Any:
    if inspect.iscoroutinefunction(fetcher):
        return await asyncio.wait_for(
            fetcher(keys, start_day, end_day),
            timeout=timeout_seconds,
        )
    result = await asyncio.wait_for(
        asyncio.to_thread(fetcher, keys, start_day, end_day),
        timeout=timeout_seconds,
    )
    if inspect.isawaitable(result):
        return await asyncio.wait_for(result, timeout=timeout_seconds)
    return result


def _extract_sleep_daily_report(
    raw_payload: Any,
    target_date: date,
) -> tuple[dict[str, Any] | None, str | None]:
    if not isinstance(raw_payload, Mapping):
        return None, "invalid_daily_report_payload"

    day_iso = target_date.isoformat()
    raw_days = raw_payload.get("days")
    day_entry = raw_days.get(day_iso) if isinstance(raw_days, Mapping) else None
    sleep_value = day_entry.get("sleep") if isinstance(day_entry, Mapping) else None

    daily_report: dict[str, Any] | None = None
    if isinstance(sleep_value, Mapping):
        cleaned = _strip_sensitive_keys(sleep_value)
        if isinstance(cleaned, dict) and cleaned:
            daily_report = cleaned

    daily_report_error: str | None = None
    raw_errors = raw_payload.get("errors")
    if isinstance(raw_errors, Mapping):
        raw_err = raw_errors.get("sleep")
        if raw_err is None and daily_report is None and raw_errors:
            raw_err = next(iter(raw_errors.values()), None)
        if raw_err is not None:
            daily_report_error = _sanitize_error_code(raw_err)

    return daily_report, daily_report_error


def _format_daily_reports_response(
    raw_payload: Any,
    *,
    start_day: date,
    end_day: date,
    requested_metrics: list[str],
    timezone_name: str,
    fallback_error: str | None = None,
) -> dict[str, object]:
    day_count = (end_day - start_day).days + 1
    expected_days = [
        (start_day + timedelta(days=offset)).isoformat()
        for offset in range(day_count)
    ]

    days_out: dict[str, dict[str, Any]] = {}
    errors_out: dict[str, str] = {}
    empty_days: list[str] = []
    present_counts: dict[str, int] = {metric: 0 for metric in requested_metrics}
    compacted_fields: set[str] = set()
    source_name = "xiaomi_daily_report"

    if fallback_error is not None:
        errors_out = {metric: fallback_error for metric in requested_metrics}
        empty_days = list(expected_days)
    elif not isinstance(raw_payload, Mapping):
        errors_out = {
            metric: "invalid_daily_report_payload" for metric in requested_metrics
        }
        empty_days = list(expected_days)
    else:
        raw_source = raw_payload.get("source")
        if isinstance(raw_source, str) and raw_source.strip():
            source_name = raw_source.strip()

        raw_errors = raw_payload.get("errors")
        if isinstance(raw_errors, Mapping):
            for err_key, err_val in raw_errors.items():
                if not isinstance(err_key, str) or not err_key:
                    continue
                if err_key in requested_metrics or _SAFE_ERROR_CODE_RE.fullmatch(err_key):
                    errors_out[err_key] = _sanitize_error_code(err_val)

        raw_days = raw_payload.get("days")
        raw_days_map = raw_days if isinstance(raw_days, Mapping) else {}
        multi_day = day_count > 1

        for day_iso in expected_days:
            raw_day_entry = raw_days_map.get(day_iso)
            if not isinstance(raw_day_entry, Mapping):
                empty_days.append(day_iso)
                continue
            day_metrics: dict[str, Any] = {}
            for metric in requested_metrics:
                raw_metric_val = raw_day_entry.get(metric)
                if not isinstance(raw_metric_val, Mapping):
                    continue
                compacted = _compact_daily_value(
                    raw_metric_val,
                    metric=metric,
                    multi_day=multi_day,
                    compacted_fields=compacted_fields,
                )
                if isinstance(compacted, dict) and compacted:
                    day_metrics[metric] = compacted
                    present_counts[metric] += 1
            if day_metrics:
                days_out[day_iso] = day_metrics
            else:
                empty_days.append(day_iso)

    metrics_missing_all_days = [
        metric for metric in requested_metrics if present_counts[metric] == 0
    ]
    missing_all_set = set(metrics_missing_all_days)
    partial_day_missing: dict[str, list[str]] = {}
    for day_iso, day_metrics in days_out.items():
        missing_for_day = [
            metric
            for metric in requested_metrics
            if metric not in day_metrics and metric not in missing_all_set
        ]
        if missing_for_day:
            partial_day_missing[day_iso] = missing_for_day

    return {
        "start_day": start_day.isoformat(),
        "end_day": end_day.isoformat(),
        "day_count": day_count,
        "timezone": timezone_name,
        "requested_metrics": list(requested_metrics),
        "days": days_out,
        "errors": errors_out,
        "missing": {
            "empty_days": empty_days,
            "metrics_missing_all_days": metrics_missing_all_days,
            "partial_day_missing": partial_day_missing,
            "note": (
                "Metrics without data for a date are omitted from days[date]. "
                "Check errors for upstream fetch failures; absence without an error "
                "means no Xiaomi daily report data was returned for that day/metric."
            ),
        },
        "compaction": {
            "multi_day": day_count > 1,
            "compacted_fields": sorted(compacted_fields),
            "note": (
                "Verbose segment/detail arrays were summarized via *_count fields to keep "
                "responses compact; query a single day for full segment details."
                if compacted_fields
                else "No verbose detail arrays required compaction."
            ),
        },
        "source": source_name,
        "provenance": {
            "fetch_mode": "on_demand_xiaomi_cloud",
            "storage": "not_persisted_to_db",
            "metric_keys_count": len(DAILY_KEYS),
            "report_categories_count": 9,
            "heart_rate_note": (
                "heart_rate includes daily heart rate and heart rate zone aggregates "
                "(9 verified Xiaomi daily report categories across 8 metric keys)."
            ),
            "units_note": (
                "Original Xiaomi daily report field names and numeric values are preserved "
                "without unit guessing."
            ),
        },
    }


class MCPDiagnosticsMiddleware:
    """Log MCP method names and tools/list counts without request parameters."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope.get("type") != "http" or scope.get("path") != "/mcp":
            await self.app(scope, receive, send)
            return

        captured_messages: list[Message] = []
        request_body = bytearray()
        while True:
            message = await receive()
            captured_messages.append(message)
            if message.get("type") != "http.request":
                break
            body = message.get("body", b"")
            if isinstance(body, bytes):
                request_body.extend(body)
            if not message.get("more_body", False):
                break

        request_method = self._jsonrpc_method(bytes(request_body))
        if request_method:
            logger.info("MCP request method=%s", request_method)

        replay_index = 0

        async def replay_receive() -> Message:
            nonlocal replay_index
            if replay_index < len(captured_messages):
                message = captured_messages[replay_index]
                replay_index += 1
                return message
            return await receive()

        response_body = bytearray()

        async def send_with_diagnostics(message: Message) -> None:
            if message.get("type") == "http.response.body" and request_method == "tools/list":
                body = message.get("body", b"")
                if isinstance(body, bytes):
                    response_body.extend(body)
                if not message.get("more_body", False):
                    tool_count = self._tools_count(bytes(response_body))
                    if tool_count is not None:
                        logger.info("MCP tools/list result tools=%d", tool_count)
            await send(message)

        await self.app(scope, replay_receive, send_with_diagnostics)

    @staticmethod
    def _jsonrpc_method(body: bytes) -> str | None:
        try:
            payload = json.loads(body)
        except (json.JSONDecodeError, UnicodeDecodeError):
            return None
        if not isinstance(payload, dict):
            return None
        method = payload.get("method")
        return method if isinstance(method, str) and method else None

    @staticmethod
    def _tools_count(body: bytes) -> int | None:
        try:
            payload: Any = json.loads(body)
        except (json.JSONDecodeError, UnicodeDecodeError):
            return None
        if not isinstance(payload, dict):
            return None
        result = payload.get("result")
        if not isinstance(result, dict):
            return None
        tools = result.get("tools")
        if not isinstance(tools, list):
            return None
        return len(tools)


def _default_health_reader(settings: MCPSettings | LocalMCPSettings) -> Any:
    app_settings = load_settings()
    fallback_url = getattr(settings, "supabase_project_url", None)
    reader = build_health_reader(
        app_settings,
        fallback_supabase_url=fallback_url,
        supabase_cls=NormalizedHealthReader,
    )
    if reader is None:
        raise RuntimeError(
            "Storage backend is required for health data queries "
            "(configure DATABASE_URL or SUPABASE_SERVICE_ROLE_KEY)"
        )
    return reader


def _wake_store(settings: MCPSettings | LocalMCPSettings) -> Any:
    app_settings = load_settings()
    fallback_url = getattr(settings, "supabase_project_url", None)
    store = build_wake_store(
        app_settings,
        fallback_supabase_url=fallback_url,
        supabase_cls=WakeStore,
    )
    if store is None:
        raise RuntimeError(
            "Storage backend is required for wake endpoints "
            "(configure DATABASE_URL or SUPABASE_SERVICE_ROLE_KEY)"
        )
    return store


def _default_wake_probe_service(
    settings: MCPSettings | LocalMCPSettings,
    manager: SyncJobManager | None,
) -> UnlockProbeService:
    store = _wake_store(settings)
    return UnlockProbeService(
        store=store,
        sync_manager=manager or get_default_sync_manager(),
        report_service=SleepReportService(store=store),
    )


def _default_location_update_service(
    settings: MCPSettings | LocalMCPSettings,
) -> LocationUpdateService:
    return LocationUpdateService(
        store=_wake_store(settings),
        weather=WakeWeather(),
    )


def _default_wake_context_service(
    settings: MCPSettings | LocalMCPSettings,
) -> WakeContextService:
    reader = _default_health_reader(settings)
    store = _wake_store(settings)
    timezone_name = os.getenv("WAKE_TIMEZONE", "Asia/Shanghai")
    report_timezone = ZoneInfo(timezone_name)
    return WakeContextService(
        store=store,
        weather=WakeWeather(),
        health=MorningHealthService(
            reader=reader,
            timezone=report_timezone,
            algo_curse_file=settings.algo_curse_file,
            algo_curse_max_age_days=settings.algo_curse_max_age_days,
        ),
        timezone_name=timezone_name,
    )


def _wait_for_sync(manager: SyncJobManager, timeout_seconds: float = 180.0) -> dict[str, object]:
    job = manager.start(None)
    job_id = job.get("job_id")
    if not isinstance(job_id, str):
        raise RuntimeError("sync manager did not return a job id")
    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        current = manager.status(job_id)
        status = current.get("status")
        if status == "completed":
            result = current.get("result")
            return result if isinstance(result, dict) else current
        if status == "failed":
            raise RuntimeError(str(current.get("error") or "Xiaomi synchronization failed"))
        time.sleep(0.2)
    raise TimeoutError("Xiaomi synchronization did not finish within 180 seconds")


def _register_mcp_tools(
    mcp: MCPServer,
    settings: MCPSettings | LocalMCPSettings,
    *,
    health_reader: Any | None = None,
    manager: SyncJobManager | None = None,
    sync_runner: Callable[[], dict[str, object]] | None = None,
    wake_context_service: Any | None = None,
    intensity_repair_runner: Callable[..., dict[str, object]] | None = None,
    daily_report_fetcher: Callable[[list[str], date, date], Any] | None = None,
) -> None:

    @mcp.tool()
    def get_available_metrics() -> dict[str, object]:
        """List health metrics currently supported by normalized storage."""
        return {
            "metrics": list(SUPPORTED_METRICS),
            "source": "normalized_storage",
        }

    @mcp.tool()
    def get_morning_context(report_id: str) -> dict[str, object]:
        """Return one report context without exposing coordinates."""
        service = wake_context_service or _default_wake_context_service(settings)
        return service.get(report_id)

    @mcp.tool()
    def get_cycle_summary(as_of: str | None = None) -> dict[str, object]:
        """Return verified Xiaomi cycle/ovulation summary, calendar fallback provenance, and 60-day skin-temperature coverage without downloading FDS files."""
        timezone_name = os.getenv("WAKE_TIMEZONE", "Asia/Shanghai")
        report_timezone = ZoneInfo(timezone_name)
        if as_of is None or not str(as_of).strip():
            target_date = datetime.now(report_timezone).date()
        else:
            try:
                target_date = date.fromisoformat(str(as_of).strip())
            except ValueError as exc:
                raise ValueError("as_of must be an ISO date (YYYY-MM-DD)") from exc
        reader = health_reader or _default_health_reader(settings)
        service = MorningHealthService(
            reader=reader,
            timezone=report_timezone,
            algo_curse_file=settings.algo_curse_file,
            algo_curse_max_age_days=settings.algo_curse_max_age_days,
        )
        cycle, menstruation_coverage = service.build_cycle(target_date)
        return {
            "as_of": target_date.isoformat(),
            "timezone": report_timezone.key,
            **cycle,
            "menstruation_coverage": menstruation_coverage,
        }

    @mcp.tool(
        annotations=ToolAnnotations(
            read_only_hint=True, destructive_hint=False,
            idempotent_hint=True, open_world_hint=True,
        ),
        structured_output=True,
    )
    async def get_user_profile(include_birth: bool = False) -> dict[str, object]:
        """Read Xiaomi cloud profile, active rings and daily goals (steps, kcal, stand count, sleep minutes). Only request birth date when explicitly needed."""
        from .user_profile import fetch_user_profile

        return await asyncio.to_thread(fetch_user_profile, include_birth=include_birth)

    @mcp.tool()
    async def get_daily_reports(
        start_day: str | None = None,
        end_day: str | None = None,
        metrics: list[str] | None = None,
    ) -> dict[str, object]:
        """Fetch on-demand Xiaomi daily aggregate reports across 8 keys (9 categories; heart_rate includes heart rate zones) for up to 31 inclusive days."""
        timezone_name = os.getenv("WAKE_TIMEZONE", "Asia/Shanghai")
        report_timezone = ZoneInfo(timezone_name)
        resolved_start, resolved_end = _resolve_daily_report_window(
            start_day, end_day, report_timezone
        )
        resolved_metrics = _validate_daily_report_metrics(metrics)
        fetcher = daily_report_fetcher or fetch_daily_reports

        try:
            raw_payload = await _invoke_daily_report_fetcher(
                fetcher,
                resolved_metrics,
                resolved_start,
                resolved_end,
                timeout_seconds=DAILY_REPORTS_FETCH_TIMEOUT_SECONDS,
            )
        except TimeoutError:
            logger.warning("get_daily_reports fetch timed out")
            return _format_daily_reports_response(
                None,
                start_day=resolved_start,
                end_day=resolved_end,
                requested_metrics=resolved_metrics,
                timezone_name=report_timezone.key,
                fallback_error="fetch_timeout",
            )
        except Exception as exc:
            logger.warning(
                "get_daily_reports fetch failed type=%s", type(exc).__name__
            )
            return _format_daily_reports_response(
                None,
                start_day=resolved_start,
                end_day=resolved_end,
                requested_metrics=resolved_metrics,
                timezone_name=report_timezone.key,
                fallback_error="daily_report_fetch_failed",
            )

        return _format_daily_reports_response(
            raw_payload,
            start_day=resolved_start,
            end_day=resolved_end,
            requested_metrics=resolved_metrics,
            timezone_name=report_timezone.key,
        )

    @mcp.tool()
    async def get_sleep_summary(day: str | None = None) -> dict[str, object]:
        """Return a Xiaomi Health-compatible daily sleep summary for a local sleep day (YYYY-MM-DD)."""
        timezone_name = os.getenv("WAKE_TIMEZONE", "Asia/Shanghai")
        report_timezone = ZoneInfo(timezone_name)
        if day is None or not str(day).strip():
            target_date = datetime.now(report_timezone).date()
        else:
            target_date = _parse_strict_iso_date(day, "day")
        reader = health_reader or _default_health_reader(settings)

        daily_report: dict[str, Any] | None = None
        daily_report_error: str | None = None

        fetcher = (
            daily_report_fetcher
            if daily_report_fetcher is not None
            else (None if health_reader is not None else fetch_daily_reports)
        )
        if fetcher is not None:
            try:
                raw_payload = await _invoke_daily_report_fetcher(
                    fetcher,
                    ["sleep"],
                    target_date,
                    target_date,
                    timeout_seconds=SLEEP_DAILY_REPORT_TIMEOUT_SECONDS,
                )
            except TimeoutError:
                logger.warning("get_sleep_summary daily_report fetch timed out")
                daily_report_error = "fetch_timeout"
            except Exception as exc:
                logger.warning(
                    "get_sleep_summary daily_report fetch failed type=%s",
                    type(exc).__name__,
                )
                daily_report_error = "daily_report_fetch_failed"
            else:
                daily_report, daily_report_error = _extract_sleep_daily_report(
                    raw_payload, target_date
                )

        return await asyncio.to_thread(
            build_sleep_summary,
            reader=reader,
            day=target_date,
            timezone=report_timezone,
            daily_report=daily_report,
            daily_report_error=daily_report_error,
        )

    @mcp.tool()
    def repair_intensity_from_heart_rate(
        start_at: str,
        end_at: str,
        maximum_heart_rate: float,
        confirm_write: bool = False,
    ) -> dict[str, object]:
        """Preview missing Xiaomi intensity minutes from heart rate; write only when confirm_write is true."""
        runner = intensity_repair_runner or repair_intensity_window
        return runner(
            start_at=start_at,
            end_at=end_at,
            maximum_heart_rate=maximum_heart_rate,
            confirm_write=confirm_write,
        )

    @mcp.tool()
    def get_health_data(
        metric: str,
        start_at: str,
        end_at: str,
        limit: int = 500,
    ) -> dict[str, object]:
        """Query normalized health records in an ISO-8601 time window."""
        if metric not in SUPPORTED_METRICS:
            raise ValueError(f"Unsupported metric: {metric}")
        reader = health_reader or _default_health_reader(settings)
        return reader.query(metric, start_at=start_at, end_at=end_at, limit=limit)

    @mcp.tool()
    def get_health_bundle(
        queries: list[dict[str, Any]],
        sync_policy: str = "if_needed",
    ) -> dict[str, object]:
        """Read several Xiaomi health metrics at once; optionally refresh Xiaomi once when coverage needs it."""
        for query in queries:
            metric = query.get("metric") if isinstance(query, dict) else None
            if metric not in XIAOMI_SYNC_METRICS:
                raise ValueError(f"Unsupported bundle metric: {metric}")
            if not query.get("start_at") or not query.get("end_at"):
                raise ValueError("Each bundle query requires start_at and end_at")
        reader = health_reader or _default_health_reader(settings)
        if sync_runner is not None:
            blocking_sync = sync_runner
        else:
            assert manager is not None
            blocking_sync = lambda: _wait_for_sync(manager)
        return HealthBundleService(reader=reader, sync_runner=blocking_sync).get_bundle(
            queries,
            sync_policy=sync_policy,
        )

    @mcp.tool()
    def get_data_coverage(
        metric: str,
        start_at: str,
        end_at: str,
    ) -> dict[str, object]:
        """Describe normalized Xiaomi coverage, including persisted historical source checks."""
        if metric not in XIAOMI_SYNC_METRICS:
            return {"metric": metric, "start_at": start_at, "end_at": end_at, "status": "unsupported"}

        reader = health_reader or _default_health_reader(settings)
        local = reader.coverage(metric, start_at=start_at, end_at=end_at)
        latest_sync = None
        if manager is not None and hasattr(manager, "latest_for_metric"):
            latest_sync = manager.latest_for_metric(metric)

        source_checked_at = None
        sync_failed = False
        if isinstance(latest_sync, dict):
            status = latest_sync.get("status")
            completed_at = latest_sync.get("completed_at")
            if status in {"completed", "failed"} and isinstance(completed_at, str):
                source_checked_at = completed_at
            sync_failed = status == "failed"

        if latest_sync is None and hasattr(reader, "source_check"):
            persisted = reader.source_check(metric)
            if isinstance(persisted, dict):
                checked_at = persisted.get("source_checked_at")
                if isinstance(checked_at, str):
                    source_checked_at = checked_at
                sync_failed = persisted.get("source_check_status") == "failed"

        checks: list[dict[str, Any]] = []
        if hasattr(reader, "range_checks"):
            loaded = reader.range_checks(metric, start_at=start_at, end_at=end_at)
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

    if sync_runner is not None:
        @mcp.tool(name="sync_now")
        def sync_now_legacy() -> dict[str, object]:
            return sync_runner()

        @mcp.tool()
        def get_sync_status(job_id: str) -> dict[str, object]:
            return {"job_id": job_id, "status": "not_found"}
    else:
        assert manager is not None

        @mcp.tool(name="sync_now")
        def sync_now_background(metric: str | None = None) -> dict[str, object]:
            """Start recent Xiaomi synchronization and return a durable job id immediately."""
            if metric is not None and metric not in XIAOMI_SYNC_METRICS:
                raise ValueError(f"Unsupported Xiaomi sync metric: {metric}")
            return manager.start(metric)

        @mcp.tool()
        def backfill_health_data(
            metric: str,
            start_at: str,
            end_at: str,
        ) -> dict[str, object]:
            """Re-fetch one Xiaomi metric over an exact ISO-8601 historical range."""
            if metric not in XIAOMI_SYNC_METRICS:
                raise ValueError(f"Unsupported Xiaomi backfill metric: {metric}")
            return manager.start_backfill(metric, start_at, end_at)

        @mcp.tool()
        def get_sync_status(job_id: str) -> dict[str, object]:
            """Return recent-sync or historical-backfill job status."""
            return manager.status(job_id)


def create_stdio_mcp_server(
    settings: LocalMCPSettings | None = None,
    *,
    health_reader: Any | None = None,
    sync_manager: SyncJobManager | None = None,
    sync_runner: Callable[[], dict[str, object]] | None = None,
    wake_context_service: Any | None = None,
    intensity_repair_runner: Callable[..., dict[str, object]] | None = None,
    daily_report_fetcher: Callable[[list[str], date, date], Any] | None = None,
) -> MCPServer:
    """Create a local-only stdio MCP server (no HTTP listener, no remote exposure)."""
    resolved = settings or load_local_mcp_settings()
    manager = sync_manager or (None if sync_runner is not None else get_default_sync_manager())
    mcp = MCPServer(
        "Mi Health Link",
        description="Private normalized health data access plus Xiaomi synchronization tools.",
        icons=_server_icons_stdio(),
    )
    _register_mcp_tools(
        mcp,
        resolved,
        health_reader=health_reader,
        manager=manager,
        sync_runner=sync_runner,
        wake_context_service=wake_context_service,
        intensity_repair_runner=intensity_repair_runner,
        daily_report_fetcher=daily_report_fetcher,
    )
    return mcp


def create_mcp_server(
    settings: MCPSettings,
    *,
    token_verifier: TokenVerifier | None = None,
    health_reader: Any | None = None,
    sync_manager: SyncJobManager | None = None,
    sync_runner: Callable[[], dict[str, object]] | None = None,
    wake_probe_service: Any | None = None,
    location_update_service: Any | None = None,
    wake_context_service: Any | None = None,
    intensity_repair_runner: Callable[..., dict[str, object]] | None = None,
    daily_report_fetcher: Callable[[list[str], date, date], Any] | None = None,
) -> MCPServer:
    verifier = token_verifier or JWTTokenVerifier(settings)
    manager = sync_manager or (None if sync_runner is not None else get_default_sync_manager())
    mcp = MCPServer(
        "Mi Health Link",
        description="Private normalized health data access plus Xiaomi synchronization tools.",
        icons=_server_icons_http(settings.public_url),
        token_verifier=verifier,
        auth=AuthSettings(
            issuer_url=AnyHttpUrl(settings.oauth_issuer_url),
            resource_server_url=AnyHttpUrl(settings.public_url),
            required_scopes=list(settings.required_scopes),
        ),
    )
    _register_mcp_tools(
        mcp,
        settings,
        health_reader=health_reader,
        manager=manager,
        sync_runner=sync_runner,
        wake_context_service=wake_context_service,
        intensity_repair_runner=intensity_repair_runner,
        daily_report_fetcher=daily_report_fetcher,
    )
    background_tasks: set[asyncio.Task[Any]] = set()

    @mcp.custom_route("/health", methods=["GET"])
    async def health(_: Request) -> JSONResponse:
        active_sync_jobs = 0
        if manager is not None and hasattr(manager, "active_job_count"):
            active_sync_jobs = manager.active_job_count()
        return JSONResponse({"status": "ok", "active_sync_jobs": active_sync_jobs})

    @mcp.custom_route("/icon.png", methods=["GET", "HEAD"])
    async def server_icon(_: Request) -> Response:
        return _icon_response()

    @mcp.custom_route("/favicon.ico", methods=["GET", "HEAD"])
    async def server_favicon(_: Request) -> Response:
        return _icon_response()

    def wake_auth_error(request: Request) -> JSONResponse | None:
        expected = (os.getenv("WAKE_PROBE_TOKEN") or "").strip()
        if not expected:
            return JSONResponse(
                {"ok": False, "status": "not_configured"},
                status_code=503,
            )
        authorization = request.headers.get("authorization") or ""
        scheme, separator, supplied = authorization.partition(" ")
        if (
            separator != " "
            or scheme.lower() != "bearer"
            or not supplied
            or not secrets.compare_digest(supplied, expected)
        ):
            return JSONResponse(
                {"ok": False, "status": "unauthorized"},
                status_code=401,
            )
        return None

    @mcp.custom_route("/api/location-update", methods=["POST"])
    async def location_update_route(request: Request) -> JSONResponse:
        auth_error = wake_auth_error(request)
        if auth_error is not None:
            return auth_error
        received_at = datetime.now(timezone.utc)
        try:
            payload = await request.json()
            parse_location_update_payload(payload, received_at=received_at)
        except (json.JSONDecodeError, UnicodeDecodeError, TypeError, ValueError):
            return JSONResponse(
                {"ok": False, "status": "invalid_request"},
                status_code=400,
            )
        service = location_update_service or _default_location_update_service(settings)
        try:
            result = await asyncio.to_thread(
                service.process, payload, received_at=received_at
            )
        except Exception as exc:
            logger.error(
                "location_update processing_failed type=%s", type(exc).__name__
            )
            return JSONResponse(
                {"ok": False, "status": "service_error"},
                status_code=500,
            )
        return JSONResponse(result.as_dict(), status_code=200 if result.ok else 502)

    @mcp.custom_route("/api/wake-probe", methods=["POST"])
    async def wake_probe_route(request: Request) -> JSONResponse:
        auth_error = wake_auth_error(request)
        if auth_error is not None:
            return auth_error
        received_at = datetime.now(timezone.utc)
        try:
            payload = await request.json()
            parse_unlock_payload(
                payload,
                received_at=received_at,
                expected_device=os.getenv("WAKE_PROBE_DEVICE", "primary_phone"),
            )
        except (json.JSONDecodeError, UnicodeDecodeError, TypeError, ValueError):
            return JSONResponse(
                {"ok": False, "status": "invalid_request"},
                status_code=400,
            )
        service = wake_probe_service or _default_wake_probe_service(settings, manager)

        async def process_in_background() -> None:
            try:
                result = await asyncio.to_thread(
                    service.process, payload, received_at=received_at
                )
                logger.info("wake_probe background_status=%s", result.status)
            except Exception as exc:
                logger.error(
                    "wake_probe processing_failed type=%s", type(exc).__name__
                )

        task = asyncio.create_task(process_in_background())
        background_tasks.add(task)
        task.add_done_callback(background_tasks.discard)
        return JSONResponse({"ok": True, "status": "accepted"}, status_code=202)

    @mcp.custom_route("/oauth/consent", methods=["GET"])
    async def oauth_consent(request: Request) -> Response:
        return oauth_consent_response(request, settings)

    @mcp.custom_route("/oauth/consent.js", methods=["GET"])
    async def oauth_consent_script(_: Request) -> Response:
        return oauth_consent_script_response()

    return mcp


def _transport_security(settings: MCPSettings) -> TransportSecuritySettings:
    parsed = urlsplit(settings.public_url)
    hostname = parsed.hostname
    if not hostname:
        raise ValueError("MCP_PUBLIC_URL must contain a hostname")
    origin = f"{parsed.scheme}://{parsed.netloc}"
    return TransportSecuritySettings(
        allowed_hosts=[hostname, f"{hostname}:*", "127.0.0.1:*", "localhost:*"],
        allowed_origins=[origin],
    )


def create_mcp_app(
    settings: MCPSettings,
    *,
    token_verifier: TokenVerifier | None = None,
    health_reader: Any | None = None,
    sync_manager: SyncJobManager | None = None,
    sync_runner: Callable[[], dict[str, object]] | None = None,
    wake_probe_service: Any | None = None,
    location_update_service: Any | None = None,
    wake_context_service: Any | None = None,
    daily_report_fetcher: Callable[[list[str], date, date], Any] | None = None,
):
    mcp = create_mcp_server(
        settings,
        token_verifier=token_verifier,
        health_reader=health_reader,
        sync_manager=sync_manager,
        sync_runner=sync_runner,
        wake_probe_service=wake_probe_service,
        location_update_service=location_update_service,
        wake_context_service=wake_context_service,
        daily_report_fetcher=daily_report_fetcher,
    )
    app = mcp.streamable_http_app(
        host=settings.host,
        json_response=True,
        stateless_http=True,
        transport_security=_transport_security(settings),
    )
    return MCPDiagnosticsMiddleware(app)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="mi-health-link-mcp")
    parser.add_argument(
        "--transport",
        choices=("http", "stdio"),
        default=None,
        help="Transport mode: 'http' (remote OAuth-protected Streamable HTTP, default) or 'stdio' (local process pipe).",
    )
    return parser


def main(argv: list[str] | None = None) -> None:
    args = build_parser().parse_args(argv or [])
    load_dotenv(dotenv_path=find_dotenv(usecwd=True) or None)
    env_transport = (os.getenv("MCP_TRANSPORT") or "http").strip().lower() or "http"
    if env_transport == "streamable-http":
        env_transport = "http"
    transport = args.transport or env_transport
    if transport not in {"http", "stdio"}:
        raise ValueError(
            f"Unsupported MCP_TRANSPORT: {transport!r} (expected 'http' or 'stdio')"
        )

    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)

    if transport == "stdio":
        # Keep stdout strictly clean for MCP JSON-RPC frames.
        logging.basicConfig(stream=sys.stderr, level=logging.WARNING, force=True)
        local_settings = load_local_mcp_settings()
        mcp = create_stdio_mcp_server(local_settings)
        mcp.run(transport="stdio")
        return

    import uvicorn

    settings = load_mcp_settings()
    app = create_mcp_app(settings)
    uvicorn.run(
        app,
        host=settings.host,
        port=settings.port,
        access_log=False,
    )


def cli() -> None:
    main(sys.argv[1:])


if __name__ == "__main__":
    cli()
