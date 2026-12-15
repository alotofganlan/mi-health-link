from __future__ import annotations

import argparse
import asyncio
from datetime import datetime, timezone
import importlib.util
import json
from pathlib import Path

import httpx
from mcp import Client
import pytest

from mi_health_link.auto_discovery import (
    AutoDiscoveryRunner,
    DiscoveryError,
    XiaomiAuthExpiredError,
)
import mi_health_link.auto_sync as auto_sync
from mi_health_link.mcp_config import MCPSettings
from mi_health_link.mcp_health_data import (
    METRIC_SOURCES,
    NormalizedHealthReader,
)
from mi_health_link.mcp_server import (
    SUPPORTED_METRICS,
    XIAOMI_SYNC_METRICS,
    create_mcp_server,
)
import mi_health_link.mcp_sync as mcp_sync
from mi_health_link.morning_health import (
    MORNING_EXCLUDED_ORDINARY_METRICS,
    MORNING_METRICS,
)
from mi_health_link.recent_sync import run_recent_sync
from mi_health_link.special_health import SPECIAL_KEYS
from mi_health_link.supabase_store import GENERIC_NORMALIZED_KEYS
from mi_health_link.sync_store import VERIFIED_BOOTSTRAP_KEYS
from mi_health_link.xiaomi import XiaomiResponse


EXPECTED_ORDINARY_12 = frozenset({
    "high_heart_rate",
    "low_heart_rate",
    "dynamic",
    "body_momentum",
    "watch_daytime_sleep",
    "light_sensitivity_value",
    "single_heart_rate",
    "single_spo2",
    "single_stress",
    "watch_night_sleep",
    "max_heart_rate",
    "min_heart_rate",
})
EXPECTED_SPECIAL_5 = frozenset({
    "sleep_animal",
    "sleep_diary",
    "sleep_wake_circle",
    "mc_ecg",
    "mc_blood_pressure",
})
EXPECTED_ALL_17 = EXPECTED_ORDINARY_12 | EXPECTED_SPECIAL_5


class RejectAllVerifier:
    async def verify_token(self, token: str):
        return None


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


def _load_slack_morning_report():
    path = Path(__file__).resolve().parents[1] / "slack_morning_report.py"
    spec = importlib.util.spec_from_file_location("slack_morning_report", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_all_17_extended_metrics_are_registered_in_sources_and_mcp_sets() -> None:
    slack_morning_report = _load_slack_morning_report()
    assert MORNING_EXCLUDED_ORDINARY_METRICS == EXPECTED_ORDINARY_12
    assert SPECIAL_KEYS == EXPECTED_SPECIAL_5
    assert len(GENERIC_NORMALIZED_KEYS) == 31
    assert EXPECTED_ALL_17.issubset(GENERIC_NORMALIZED_KEYS)
    assert len(VERIFIED_BOOTSTRAP_KEYS) == 32
    opt_in_keys = frozenset({"body_momentum", "light_sensitivity_value"})
    assert (EXPECTED_ORDINARY_12 - opt_in_keys).issubset(VERIFIED_BOOTSTRAP_KEYS)
    assert VERIFIED_BOOTSTRAP_KEYS.isdisjoint(opt_in_keys)
    assert VERIFIED_BOOTSTRAP_KEYS.isdisjoint(SPECIAL_KEYS)
    assert len(METRIC_SOURCES) == 41
    assert len(XIAOMI_SYNC_METRICS) == 40
    assert len(SUPPORTED_METRICS) == 41
    assert len(MORNING_METRICS) == 22
    assert len(slack_morning_report.HEALTH_METRICS) == 23
    assert set(slack_morning_report.HEALTH_METRICS).isdisjoint(EXPECTED_ALL_17)
    assert EXPECTED_ALL_17.issubset(set(METRIC_SOURCES))
    assert EXPECTED_ALL_17.issubset(set(XIAOMI_SYNC_METRICS))
    assert EXPECTED_ALL_17.issubset(set(SUPPORTED_METRICS))
    for metric in EXPECTED_ALL_17:
        source = METRIC_SOURCES[metric]
        assert source.table == "health_records"
        assert source.time_column == "measured_at"
        assert source.key_filter is True


def test_mcp_tools_discover_query_coverage_bundle_sync_and_backfill_all_17_metrics() -> None:
    seen_requests: list[tuple[str, str, dict[str, str]]] = []

    def supabase_handler(request: httpx.Request) -> httpx.Response:
        params = dict(request.url.params)
        seen_requests.append((request.method, request.url.path, params))
        if request.url.path == "/rest/v1/health_records":
            metric = (params.get("key") or "").removeprefix("eq.")
            row = {
                "source": "xiaomi",
                "key": metric,
                "measured_at": "2026-09-15T08:00:00+08:00",
                "value": {"time": 1789430400},
                "metrics": {"measurement_time": 1789430400},
            }
            return httpx.Response(
                200,
                json=[row],
                headers={"Content-Range": "0-0/1"},
            )
        if request.url.path == "/rest/v1/xiaomi_sync_state":
            return httpx.Response(200, json=[])
        if request.url.path == "/rest/v1/xiaomi_coverage_ranges":
            return httpx.Response(200, json=[])
        return httpx.Response(200, json=[])

    reader = NormalizedHealthReader(
        "https://project.supabase.co",
        "sb_secret_test",
        transport=httpx.MockTransport(supabase_handler),
    )

    started_sync: list[str | None] = []
    started_backfill: list[tuple[str, str, str]] = []

    class FakeManager:
        def start(self, metric: str | None = None):
            started_sync.append(metric)
            return {"job_id": f"sync-{metric}", "status": "queued", "kind": "sync", "metric": metric}

        def start_backfill(self, metric: str, start_at: str, end_at: str):
            started_backfill.append((metric, start_at, end_at))
            return {
                "job_id": f"backfill-{metric}",
                "status": "queued",
                "kind": "backfill",
                "metric": metric,
            }

        def status(self, job_id: str):
            return {"job_id": job_id, "status": "completed"}

        def latest_for_metric(self, metric: str):
            return None

        def active_job_count(self):
            return 0

    async def run() -> None:
        server = create_mcp_server(
            _settings(),
            token_verifier=RejectAllVerifier(),
            health_reader=reader,
            sync_manager=FakeManager(),
        )
        start_at = "2026-09-15T00:00:00+08:00"
        end_at = "2026-09-15T23:59:59+08:00"
        async with Client(server, raise_exceptions=True) as client:
            avail = await client.call_tool("get_available_metrics", {})
            available = set(avail.structured_content["metrics"])
            assert EXPECTED_ALL_17.issubset(available)

            for metric in sorted(EXPECTED_ALL_17):
                q = await client.call_tool(
                    "get_health_data",
                    {"metric": metric, "start_at": start_at, "end_at": end_at},
                )
                assert q.is_error is False
                assert q.structured_content["metric"] == metric
                assert q.structured_content["count"] == 1

                cov = await client.call_tool(
                    "get_data_coverage",
                    {"metric": metric, "start_at": start_at, "end_at": end_at},
                )
                assert cov.is_error is False
                assert cov.structured_content["status"] != "unsupported"
                assert cov.structured_content["count"] == 1

                sn = await client.call_tool("sync_now", {"metric": metric})
                assert sn.is_error is False
                assert sn.structured_content["metric"] == metric

                bf = await client.call_tool(
                    "backfill_health_data",
                    {"metric": metric, "start_at": start_at, "end_at": end_at},
                )
                assert bf.is_error is False
                assert bf.structured_content["kind"] == "backfill"

            bundle = await client.call_tool(
                "get_health_bundle",
                {
                    "queries": [
                        {
                            "metric": metric,
                            "start_at": start_at,
                            "end_at": end_at,
                            "mode": "summary",
                        }
                        for metric in sorted(EXPECTED_ALL_17)
                    ],
                    "sync_policy": "never",
                },
            )
            assert bundle.is_error is False
            bundle_metrics = [item["metric"] for item in bundle.structured_content["results"]]
            assert bundle_metrics == sorted(EXPECTED_ALL_17)

    asyncio.run(run())
    assert set(started_sync) == EXPECTED_ALL_17
    assert {metric for metric, _, _ in started_backfill} == EXPECTED_ALL_17


def test_auto_discovery_blocks_special_5_keys_from_generic_fitness_endpoints() -> None:
    calls: list[tuple[str, dict]] = []

    class FakeClient:
        def encrypted_post(self, path: str, payload: dict) -> XiaomiResponse:
            calls.append((path, payload))
            return XiaomiResponse(
                status_code=200,
                json_data={"code": 0, "result": {"data_list": [], "has_more": False}},
                text="",
            )

    class FakeStore:
        def __init__(self) -> None:
            self.remembered: list[str] = []

        def load_discovered_keys(self):
            return {"heart_rate", "mc_ecg", "sleep_diary"}

        def load_observed_keys(self):
            return {"heart_rate", "high_heart_rate", "sleep_animal", "mc_blood_pressure"}

        def remember_discovered_key(self, key: str):
            self.remembered.append(key)

        def load_backfilled_keys(self):
            return set()

        def remember_backfilled_key(self, key: str):
            pass

        def load_backfill_progress(self, key: str):
            return None

        def remember_backfill_progress(self, key: str, next_start_time: int):
            pass

        def upsert_normalized_record(self, record):
            return True

    store = FakeStore()
    runner = AutoDiscoveryRunner(client=FakeClient(), store=store)

    # 1. Explicit selection of any special key must be rejected before any HTTP call
    for special in sorted(EXPECTED_SPECIAL_5):
        with pytest.raises(DiscoveryError, match="Special endpoint keys"):
            runner.sync_recent(selected_keys=(special,))
        with pytest.raises(DiscoveryError, match="Special endpoint keys"):
            runner.sync_range(selected_keys=(special,), start_time=100, end_time=200)
    assert calls == []

    # 2. Unscoped sync_recent strips special keys even if present in store
    res = runner.sync_recent(recent_window_seconds=60)
    assert set(res.discovered_keys) == {"heart_rate", "high_heart_rate"}
    assert set(store.remembered).isdisjoint(EXPECTED_SPECIAL_5)
    requested_keys = set()
    for path, payload in calls:
        if "params" in payload:
            requested_keys.update(p["key"] for p in payload["params"])
        if "key" in payload:
            requested_keys.add(payload["key"])
    assert requested_keys == {"heart_rate", "high_heart_rate"}
    assert requested_keys.isdisjoint(EXPECTED_SPECIAL_5)


def test_mcp_sync_routes_special_5_for_sync_now_and_backfill_without_generic_runner(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    persisted_ranges: list[dict] = []
    source_checks: list[tuple[str, dict]] = []
    special_calls: list[dict] = []

    class Settings:
        supabase_url = "https://project.supabase.co"
        supabase_service_role_key = "service-role"
        credentials_file = "credentials.json"
        region = "cn"

    class Client:
        def __init__(self, settings, credentials):
            pass

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

    class Store:
        def _upsert_table(self, **kwargs):
            persisted_ranges.append(kwargs)

        def load_source_check(self, metric):
            return None

        def remember_source_check(self, metric, **kwargs):
            source_checks.append((metric, kwargs))

    class FakeReader:
        def __init__(self, url, key):
            pass

        def coverage(self, metric, *, start_at, end_at):
            return {"metric": metric, "count": 2, "first_at": start_at, "latest_at": end_at}

    class ForbiddenRunner:
        def __init__(self, *args, **kwargs):
            raise AssertionError("AutoDiscoveryRunner must never be invoked for special keys")

    def fake_special(*, client, store, key, start_time, end_time):
        special_calls.append({"key": key, "start_time": start_time, "end_time": end_time})
        return 2

    monkeypatch.setattr(mcp_sync, "load_settings", lambda: Settings())
    monkeypatch.setattr(mcp_sync, "load_credentials", lambda *args: object())
    monkeypatch.setattr(mcp_sync, "TemperatureAwareStore", lambda **kwargs: Store())
    monkeypatch.setattr(mcp_sync, "XiaomiHealthClient", Client)
    monkeypatch.setattr(mcp_sync, "NormalizedHealthReader", FakeReader)
    monkeypatch.setattr(mcp_sync, "AutoDiscoveryRunner", ForbiddenRunner)
    monkeypatch.setattr(mcp_sync, "sync_special_window", fake_special)

    # 1. Targeted sync_now for a special key
    sync_res = mcp_sync.run_sync_now(metric="sleep_diary")
    assert sync_res["status"] == "completed"
    assert sync_res["metric"] == "sleep_diary"
    assert sync_res["special"] == {"sleep_diary": 2}
    assert len(special_calls) == 1
    assert special_calls[0]["key"] == "sleep_diary"
    assert any(
        row["table"] == "xiaomi_coverage_ranges" and row["body"]["key"] == "sleep_diary"
        for row in persisted_ranges
    )
    assert source_checks and source_checks[0][0] == "sleep_diary"

    # 2. Multi-window backfill for a special key
    special_calls.clear()
    persisted_ranges.clear()
    progress_msgs: list[str] = []
    bf_res = mcp_sync.run_backfill_range(
        "mc_blood_pressure",
        "2025-01-01T00:00:00+00:00",
        "2026-06-01T00:00:00+00:00",
        progress=progress_msgs.append,
    )
    assert bf_res["status"] == "completed"
    assert bf_res["kind"] == "backfill"
    assert bf_res["metric"] == "mc_blood_pressure"
    assert len(special_calls) == 2  # split into two <=365d windows
    assert bf_res["records"] == 4
    assert len(progress_msgs) == 2
    assert len(persisted_ranges) == 2


def test_real_special_health_integration_via_recent_sync_uses_dedicated_endpoints() -> None:
    paths_called: list[str] = []
    upserted: list[dict] = []

    class FakeClient:
        def encrypted_post(self, path: str, payload: dict) -> XiaomiResponse:
            paths_called.append(path)
            if path == "/app/v1/statistics/get_stat_data_by_time":
                return XiaomiResponse(
                    status_code=200,
                    json_data={
                        "code": 0,
                        "result": {
                            "data_list": [
                                {
                                    "key": "sleep_animal",
                                    "time": 1789430400,
                                    "value": json.dumps({"animal_type": 1, "stat_time": 1789430400}),
                                }
                            ],
                            "has_more": False,
                        },
                    },
                    text="",
                )
            raise AssertionError(f"Unexpected endpoint path: {path}")

    class FakeStore:
        def upsert_normalized_records(self, records):
            upserted.extend(records)
            return len(records)

    res = run_recent_sync(
        client=FakeClient(),
        store=FakeStore(),
        recent_window_seconds=86400,
        selected_keys={"sleep_animal"},
        now_seconds=1789516800,
    )

    assert paths_called == ["/app/v1/statistics/get_stat_data_by_time"]
    assert res.special == {"sleep_animal": 1}
    assert res.health is None
    assert len(upserted) == 1
    assert upserted[0]["key"] == "sleep_animal"


def _simple_discovery_store(keys: set[str]):
    class Store:
        def __init__(self) -> None:
            self.known = set(keys)
            self.observed = set(keys)
            self.records: list[dict] = []

        def load_discovered_keys(self):
            return set(self.known)

        def load_observed_keys(self):
            return set(self.observed)

        def remember_discovered_key(self, key: str):
            self.known.add(key)

        def load_backfilled_keys(self):
            return set()

        def remember_backfilled_key(self, key: str):
            pass

        def load_backfill_progress(self, key: str):
            return None

        def remember_backfill_progress(self, key: str, next_start_time: int):
            pass

        def upsert_normalized_record(self, record):
            self.records.append(record)
            return True

    return Store()


def test_auto_discovery_unscoped_isolates_non_auth_discovery_error_and_reports_visibly() -> None:
    checked: list[tuple[str, int, int]] = []
    messages: list[str] = []

    class FlakyClient:
        def encrypted_post(self, path: str, payload: dict) -> XiaomiResponse:
            key = payload["params"][0]["key"] if "params" in payload else payload["key"]
            if key == "high_heart_rate":
                return XiaomiResponse(status_code=500, json_data={"code": 500}, text="err")
            return XiaomiResponse(
                status_code=200,
                json_data={
                    "code": 0,
                    "result": {
                        "data_list": [
                            {
                                "key": "heart_rate",
                                "sid": "watch",
                                "time": 2_000_000_000,
                                "value": '{"time":2000000000,"bpm":72,"type":0}',
                            }
                        ],
                        "has_more": False,
                    },
                },
                text="",
            )

    store = _simple_discovery_store({"heart_rate", "high_heart_rate"})
    result = AutoDiscoveryRunner(
        client=FlakyClient(),
        store=store,
        now=lambda: datetime.fromtimestamp(2_000_000_000, tz=timezone.utc),
        progress=messages.append,
    ).sync_recent(
        recent_window_seconds=3600,
        on_checked_range=lambda *args: checked.append(args),
    )

    assert "high_heart_rate" in result.errors
    assert "HTTP 500" in result.errors["high_heart_rate"]
    assert "heart_rate" not in result.errors
    assert any("failed high_heart_rate" in msg for msg in messages)
    assert [key for key, _, _ in checked] == ["heart_rate"]
    assert any(rec["key"] == "heart_rate" for rec in store.records)


@pytest.mark.parametrize("failure_mode", ["api_error", "transport_error"])
def test_auto_discovery_targeted_sync_recent_propagates_errors_without_marking_checked(
    failure_mode: str,
) -> None:
    checked: list[tuple[str, int, int]] = []

    class FailingClient:
        def encrypted_post(self, path: str, payload: dict) -> XiaomiResponse:
            if failure_mode == "transport_error":
                raise httpx.ConnectError("network down")
            return XiaomiResponse(
                status_code=200,
                json_data={"code": -8, "message": "invalid params"},
                text="",
            )

    runner = AutoDiscoveryRunner(
        client=FailingClient(),
        store=_simple_discovery_store({"high_heart_rate"}),
        now=lambda: datetime.fromtimestamp(2_000_000_000, tz=timezone.utc),
    )

    with pytest.raises(DiscoveryError, match="high_heart_rate"):
        runner.sync_recent(
            selected_keys=("high_heart_rate",),
            recent_window_seconds=3600,
            on_checked_range=lambda *args: checked.append(args),
        )

    assert checked == []


def test_auto_discovery_unscoped_sync_recent_always_propagates_auth_expired() -> None:
    class AuthExpiredClient:
        def encrypted_post(self, path: str, payload: dict) -> XiaomiResponse:
            key = payload["params"][0]["key"] if "params" in payload else payload["key"]
            if key == "high_heart_rate":
                return XiaomiResponse(
                    status_code=401,
                    json_data={"code": 401, "message": "unauthorized"},
                    text="",
                )
            return XiaomiResponse(
                status_code=200,
                json_data={"code": 0, "result": {"data_list": [], "has_more": False}},
                text="",
            )

    runner = AutoDiscoveryRunner(
        client=AuthExpiredClient(),
        store=_simple_discovery_store({"heart_rate", "high_heart_rate"}),
        now=lambda: datetime.fromtimestamp(2_000_000_000, tz=timezone.utc),
    )

    with pytest.raises(XiaomiAuthExpiredError, match="xiaomi_auth_expired"):
        runner.sync_recent(recent_window_seconds=3600)


def test_auto_sync_full_run_isolates_extra_and_special_errors_without_blocking_morning_or_cycle_refresh(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    class Settings:
        supabase_url = "https://project.supabase.co"
        supabase_service_role_key = "service-role"
        credentials_file = "credentials.json"
        region = "cn"

    class FakeClient:
        def __init__(self, settings, credentials):
            pass

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

        def encrypted_post(self, path: str, payload: dict) -> XiaomiResponse:
            key = payload["params"][0]["key"] if "params" in payload else payload.get("key")
            if key == "high_heart_rate":
                return XiaomiResponse(status_code=500, json_data={"code": 500}, text="err")
            if key == "mc_ecg":
                return XiaomiResponse(
                    status_code=200,
                    json_data={"code": -1, "message": "medical endpoint unavailable"},
                    text="",
                )
            return XiaomiResponse(
                status_code=200,
                json_data={"code": 0, "result": {"data_list": [], "has_more": False}},
                text="",
            )

    class SimpleRunner:
        def __init__(self, *, client, store, progress=None):
            pass

        def sync_window(self, *, start_time, end_time):
            return {"records": 0}

    called = {"cycle_refresh": 0, "sleep_report": 0}

    def fake_cycle_refresh(**kwargs):
        called["cycle_refresh"] += 1
        return {"status": "updated"}

    def fake_sleep_report():
        called["sleep_report"] += 1
        return {"sent": True}

    store = _simple_discovery_store({"sleep", "heart_rate", "high_heart_rate"})
    monkeypatch.setenv("MI_HEALTH_MENSTRUAL_APK", "/tmp/fake.apk")
    monkeypatch.setattr(auto_sync, "load_settings", lambda: Settings())
    monkeypatch.setattr(auto_sync, "load_credentials", lambda *args: object())
    monkeypatch.setattr(auto_sync, "TemperatureAwareStore", lambda **kwargs: store)
    monkeypatch.setattr(auto_sync, "XiaomiHealthClient", FakeClient)
    monkeypatch.setattr(auto_sync, "WorkoutSyncRunner", SimpleRunner)
    monkeypatch.setattr(auto_sync, "DietSyncRunner", SimpleRunner)
    monkeypatch.setattr(auto_sync, "NormalizedHealthReader", lambda *args: object())
    monkeypatch.setattr(auto_sync, "refresh_cycle_cache", fake_cycle_refresh)
    monkeypatch.setattr(auto_sync, "check_pending_sleep_report", fake_sleep_report)

    rc = auto_sync.run(
        argparse.Namespace(
            recent_window_hours=24,
            latest_limit=30,
            selected_keys=None,
        )
    )

    assert rc == 0
    assert called == {"cycle_refresh": 1, "sleep_report": 1}
    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    assert payload["status"] == "ok"
    assert "high_heart_rate" in payload["health_errors"]
    assert "mc_ecg" in payload["special_errors"]
    assert "sleep_animal" in payload["special"]
    assert payload["cycle_refresh"] == {"status": "updated"}
    assert payload["sleep_report"] == {"sent": True}


def test_auto_sync_special_auth_expired_notifies_and_returns_1(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Settings:
        supabase_url = "https://project.supabase.co"
        supabase_service_role_key = "service-role"
        credentials_file = "credentials.json"
        region = "cn"

    class FakeClient:
        def __init__(self, settings, credentials):
            pass

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

        def encrypted_post(self, path: str, payload: dict) -> XiaomiResponse:
            if payload.get("key") == "mc_ecg":
                return XiaomiResponse(status_code=401, json_data={"code": 401}, text="")
            return XiaomiResponse(
                status_code=200,
                json_data={"code": 0, "result": {"data_list": [], "has_more": False}},
                text="",
            )

    class SimpleRunner:
        def __init__(self, *, client, store, progress=None):
            pass

        def sync_window(self, *, start_time, end_time):
            return {"records": 0}

    notified: list[str] = []
    monkeypatch.setattr(auto_sync, "load_settings", lambda: Settings())
    monkeypatch.setattr(auto_sync, "load_credentials", lambda *args: object())
    monkeypatch.setattr(
        auto_sync,
        "TemperatureAwareStore",
        lambda **kwargs: _simple_discovery_store({"heart_rate"}),
    )
    monkeypatch.setattr(auto_sync, "XiaomiHealthClient", FakeClient)
    monkeypatch.setattr(auto_sync, "WorkoutSyncRunner", SimpleRunner)
    monkeypatch.setattr(auto_sync, "DietSyncRunner", SimpleRunner)
    monkeypatch.setattr(
        auto_sync,
        "notify_xiaomi_auth_expired",
        lambda msg: notified.append(msg) or True,
    )

    rc = auto_sync.run(
        argparse.Namespace(
            recent_window_hours=24,
            latest_limit=30,
            selected_keys=None,
        )
    )

    assert rc == 1
    assert len(notified) == 1


def test_mcp_sync_targeted_special_failure_raises_persists_failed_check_and_skips_coverage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    persisted_ranges: list[dict] = []
    source_checks: list[tuple[str, dict]] = []

    class Settings:
        supabase_url = "https://project.supabase.co"
        supabase_service_role_key = "service-role"
        credentials_file = "credentials.json"
        region = "cn"

    class FakeClient:
        def __init__(self, settings, credentials):
            pass

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

    class Store:
        def _upsert_table(self, **kwargs):
            persisted_ranges.append(kwargs)

        def load_source_check(self, metric):
            return None

        def remember_source_check(self, metric, **kwargs):
            source_checks.append((metric, kwargs))

    def failing_special(*, client, store, key, start_time, end_time):
        raise DiscoveryError(f"special health {key} page 1 HTTP 500")

    monkeypatch.setattr(mcp_sync, "load_settings", lambda: Settings())
    monkeypatch.setattr(mcp_sync, "load_credentials", lambda *args: object())
    monkeypatch.setattr(mcp_sync, "TemperatureAwareStore", lambda **kwargs: Store())
    monkeypatch.setattr(mcp_sync, "XiaomiHealthClient", FakeClient)
    monkeypatch.setattr(mcp_sync, "sync_special_window", failing_special)

    with pytest.raises(DiscoveryError, match="mc_ecg"):
        mcp_sync.run_sync_now(metric="mc_ecg")

    assert persisted_ranges == []
    assert len(source_checks) == 1
    assert source_checks[0][0] == "mc_ecg"
    assert source_checks[0][1]["status"] == "failed"
