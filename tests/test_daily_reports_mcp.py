from __future__ import annotations

import asyncio
from datetime import date, datetime
import time
from typing import Any
from zoneinfo import ZoneInfo

from mcp import Client
import pytest

from mi_health_link import mcp_server
from mi_health_link.daily_reports import DAILY_KEYS
from mi_health_link.mcp_config import MCPSettings
from mi_health_link.mcp_server import create_mcp_server


SHANGHAI = ZoneInfo("Asia/Shanghai")


class RejectAllVerifier:
    async def verify_token(self, token: str):
        return None


class DummyHealthReader:
    def __init__(self) -> None:
        self.queries: list[tuple[str, str, str, int | None]] = []

    def query(self, metric: str, *, start_at: str, end_at: str, limit: int = 500) -> dict[str, Any]:
        self.queries.append((metric, start_at, end_at, limit))
        return {
            "metric": metric,
            "count": 1,
            "records": [{"measured_at": start_at, "value": 72}],
        }

    def query_all(self, metric: str, *, start_at: str, end_at: str) -> dict[str, Any]:
        self.queries.append((metric, start_at, end_at, None))
        return {"metric": metric, "count": 0, "records": []}


def _settings() -> MCPSettings:
    return MCPSettings(
        public_url="https://health.example.com/mcp",
        host="127.0.0.1",
        port=8765,
        supabase_issuer_url="https://project.supabase.co/auth/v1",
        supabase_jwks_url="https://project.supabase.co/auth/v1/.well-known/jwks.json",
        allowed_subject="user-123",
        required_scopes=("openid",),
        supabase_project_url="https://project.supabase.co",
        supabase_publishable_key="sb_publishable_example",
    )


def _sample_sleep_report(*, include_huge_nested_items: bool = False) -> dict[str, Any]:
    segment: dict[str, Any] = {
        "bedtime": 1746979200,
        "wake_time": 1747005000,
        "duration": 430,
        "sleep_deep_duration": 95,
    }
    if include_huge_nested_items:
        segment["items"] = [{"state": 2, "t": idx} for idx in range(120)]
    return {
        "sleep_score": 84,
        "total_duration": 430,
        "today_deep_ratio": 22,
        "sleep_deep_duration": 95,
        "sleep_light_duration": 245,
        "sleep_rem_duration": 90,
        "sleep_awake_duration": 0,
        "avg_hr": 58,
        "min_hr": 49,
        "max_hr": 74,
        "avg_spo2": 97,
        "min_spo2": 93,
        "max_spo2": 99,
        "sleep_stage": 2,
        "long_sleep_evaluation": 1,
        "day_sleep_evaluation": 0,
        "segment_details": [segment],
        "uid": "123456789",
        "sid": "watch-should-strip",
        "optional_null": None,
    }


def test_get_daily_reports_registered_and_defaults_to_today_all_eight_keys() -> None:
    calls: list[tuple[list[str], date, date]] = []
    expected_today = datetime.now(SHANGHAI).date()

    def fake_fetcher(keys: list[str], start_day: date, end_day: date) -> dict[str, Any]:
        calls.append((list(keys), start_day, end_day))
        return {
            "days": {
                start_day.isoformat(): {
                    "steps": {"steps": 8123, "distance": 5900},
                    "heart_rate": {
                        "avg_hr": 71,
                        "min_hr": 52,
                        "max_hr": 135,
                        "resting_hr": 58,
                        "zones": [
                            {"zone": 1, "duration": 25},
                            {"zone": 2, "duration": 10},
                        ],
                    },
                }
            },
            "errors": {},
            "source": "xiaomi_daily_report",
        }

    async def run() -> None:
        server = create_mcp_server(
            _settings(),
            token_verifier=RejectAllVerifier(),
            daily_report_fetcher=fake_fetcher,
        )
        async with Client(server, raise_exceptions=True) as client:
            tools = await client.list_tools()
            names = {tool.name for tool in tools.tools}
            assert "get_daily_reports" in names

            result = await client.call_tool("get_daily_reports", {})
            assert result.is_error is False
            data = result.structured_content
            assert data is not None
            assert data["start_day"] == expected_today.isoformat()
            assert data["end_day"] == expected_today.isoformat()
            assert data["day_count"] == 1
            assert data["requested_metrics"] == list(DAILY_KEYS)
            assert len(data["requested_metrics"]) == 8
            assert data["source"] == "xiaomi_daily_report"
            assert data["provenance"]["metric_keys_count"] == 8
            assert data["provenance"]["report_categories_count"] == 9
            assert data["provenance"]["fetch_mode"] == "on_demand_xiaomi_cloud"
            assert data["provenance"]["storage"] == "not_persisted_to_db"
            assert data["days"][expected_today.isoformat()]["steps"] == {
                "steps": 8123,
                "distance": 5900,
            }
            assert len(data["days"][expected_today.isoformat()]["heart_rate"]["zones"]) == 2
            assert data["missing"]["empty_days"] == []
            assert "spo2" in data["missing"]["metrics_missing_all_days"]
            assert "steps" not in data["missing"]["metrics_missing_all_days"]

    asyncio.run(run())
    assert calls == [(list(DAILY_KEYS), expected_today, expected_today)]


def test_get_daily_reports_start_only_and_31_day_boundary() -> None:
    calls: list[tuple[list[str], date, date]] = []

    def fake_fetcher(keys: list[str], start_day: date, end_day: date) -> dict[str, Any]:
        calls.append((list(keys), start_day, end_day))
        return {
            "days": {start_day.isoformat(): {"steps": {"steps": 100}}},
            "errors": {},
            "source": "xiaomi_daily_report",
        }

    async def run() -> None:
        server = create_mcp_server(
            _settings(),
            token_verifier=RejectAllVerifier(),
            daily_report_fetcher=fake_fetcher,
        )
        async with Client(server, raise_exceptions=True) as client:
            single = await client.call_tool(
                "get_daily_reports",
                {"start_day": "2025-05-14", "metrics": ["steps"]},
            )
            assert single.is_error is False
            assert single.structured_content["start_day"] == "2025-05-14"
            assert single.structured_content["end_day"] == "2025-05-14"
            assert single.structured_content["day_count"] == 1

            exact_31 = await client.call_tool(
                "get_daily_reports",
                {
                    "start_day": "2025-05-01",
                    "end_day": "2025-05-31",
                    "metrics": ["steps"],
                },
            )
            assert exact_31.is_error is False
            assert exact_31.structured_content["day_count"] == 31

            too_wide = await client.call_tool(
                "get_daily_reports",
                {
                    "start_day": "2025-05-01",
                    "end_day": "2025-06-01",
                    "metrics": ["steps"],
                },
            )
            assert too_wide.is_error is True

    asyncio.run(run())
    assert calls == [
        (["steps"], date(2025, 5, 14), date(2025, 5, 14)),
        (["steps"], date(2025, 5, 1), date(2025, 5, 31)),
    ]


def test_get_daily_reports_strict_date_and_metric_validation() -> None:
    calls: list[tuple[list[str], date, date]] = []

    def fake_fetcher(keys: list[str], start_day: date, end_day: date) -> dict[str, Any]:
        calls.append((list(keys), start_day, end_day))
        return {"days": {}, "errors": {}, "source": "xiaomi_daily_report"}

    async def run() -> None:
        server = create_mcp_server(
            _settings(),
            token_verifier=RejectAllVerifier(),
            daily_report_fetcher=fake_fetcher,
        )
        async with Client(server, raise_exceptions=True) as client:
            invalid_payloads: list[dict[str, Any]] = [
                {"start_day": "not-a-date"},
                {"start_day": "2025-1-5"},
                {"start_day": "20250514"},
                {"start_day": "2025-02-30"},
                {"start_day": "2025-05-14T00:00:00"},
                {"end_day": "2025-05-14"},
                {"start_day": "2025-05-15", "end_day": "2025-05-14"},
                {"start_day": "2025-05-14", "metrics": []},
                {"start_day": "2025-05-14", "metrics": ["unknown_metric"]},
                {"start_day": "2025-05-14", "metrics": ["sleep", "heart_rate_zones"]},
                {"start_day": "2025-05-14", "metrics": [""]},
            ]
            for payload in invalid_payloads:
                res = await client.call_tool("get_daily_reports", payload)
                assert res.is_error is True, f"Expected error for payload: {payload}"

            assert calls == []

            dedup = await client.call_tool(
                "get_daily_reports",
                {"start_day": "2025-05-14", "metrics": ["steps", "sleep", "steps"]},
            )
            assert dedup.is_error is False
            assert dedup.structured_content["requested_metrics"] == ["steps", "sleep"]

    asyncio.run(run())
    assert calls == [(["steps", "sleep"], date(2025, 5, 14), date(2025, 5, 14))]


def test_get_daily_reports_compaction_preserves_numbers_and_strips_sensitive_keys() -> None:
    def fake_fetcher(keys: list[str], start_day: date, end_day: date) -> dict[str, Any]:
        return {
            "days": {
                "2025-05-12": {
                    "sleep": _sample_sleep_report(include_huge_nested_items=True),
                    "heart_rate": {
                        "avg_hr": 69,
                        "min_hr": 50,
                        "max_hr": 144,
                        "hr_zones": [
                            {"zone": 1, "minutes": 40},
                            {"zone": 2, "minutes": 15},
                            {"zone": 3, "minutes": 0},
                        ],
                    },
                    "steps": {"steps": 0, "distance": 0, "token": "secret-token"},
                    "unrequested_key": {"foo": 1},
                },
                "2025-05-14": {
                    "sleep": _sample_sleep_report(include_huge_nested_items=True),
                },
                "2025-05-20": {
                    "steps": {"steps": 9999},
                },
            },
            "errors": {},
            "source": "xiaomi_daily_report",
        }

    async def run() -> None:
        server = create_mcp_server(
            _settings(),
            token_verifier=RejectAllVerifier(),
            daily_report_fetcher=fake_fetcher,
        )
        async with Client(server, raise_exceptions=True) as client:
            # Single-day keeps compact segment_details while compacting huge nested items
            single = await client.call_tool(
                "get_daily_reports",
                {"start_day": "2025-05-12", "metrics": ["sleep", "steps"]},
            )
            assert single.is_error is False
            single_sleep = single.structured_content["days"]["2025-05-12"]["sleep"]
            assert single_sleep["sleep_score"] == 84
            assert single_sleep["sleep_awake_duration"] == 0
            assert single_sleep["day_sleep_evaluation"] == 0
            assert "uid" not in single_sleep
            assert "sid" not in single_sleep
            assert "optional_null" not in single_sleep
            assert len(single_sleep["segment_details"]) == 1
            assert single_sleep["segment_details"][0]["duration"] == 430
            assert "items" not in single_sleep["segment_details"][0]
            assert single_sleep["segment_details"][0]["items_count"] == 120
            assert single.structured_content["days"]["2025-05-12"]["steps"] == {
                "steps": 0,
                "distance": 0,
            }

            # Multi-day compacts sleep.segment_details to segment_details_count
            multi = await client.call_tool(
                "get_daily_reports",
                {
                    "start_day": "2025-05-12",
                    "end_day": "2025-05-14",
                    "metrics": ["sleep", "heart_rate", "steps", "spo2"],
                },
            )
            assert multi.is_error is False
            data = multi.structured_content
            assert set(data["days"].keys()) == {"2025-05-12", "2025-05-14"}
            assert "2025-05-20" not in data["days"]
            assert "unrequested_key" not in data["days"]["2025-05-12"]

            multi_sleep = data["days"]["2025-05-12"]["sleep"]
            assert multi_sleep["sleep_score"] == 84
            assert multi_sleep["total_duration"] == 430
            assert multi_sleep["today_deep_ratio"] == 22
            assert multi_sleep["sleep_awake_duration"] == 0
            assert "segment_details" not in multi_sleep
            assert multi_sleep["segment_details_count"] == 1
            assert "sleep.segment_details" in data["compaction"]["compacted_fields"]
            assert data["compaction"]["multi_day"] is True

            # Heart rate zones remain intact on multi-day queries
            hr = data["days"]["2025-05-12"]["heart_rate"]
            assert hr["avg_hr"] == 69
            assert hr["hr_zones"] == [
                {"zone": 1, "minutes": 40},
                {"zone": 2, "minutes": 15},
                {"zone": 3, "minutes": 0},
            ]

            # Missing summary accurately captures empty day, all-range missing, and partial missing
            assert data["missing"]["empty_days"] == ["2025-05-13"]
            assert data["missing"]["metrics_missing_all_days"] == ["spo2"]
            assert data["missing"]["partial_day_missing"] == {
                "2025-05-14": ["heart_rate", "steps"]
            }

    asyncio.run(run())


def test_get_daily_reports_sanitizes_upstream_errors_and_handles_exceptions() -> None:
    def partial_error_fetcher(keys: list[str], start_day: date, end_day: date) -> dict[str, Any]:
        return {
            "days": {start_day.isoformat(): {"steps": {"steps": 4500}}},
            "errors": {
                "spo2": "xiaomi_rate_limited",
                "stress": "HTTP 401 Bearer top_secret_token_value",
            },
            "source": "xiaomi_daily_report",
        }

    def exploding_fetcher(keys: list[str], start_day: date, end_day: date) -> dict[str, Any]:
        raise RuntimeError("cookie=secret_pass_token")

    async def run() -> None:
        server = create_mcp_server(
            _settings(),
            token_verifier=RejectAllVerifier(),
            daily_report_fetcher=partial_error_fetcher,
        )
        async with Client(server, raise_exceptions=True) as client:
            res = await client.call_tool(
                "get_daily_reports",
                {"start_day": "2025-05-14", "metrics": ["steps", "spo2", "stress"]},
            )
            assert res.is_error is False
            data = res.structured_content
            assert data["days"]["2025-05-14"]["steps"] == {"steps": 4500}
            assert data["errors"]["spo2"] == "xiaomi_rate_limited"
            assert data["errors"]["stress"] == "upstream_fetch_error"
            assert "top_secret_token_value" not in str(data)

        server_fail = create_mcp_server(
            _settings(),
            token_verifier=RejectAllVerifier(),
            daily_report_fetcher=exploding_fetcher,
        )
        async with Client(server_fail, raise_exceptions=True) as client:
            res = await client.call_tool(
                "get_daily_reports",
                {"start_day": "2025-05-14", "metrics": ["steps", "sleep"]},
            )
            assert res.is_error is False
            data = res.structured_content
            assert data["days"] == {}
            assert data["errors"] == {
                "steps": "daily_report_fetch_failed",
                "sleep": "daily_report_fetch_failed",
            }
            assert "secret_pass_token" not in str(data)

    asyncio.run(run())


def test_get_daily_reports_non_blocking_event_loop_and_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def slow_sync_fetcher(keys: list[str], start_day: date, end_day: date) -> dict[str, Any]:
        time.sleep(0.15)
        return {
            "days": {start_day.isoformat(): {"steps": {"steps": 3210}}},
            "errors": {},
            "source": "xiaomi_daily_report",
        }

    async def run_non_blocking() -> int:
        server = create_mcp_server(
            _settings(),
            token_verifier=RejectAllVerifier(),
            daily_report_fetcher=slow_sync_fetcher,
        )
        ticks = 0

        async def ticker(stop_event: asyncio.Event) -> None:
            nonlocal ticks
            while not stop_event.is_set():
                ticks += 1
                await asyncio.sleep(0.02)

        async with Client(server, raise_exceptions=True) as client:
            stop_event = asyncio.Event()
            tick_task = asyncio.create_task(ticker(stop_event))
            try:
                res = await client.call_tool(
                    "get_daily_reports",
                    {"start_day": "2025-05-14", "metrics": ["steps"]},
                )
            finally:
                stop_event.set()
                await tick_task

            assert res.is_error is False
            assert res.structured_content["days"]["2025-05-14"]["steps"] == {"steps": 3210}
        return ticks

    ticks_observed = asyncio.run(run_non_blocking())
    assert ticks_observed >= 3, "Synchronous fetcher must not block the asyncio event loop"

    monkeypatch.setattr(mcp_server, "DAILY_REPORTS_FETCH_TIMEOUT_SECONDS", 0.05)

    async def run_timeout() -> None:
        server = create_mcp_server(
            _settings(),
            token_verifier=RejectAllVerifier(),
            daily_report_fetcher=slow_sync_fetcher,
        )
        async with Client(server, raise_exceptions=True) as client:
            started = time.monotonic()
            res = await client.call_tool(
                "get_daily_reports",
                {"start_day": "2025-05-14", "metrics": ["steps", "sleep"]},
            )
            elapsed = time.monotonic() - started
            assert elapsed < 0.5
            assert res.is_error is False
            data = res.structured_content
            assert data["days"] == {}
            assert data["errors"] == {
                "steps": "fetch_timeout",
                "sleep": "fetch_timeout",
            }

    asyncio.run(run_timeout())


def test_get_sleep_summary_injected_health_reader_without_fetcher_never_hits_network(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def forbid_fetch(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        raise AssertionError("fetch_daily_reports must not be called when health_reader is injected without fetcher")

    monkeypatch.setattr(mcp_server, "fetch_daily_reports", forbid_fetch)

    captured: list[dict[str, Any]] = []

    def stub_build_sleep_summary(
        *,
        reader: Any,
        day: date,
        timezone: ZoneInfo,
        daily_report: dict[str, Any] | None = None,
        daily_report_error: str | None = None,
    ) -> dict[str, Any]:
        captured.append(
            {
                "day": day,
                "daily_report": daily_report,
                "daily_report_error": daily_report_error,
            }
        )
        return {"day": day.isoformat(), "has_data": False}

    monkeypatch.setattr(mcp_server, "build_sleep_summary", stub_build_sleep_summary)

    async def run() -> None:
        server = create_mcp_server(
            _settings(),
            token_verifier=RejectAllVerifier(),
            health_reader=DummyHealthReader(),
        )
        async with Client(server, raise_exceptions=True) as client:
            res = await client.call_tool("get_sleep_summary", {"day": "2025-05-14"})
            assert res.is_error is False
            assert res.structured_content == {"day": "2025-05-14", "has_data": False}

    asyncio.run(run())
    assert captured == [
        {
            "day": date(2025, 5, 14),
            "daily_report": None,
            "daily_report_error": None,
        }
    ]


def test_get_sleep_summary_passes_daily_report_and_degrades_on_errors_or_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: list[dict[str, Any]] = []
    fetch_calls: list[tuple[list[str], date, date]] = []

    def stub_build_sleep_summary(
        *,
        reader: Any,
        day: date,
        timezone: ZoneInfo,
        daily_report: dict[str, Any] | None = None,
        daily_report_error: str | None = None,
    ) -> dict[str, Any]:
        captured.append(
            {
                "day": day,
                "daily_report": daily_report,
                "daily_report_error": daily_report_error,
            }
        )
        return {
            "day": day.isoformat(),
            "score": daily_report.get("sleep_score") if daily_report else None,
            "daily_report_error": daily_report_error,
        }

    monkeypatch.setattr(mcp_server, "build_sleep_summary", stub_build_sleep_summary)

    def ok_fetcher(keys: list[str], start_day: date, end_day: date) -> dict[str, Any]:
        fetch_calls.append((list(keys), start_day, end_day))
        return {
            "days": {start_day.isoformat(): {"sleep": _sample_sleep_report()}},
            "errors": {},
            "source": "xiaomi_daily_report",
        }

    def err_payload_fetcher(keys: list[str], start_day: date, end_day: date) -> dict[str, Any]:
        return {
            "days": {},
            "errors": {"sleep": "xiaomi_cloud_503"},
            "source": "xiaomi_daily_report",
        }

    def raising_fetcher(keys: list[str], start_day: date, end_day: date) -> dict[str, Any]:
        raise RuntimeError("serviceToken=secret")

    def slow_fetcher(keys: list[str], start_day: date, end_day: date) -> dict[str, Any]:
        time.sleep(0.2)
        return {"days": {}, "errors": {}, "source": "xiaomi_daily_report"}

    async def run() -> None:
        # 1. Success path
        server_ok = create_mcp_server(
            _settings(),
            token_verifier=RejectAllVerifier(),
            health_reader=DummyHealthReader(),
            daily_report_fetcher=ok_fetcher,
        )
        async with Client(server_ok, raise_exceptions=True) as client:
            res = await client.call_tool("get_sleep_summary", {"day": "2025-05-14"})
            assert res.is_error is False
            assert res.structured_content["score"] == 84
            assert res.structured_content["daily_report_error"] is None

        # 2. Structured upstream error degrades cleanly
        server_err = create_mcp_server(
            _settings(),
            token_verifier=RejectAllVerifier(),
            health_reader=DummyHealthReader(),
            daily_report_fetcher=err_payload_fetcher,
        )
        async with Client(server_err, raise_exceptions=True) as client:
            res = await client.call_tool("get_sleep_summary", {"day": "2025-05-14"})
            assert res.is_error is False
            assert res.structured_content["score"] is None
            assert res.structured_content["daily_report_error"] == "xiaomi_cloud_503"

        # 3. Raised exception degrades cleanly without leaking secrets
        server_raise = create_mcp_server(
            _settings(),
            token_verifier=RejectAllVerifier(),
            health_reader=DummyHealthReader(),
            daily_report_fetcher=raising_fetcher,
        )
        async with Client(server_raise, raise_exceptions=True) as client:
            res = await client.call_tool("get_sleep_summary", {"day": "2025-05-14"})
            assert res.is_error is False
            assert res.structured_content["daily_report_error"] == "daily_report_fetch_failed"

        # 4. Timeout degrades cleanly
        monkeypatch.setattr(mcp_server, "SLEEP_DAILY_REPORT_TIMEOUT_SECONDS", 0.05)
        server_timeout = create_mcp_server(
            _settings(),
            token_verifier=RejectAllVerifier(),
            health_reader=DummyHealthReader(),
            daily_report_fetcher=slow_fetcher,
        )
        async with Client(server_timeout, raise_exceptions=True) as client:
            res = await client.call_tool("get_sleep_summary", {"day": "2025-05-14"})
            assert res.is_error is False
            assert res.structured_content["daily_report_error"] == "fetch_timeout"

    asyncio.run(run())
    assert fetch_calls == [(["sleep"], date(2025, 5, 14), date(2025, 5, 14))]
    assert captured[0]["daily_report"]["sleep_score"] == 84
    assert "uid" not in captured[0]["daily_report"]
    assert "sid" not in captured[0]["daily_report"]
    assert captured[1]["daily_report"] is None
    assert captured[1]["daily_report_error"] == "xiaomi_cloud_503"
    assert captured[2]["daily_report"] is None
    assert captured[2]["daily_report_error"] == "daily_report_fetch_failed"
    assert captured[3]["daily_report"] is None
    assert captured[3]["daily_report_error"] == "fetch_timeout"


def test_get_sleep_summary_production_default_calls_daily_reports_module(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_reader = DummyHealthReader()
    monkeypatch.setattr(mcp_server, "_default_health_reader", lambda _settings: fake_reader)

    module_calls: list[tuple[list[str], date, date]] = []

    def fake_fetch(keys: list[str], start_day: date, end_day: date) -> dict[str, Any]:
        module_calls.append((list(keys), start_day, end_day))
        return {
            "days": {start_day.isoformat(): {"sleep": {"sleep_score": 91, "total_duration": 460}}},
            "errors": {},
            "source": "xiaomi_daily_report",
        }

    monkeypatch.setattr(mcp_server, "fetch_daily_reports", fake_fetch)

    captured: list[dict[str, Any]] = []

    def stub_build_sleep_summary(
        *,
        reader: Any,
        day: date,
        timezone: ZoneInfo,
        daily_report: dict[str, Any] | None = None,
        daily_report_error: str | None = None,
    ) -> dict[str, Any]:
        captured.append(
            {
                "reader": reader,
                "day": day,
                "daily_report": daily_report,
                "daily_report_error": daily_report_error,
            }
        )
        return {"day": day.isoformat(), "daily_report": daily_report, "error": daily_report_error}

    monkeypatch.setattr(mcp_server, "build_sleep_summary", stub_build_sleep_summary)

    async def run() -> None:
        server = create_mcp_server(_settings(), token_verifier=RejectAllVerifier())
        async with Client(server, raise_exceptions=True) as client:
            res = await client.call_tool("get_sleep_summary", {"day": "2025-05-14"})
            assert res.is_error is False
            assert res.structured_content["daily_report"] == {
                "sleep_score": 91,
                "total_duration": 460,
            }
            assert res.structured_content["error"] is None

    asyncio.run(run())
    assert module_calls == [(["sleep"], date(2025, 5, 14), date(2025, 5, 14))]
    assert captured[0]["reader"] is fake_reader


def test_get_health_data_raw_query_unchanged_and_does_not_call_daily_fetcher() -> None:
    def forbid_fetcher(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        raise AssertionError("Raw get_health_data query must not invoke daily_report_fetcher")

    reader = DummyHealthReader()

    async def run() -> None:
        server = create_mcp_server(
            _settings(),
            token_verifier=RejectAllVerifier(),
            health_reader=reader,
            daily_report_fetcher=forbid_fetcher,
        )
        async with Client(server, raise_exceptions=True) as client:
            res = await client.call_tool(
                "get_health_data",
                {
                    "metric": "heart_rate",
                    "start_at": "2025-05-14T00:00:00+08:00",
                    "end_at": "2025-05-14T23:59:59+08:00",
                    "limit": 100,
                },
            )
            assert res.is_error is False
            assert res.structured_content["metric"] == "heart_rate"
            assert res.structured_content["count"] == 1

    asyncio.run(run())
    assert reader.queries == [
        ("heart_rate", "2025-05-14T00:00:00+08:00", "2025-05-14T23:59:59+08:00", 100)
    ]


def test_get_sleep_summary_end_to_end_with_real_build_sleep_summary() -> None:
    def ok_fetcher(keys: list[str], start_day: date, end_day: date) -> dict[str, Any]:
        assert keys == ["sleep"]
        return {
            "days": {
                start_day.isoformat(): {
                    "sleep": {
                        "sleep_score": 86,
                        "total_duration": 430,
                        "today_deep_ratio": 22,
                        "sleep_deep_duration": 95,
                        "sleep_light_duration": 245,
                        "sleep_rem_duration": 90,
                        "sleep_awake_duration": 10,
                        "avg_hr": 58,
                        "min_hr": 49,
                        "max_hr": 74,
                        "avg_spo2": 97,
                        "min_spo2": 93,
                        "max_spo2": 99,
                        "segment_details": [
                            {
                                "bedtime": 1747152000,
                                "wake_up_time": 1747177800,
                                "duration": 430,
                                "sleep_deep_duration": 95,
                                "sleep_light_duration": 245,
                                "sleep_rem_duration": 90,
                                "sleep_awake_duration": 10,
                                "awake_count": 1,
                            }
                        ],
                    }
                }
            },
            "errors": {},
            "source": "xiaomi_daily_report",
        }

    async def run() -> None:
        server = create_mcp_server(
            _settings(),
            token_verifier=RejectAllVerifier(),
            health_reader=DummyHealthReader(),
            daily_report_fetcher=ok_fetcher,
        )
        async with Client(server, raise_exceptions=True) as client:
            res = await client.call_tool("get_sleep_summary", {"day": "2025-05-14"})
            assert res.is_error is False
            data = res.structured_content
            assert data is not None
            assert data["day"] == "2025-05-14"
            assert data["has_data"] is True
            assert data["score"]["value"] == 86
            assert data["duration"]["total_sleep_minutes"] == 430

    asyncio.run(run())
