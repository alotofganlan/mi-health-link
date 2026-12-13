from __future__ import annotations

import asyncio
from datetime import date, datetime
import json
from pathlib import Path
import sys
from zoneinfo import ZoneInfo

from mcp import Client

from mi_health_link.cycle_prediction import local_midnight_epoch
from mi_health_link.mcp_config import MCPSettings
from mi_health_link.mcp_server import create_mcp_server
from mi_health_link.metric_mapping import map_health_value


SHANGHAI = ZoneInfo("Asia/Shanghai")


def _sec(day_iso: str) -> int:
    return local_midnight_epoch(date.fromisoformat(day_iso), SHANGHAI)


def _boundary(kind: str, day: str) -> dict[str, str]:
    return {"record_type": kind, "start_at": f"{day}T00:00:00+08:00"}


class RejectAllVerifier:
    async def verify_token(self, token: str):
        return None


class FakeHealthReader:
    def __init__(self) -> None:
        self.queries: list[tuple[str, str, str]] = []

    def query_all(self, metric: str, *, start_at: str, end_at: str):
        self.queries.append((metric, start_at, end_at))
        if metric == "menstruation":
            records = [
                _boundary("period_start", "2026-06-08"),
                _boundary("period_end", "2026-06-13"),
                _boundary("period_start", "2026-07-04"),
                _boundary("period_end", "2026-07-08"),
                _boundary("period_start", "2026-08-01"),
                _boundary("period_end", "2026-08-05"),
                _boundary("period_start", "2026-09-01"),
                _boundary("period_end", "2026-09-05"),
            ]
        elif metric == "temperature_trend":
            records = [
                {
                    "measured_at": "2026-09-10T07:00:00+08:00",
                    "value": {
                        "time": _sec("2026-09-10"),
                        "status": 0,
                        "base_temp": 35.6,
                        "base_line": 35.5,
                        "diff_temp": 0.1,
                    },
                }
            ]
        elif metric == "temperature_characteristic":
            records = [
                {
                    "measured_at": "2026-09-10T07:00:00+08:00",
                    "value": {"time": _sec("2026-09-10")},
                }
            ]
        else:
            records = []
        return {"metric": metric, "count": len(records), "records": records}

    def coverage(self, metric: str, *, start_at: str, end_at: str):
        return {
            "metric": metric,
            "count": 8 if metric == "menstruation" else 1,
            "first_at": start_at,
            "latest_at": end_at,
        }


def _settings(*, algo_curse_file: str | None = None, max_age_days: int = 7) -> MCPSettings:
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
        algo_curse_file=algo_curse_file,
        algo_curse_max_age_days=max_age_days,
    )


def _valid_rows() -> list[dict[str, int]]:
    return [
        {
            "id": 0,
            "startTime": _sec("2026-09-01"),
            "endTime": _sec("2026-09-05"),
            "ovulationTime": _sec("2026-09-14"),
            "cursePeriod": 5,
            "menstrualPeriod": 28,
            "status": 0,
        },
        {
            "id": 1,
            "startTime": _sec("2026-09-29"),
            "endTime": _sec("2026-10-03"),
            "ovulationTime": _sec("2026-10-13"),
            "cursePeriod": 5,
            "menstrualPeriod": 28,
            "status": 0,
        },
        {
            "id": 2,
            "startTime": _sec("2026-10-27"),
            "endTime": _sec("2026-10-31"),
            "ovulationTime": _sec("2026-11-10"),
            "cursePeriod": 5,
            "menstrualPeriod": 28,
            "status": 0,
        },
    ]


def test_mcp_get_cycle_summary_falls_back_cleanly_without_downloading_fds(monkeypatch) -> None:
    def _forbid(*_args, **_kwargs):
        raise AssertionError("MCP read request must never download FDS files or run replay")

    if "mi_health_link.temperature_files" in sys.modules:
        monkeypatch.setattr(
            sys.modules["mi_health_link.temperature_files"],
            "fetch_temperature_features",
            _forbid,
            raising=False,
        )
    if "mi_health_link.menstrual_replay" in sys.modules:
        monkeypatch.setattr(
            sys.modules["mi_health_link.menstrual_replay"],
            "replay",
            _forbid,
            raising=False,
        )

    async def run() -> None:
        server = create_mcp_server(
            _settings(algo_curse_file=None),
            token_verifier=RejectAllVerifier(),
            health_reader=FakeHealthReader(),
        )
        async with Client(server, raise_exceptions=True) as client:
            tools = await client.list_tools()
            assert "get_cycle_summary" in {tool.name for tool in tools.tools}

            result = await client.call_tool("get_cycle_summary", {"as_of": "2026-09-15"})
            assert result.is_error is False
            data = result.structured_content
            assert data["engine"] == "xiaomi_calendar_compatible"
            assert data["ovulation_date"] == "2026-09-15"
            assert data["next_cycle"]["ovulation_date"] == "2026-10-13"
            assert data["fallback_reason"] == "algo_curse_not_configured"
            assert data["ovulation"]["confirmed"] is False
            cov = data["skin_temperature_coverage"]
            assert cov["temperature_trend"]["valid_days"] == 1
            assert cov["temperature_trend"]["can_substitute_raw_temperature_file"] is False
            assert cov["temperature_characteristic"]["has_payload_beyond_time"] is False
            assert "raw_temperature_fds_file_not_in_normalized_db" in cov["missing_reasons"]

    asyncio.run(run())


def test_mcp_get_cycle_summary_reads_verified_native_replay_and_app_export(tmp_path: Path) -> None:
    replay_file = tmp_path / "replay.json"
    replay_file.write_text(
        json.dumps(
            {
                "source": "xiaomi_native_replay",
                "generated_day": "2026-09-15",
                "as_of": int(datetime(2026, 9, 15, 9, 0, tzinfo=SHANGHAI).timestamp()),
                "cycle_settings_source": "inferred_from_history",
                "feature_count": 35,
                "rows": _valid_rows(),
            }
        ),
        encoding="utf-8",
    )
    app_export_file = tmp_path / "app_export.json"
    app_export_file.write_text(json.dumps(_valid_rows()), encoding="utf-8")

    async def run() -> None:
        # 1. Native replay cache
        server_replay = create_mcp_server(
            _settings(algo_curse_file=str(replay_file)),
            token_verifier=RejectAllVerifier(),
            health_reader=FakeHealthReader(),
        )
        async with Client(server_replay, raise_exceptions=True) as client:
            res = await client.call_tool("get_cycle_summary", {"as_of": "2026-09-16"})
            data = res.structured_content
            assert data["engine"] == "xiaomi_native_replay"
            assert data["source"] == "xiaomi_native_replay"
            assert data["ovulation_date"] == "2026-09-14"
            assert data["ovulation"]["confirmed"] is False
            assert data["ovulation"]["kind"] == "algo_retrospective_or_past_estimate"
            assert data["cycle_settings"]["source"] == "inferred_from_history"
            assert data["skin_temperature_coverage"]["raw_temperature_file"]["consumed_by_native_replay"] is True
            assert data["skin_temperature_coverage"]["raw_temperature_file"]["replay_feature_count"] == 35

        # 2. Expired replay cache falls back to calendar
        async with Client(server_replay, raise_exceptions=True) as client:
            res_exp = await client.call_tool("get_cycle_summary", {"as_of": "2026-09-25"})
            data_exp = res_exp.structured_content
            assert data_exp["engine"] == "xiaomi_calendar_compatible"
            assert data_exp["fallback_reason"] == "algo_curse_cache_expired"

        # 3. Direct App SQLite JSON export
        server_export = create_mcp_server(
            _settings(algo_curse_file=str(app_export_file)),
            token_verifier=RejectAllVerifier(),
            health_reader=FakeHealthReader(),
        )
        async with Client(server_export, raise_exceptions=True) as client:
            res_app = await client.call_tool("get_cycle_summary", {"as_of": "2026-09-15"})
            data_app = res_app.structured_content
            assert data_app["engine"] == "xiaomi_algo_curse"
            assert data_app["source"] == "xiaomi_app_export"
            assert data_app["ovulation_date"] == "2026-09-14"

    asyncio.run(run())


def test_metric_mapping_verified_temperature_and_menstruation_codes() -> None:
    trend = map_health_value(
        "temperature_trend",
        {"time": 1234567890, "status": 2, "base_line": 35.5, "base_temp": 36.7, "diff_temp": 1.2},
    )
    assert trend["status_code"] == 2
    assert trend["status"] == "high_anomaly"

    single_with_body = map_health_value(
        "single_temperature",
        {"time": 1234567891, "skin_temperature": 36.5, "body_temperature": 36.8},
    )
    assert single_with_body["skin_temperature_c"] == 36.5
    assert single_with_body["body_temperature_c"] == 36.8
    assert single_with_body["unmapped"] == {}

    start_end = map_health_value(
        "menstruation",
        {"date_time": 1234567890, "status": 3, "update_time": 1234567899},
    )
    assert start_end["boundary_type"] == "period_start_end"


def test_mcp_get_cycle_summary_respects_cached_curse_setting_without_network(
    tmp_path: Path,
    monkeypatch,
) -> None:
    def _forbid(*_args, **_kwargs):
        raise AssertionError("MCP read request must never fetch cloud curse settings over network")

    if "mi_health_link.xiaomi" in sys.modules:
        monkeypatch.setattr(
            sys.modules["mi_health_link.xiaomi"].XiaomiHealthClient,
            "get_user_device_settings",
            _forbid,
            raising=False,
        )
    if "mi_health_link.cycle_refresh" in sys.modules:
        monkeypatch.setattr(
            sys.modules["mi_health_link.cycle_refresh"],
            "fetch_curse_setting",
            _forbid,
            raising=False,
        )

    enabled_file = tmp_path / "replay_enabled.json"
    enabled_file.write_text(
        json.dumps(
            {
                "source": "xiaomi_native_replay",
                "generated_day": "2026-09-15",
                "as_of": int(datetime(2026, 9, 15, 9, 0, tzinfo=SHANGHAI).timestamp()),
                "cycle_settings_source": "history_calc_with_cloud_setting",
                "cycle_days_source": "history_calc",
                "period_days_source": "history_calc",
                "cloud_setting_available": True,
                "cloud_setting_status": "ok",
                "configured_cycle_days": 30,
                "configured_period_days": 5,
                "prediction_enabled": True,
                "algo_prediction_enabled": True,
                "userId": "should-be-stripped",
                "feature_count": 35,
                "rows": _valid_rows(),
            }
        ),
        encoding="utf-8",
    )

    disabled_file = tmp_path / "replay_algo_off.json"
    disabled_file.write_text(
        json.dumps(
            {
                "source": "xiaomi_native_replay",
                "generated_day": "2026-09-15",
                "as_of": int(datetime(2026, 9, 15, 9, 0, tzinfo=SHANGHAI).timestamp()),
                "cycle_settings_source": "history_calc_with_cloud_setting",
                "cycle_days_source": "history_calc",
                "period_days_source": "history_calc",
                "cloud_setting_available": True,
                "cloud_setting_status": "ok",
                "configured_cycle_days": 30,
                "configured_period_days": 5,
                "prediction_enabled": True,
                "algo_prediction_enabled": False,
                "feature_count": 35,
                "rows": _valid_rows(),
            }
        ),
        encoding="utf-8",
    )

    async def run() -> None:
        server_on = create_mcp_server(
            _settings(algo_curse_file=str(enabled_file)),
            token_verifier=RejectAllVerifier(),
            health_reader=FakeHealthReader(),
        )
        async with Client(server_on, raise_exceptions=True) as client:
            res = await client.call_tool("get_cycle_summary", {"as_of": "2026-09-16"})
            data = res.structured_content
            assert data["engine"] == "xiaomi_native_replay"
            assert data["is_official_algo"] is True
            cs = data["cycle_settings"]
            assert cs["source"] == "history_calc_with_cloud_setting"
            assert cs["cloud_setting_available"] is True
            assert cs["configured_cycle_days"] == 30
            assert cs["configured_period_days"] == 5
            assert cs["config_matches_effective"] == {
                "cycle_days_matches_config": False,
                "period_days_matches_config": True,
            }
            assert cs["app_active_prediction_engine"] == "xiaomi_algo_curse"
            assert "should-be-stripped" not in json.dumps(data)

        server_off = create_mcp_server(
            _settings(algo_curse_file=str(disabled_file)),
            token_verifier=RejectAllVerifier(),
            health_reader=FakeHealthReader(),
        )
        async with Client(server_off, raise_exceptions=True) as client:
            res_off = await client.call_tool("get_cycle_summary", {"as_of": "2026-09-16"})
            data_off = res_off.structured_content
            assert data_off["engine"] == "xiaomi_calendar_compatible"
            assert data_off["is_official_algo"] is False
            assert data_off["fallback_reason"] == "algo_prediction_disabled_in_app"
            assert data_off["algo_curse"]["active_in_app"] is False
            assert data_off["cycle_settings"]["app_active_prediction_engine"] == "xiaomi_calendar_compatible"

    asyncio.run(run())
