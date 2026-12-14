from __future__ import annotations

import asyncio
from datetime import date, datetime, timedelta, timezone
import json
from pathlib import Path
import shutil
import subprocess
from typing import Any
from urllib.parse import quote
from uuid import uuid4
from zoneinfo import ZoneInfo

import httpx
import pytest
from mcp import Client

from mi_health_link.blood_glucose_cli import (
    load_current_wearable_sid,
    load_latest_nightscout_samples,
)
from mi_health_link.config import Settings, load_settings
from mi_health_link.mcp_config import LocalMCPSettings
from mi_health_link.mcp_server import create_stdio_mcp_server
from mi_health_link.migrate_postgres import (
    migrate_supabase_to_postgres,
    verify_migration,
)
from mi_health_link.morning_health import MorningHealthService
from mi_health_link.nightscout_sync import sync_nightscout
from mi_health_link.postgres_reader import PostgresHealthReader
from mi_health_link.postgres_schema import (
    ALL_TABLES,
    connect_postgres,
    init_postgres_schema,
    load_postgres_bootstrap_sql,
)
from mi_health_link.postgres_store import PostgresStore
from mi_health_link.postgres_wake_store import PostgresWakeStore
from mi_health_link.s4_audit import audit_saved_health_records
from mi_health_link.s4_normalize import normalize_saved_s4_history
from mi_health_link.storage import (
    build_health_reader,
    build_sync_store,
    build_wake_store,
    resolve_storage_backend,
)
from mi_health_link.wake_context import WakeContextService
from mi_health_link.wake_report import SleepReportService
from mi_health_link.wake_weather import WeatherContext


ROOT = Path(__file__).resolve().parents[1]


def _find_pg_bin(name: str) -> str | None:
    direct = shutil.which(name)
    if direct:
        return direct
    for candidate in sorted(Path("/usr/lib/postgresql").glob(f"*/bin/{name}"), reverse=True):
        if candidate.is_file():
            return str(candidate)
    return None


@pytest.fixture(scope="module")
def ephemeral_postgres_dsn(tmp_path_factory: pytest.TempPathFactory):
    initdb = _find_pg_bin("initdb")
    pg_ctl = _find_pg_bin("pg_ctl")
    if not initdb or not pg_ctl:
        pytest.skip("Local PostgreSQL binaries (initdb/pg_ctl) are not installed")

    base = tmp_path_factory.mktemp("pg_self_hosted")
    data_dir = base / "pgdata"
    sock_dir = base / "pgsock"
    log_file = base / "postgres.log"
    sock_dir.mkdir(parents=True, exist_ok=True)

    subprocess.run(
        [
            initdb,
            "-D",
            str(data_dir),
            "-U",
            "postgres",
            "--auth=trust",
            "--encoding=UTF8",
            "--no-locale",
        ],
        check=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    subprocess.run(
        [
            pg_ctl,
            "-D",
            str(data_dir),
            "-l",
            str(log_file),
            "-o",
            f"-c listen_addresses='' -k {sock_dir}",
            "-w",
            "start",
        ],
        check=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )

    dsn = f"postgresql://postgres@/postgres?host={quote(str(sock_dir), safe='')}"
    init_postgres_schema(dsn)
    try:
        yield dsn
    finally:
        subprocess.run(
            [pg_ctl, "-D", str(data_dir), "-m", "fast", "-w", "stop"],
            check=False,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )


@pytest.fixture
def pg_dsn(ephemeral_postgres_dsn: str) -> str:
    with connect_postgres(ephemeral_postgres_dsn) as conn:
        with conn.cursor() as cur:
            cur.execute(
                "TRUNCATE TABLE "
                + ", ".join(f"public.{table}" for table in ALL_TABLES)
                + " RESTART IDENTITY CASCADE"
            )
        conn.commit()
    return ephemeral_postgres_dsn


def _clear_supabase_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in (
        "SUPABASE_URL",
        "SUPABASE_SERVICE_ROLE_KEY",
        "SUPABASE_AUTH_ISSUER_URL",
        "SUPABASE_AUTH_JWKS_URL",
        "SUPABASE_AUTH_AUDIENCE",
        "SUPABASE_PROJECT_URL",
        "SUPABASE_PUBLISHABLE_KEY",
        "STORAGE_BACKEND",
        "DATABASE_URL",
        "POSTGRES_DSN",
    ):
        monkeypatch.delenv(key, raising=False)


def test_postgres_bootstrap_sql_matches_package_resource_and_is_idempotent(
    pg_dsn: str,
) -> None:
    repo_sql = (ROOT / "migrations" / "00000000_postgres_bootstrap.sql").read_text(
        encoding="utf-8"
    )
    bundled_sql = load_postgres_bootstrap_sql()
    assert repo_sql == bundled_sql
    assert "service_role" not in repo_sql
    assert "authenticated" not in repo_sql

    # Applying the schema twice must remain cleanly idempotent on vanilla PostgreSQL.
    init_postgres_schema(pg_dsn)
    with connect_postgres(pg_dsn) as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT table_name FROM information_schema.tables "
                "WHERE table_schema = 'public'"
            )
            found = {row["table_name"] for row in cur.fetchall()}
    assert set(ALL_TABLES).issubset(found)


def test_postgres_store_and_reader_cover_sync_queries_and_closed_intervals(
    pg_dsn: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_supabase_env(monkeypatch)
    monkeypatch.setenv("DATABASE_URL", pg_dsn)
    monkeypatch.setenv("STORAGE_BACKEND", "postgres")

    store = PostgresStore(dsn=pg_dsn)
    reader = PostgresHealthReader(dsn=pg_dsn)

    # 1. Generic normalized health_records + temperature_characteristic + boundary timestamps
    t0 = int(datetime(2026, 9, 15, 23, 59, 59, tzinfo=timezone.utc).timestamp())
    t1 = int(datetime(2026, 9, 16, 0, 0, 0, tzinfo=timezone.utc).timestamp())
    t2 = int(datetime(2026, 9, 16, 12, 0, 0, tzinfo=timezone.utc).timestamp())
    t3 = int(datetime(2026, 9, 16, 23, 59, 59, tzinfo=timezone.utc).timestamp())
    t4 = int(datetime(2026, 9, 17, 0, 0, 0, tzinfo=timezone.utc).timestamp())

    count = store.upsert_normalized_records([
        {
            "key": "steps",
            "sid": "watch-1",
            "time": t0,
            "zone_name": "Asia/Shanghai",
            "zone_offset": 28800,
            "value": {"steps": 100},
            "metrics": {"steps": 100},
        },
        {
            "key": "steps",
            "sid": "watch-1",
            "time": t1,
            "zone_name": "Asia/Shanghai",
            "zone_offset": 28800,
            "value": {"steps": 1200},
            "metrics": {"steps": 1200},
        },
        {
            "key": "steps",
            "sid": "watch-1",
            "time": t2,
            "zone_name": "Asia/Shanghai",
            "zone_offset": 28800,
            "value": {"steps": 3400},
            "metrics": {"steps": 3400},
        },
        {
            "key": "steps",
            "sid": "watch-1",
            "time": t3,
            "zone_name": "Asia/Shanghai",
            "zone_offset": 28800,
            "value": {"steps": 500},
            "metrics": {"steps": 500},
        },
        {
            "key": "steps",
            "sid": "watch-1",
            "time": t4,
            "zone_name": "Asia/Shanghai",
            "zone_offset": 28800,
            "value": {"steps": 250},
            "metrics": {"steps": 250},
        },
        {
            "key": "resting_heart_rate",
            "sid": "wearable-sid-42",
            "time": t2,
            "value": {"bpm": 58},
            "metrics": {"bpm": 58},
        },
        {
            "key": "temperature_characteristic",
            "sid": "wearable-sid-42",
            "time": t2,
            "value": {"temp": 36.4},
            "metrics": {"delta": 0.1},
        },
        # Heart rate samples spanning two Shanghai local days
        {"key": "heart_rate", "sid": "watch-1", "time": t1, "value": {"bpm": 60}},
        {"key": "heart_rate", "sid": "watch-1", "time": t2, "value": {"bpm": 80}},
        {"key": "heart_rate", "sid": "watch-1", "time": t3, "value": {"bpm": 100}},
        # SpO2, intensity, weight, menstruation
        {"key": "spo2", "sid": "watch-1", "time": t2, "value": {"spo2": 98}},
        {"key": "intensity", "sid": "watch-1", "time": t2, "zone_offset": 28800},
        {
            "key": "weight",
            "sid": "scale-1",
            "time": t2,
            "value": {"weight": 62.5},
            "metrics": {"weight_kg": 62.5, "bmi": 21.3},
        },
        {
            "key": "menstruation",
            "sid": "app-1",
            "time": t1,
            "value": {"status": 1},
            "metrics": {"boundary_type": "period_start", "date_time": t1, "status_code": 1},
        },
    ])
    assert count == 14

    # Closed-interval query: exact start_at and end_at MUST be included; t0 and t4 excluded.
    steps_window = reader.query(
        "steps",
        start_at="2026-09-16T00:00:00Z",
        end_at="2026-09-16T23:59:59Z",
    )
    assert steps_window["count"] == 3
    assert [row["value"]["steps"] for row in steps_window["records"]] == [1200, 3400, 500]
    assert steps_window["records"][0]["measured_at"] == "2026-09-16T00:00:00+00:00"
    assert steps_window["records"][-1]["measured_at"] == "2026-09-16T23:59:59+00:00"

    # Heart-rate daily summaries via PostgreSQL get_morning_heart_rate_daily()
    hr_daily = reader.query_daily_summaries(
        "heart_rate",
        start_at="2026-09-16T00:00:00Z",
        end_at="2026-09-16T23:59:59Z",
        timezone="Asia/Shanghai",
    )
    assert hr_daily["metric"] == "heart_rate"
    assert len(hr_daily["days"]) == 2
    assert hr_daily["days"][0]["day"] == "2026-09-16"
    assert hr_daily["days"][0]["summary"]["count"] == 2
    assert hr_daily["days"][0]["summary"]["avg"] == 70.0
    assert hr_daily["days"][1]["day"] == "2026-09-17"
    assert hr_daily["days"][1]["summary"]["avg"] == 100.0

    # Coverage + range_checks + source_check
    cov = reader.coverage(
        "steps",
        start_at="2026-09-16T00:00:00Z",
        end_at="2026-09-16T23:59:59Z",
    )
    assert cov == {
        "metric": "steps",
        "count": 3,
        "first_at": "2026-09-16T00:00:00+00:00",
        "latest_at": "2026-09-16T23:59:59+00:00",
    }
    store.remember_discovered_key("steps")
    store.remember_backfill_progress("steps", t1)
    store.remember_backfilled_key("steps")
    store.remember_source_check(
        "steps",
        checked_at="2026-09-16T13:00:00+00:00",
        status="success",
        source_latest_at="2026-09-16T12:00:00+00:00",
        next_recheck_at="2026-09-16T13:30:00+00:00",
        empty_check_count=0,
    )
    assert "steps" in store.load_discovered_keys()
    assert "steps" in store.load_backfilled_keys()
    assert store.load_backfill_progress("steps") == t1
    assert reader.source_check("steps")["source_check_status"] == "success"

    store._upsert_table(
        table="xiaomi_coverage_ranges",
        on_conflict="source,key,range_start,range_end",
        body={
            "source": "xiaomi",
            "key": "steps",
            "range_start": "2026-09-16T00:00:00+00:00",
            "range_end": "2026-09-16T23:59:59+00:00",
            "checked_at": "2026-09-16T23:59:59+00:00",
            "status": "success",
        },
    )
    ranges = reader.range_checks(
        "steps",
        start_at="2026-09-16T00:00:00Z",
        end_at="2026-09-16T23:59:59Z",
    )
    assert len(ranges) == 1 and ranges[0]["status"] == "success"

    # Sleep watch-over-phone preference + sleep_stages
    bed = int(datetime(2026, 9, 15, 15, 0, 0, tzinfo=timezone.utc).timestamp())
    wake = int(datetime(2026, 9, 15, 22, 30, 0, tzinfo=timezone.utc).timestamp())
    phone_sleep = {
        "key": "sleep",
        "sid": "hlth.gen_phone",
        "time": wake,
        "zone_offset": 28800,
        "value": {
            "bedtime": bed,
            "wake_up_time": wake,
            "sleep_trace_duration": 450,
            "items": [{"state": 6, "start_time": bed, "end_time": wake}],
        },
        "raw_item": {
            "sid": "hlth.gen_phone",
            "key": "sleep",
            "time": wake,
            "zone_offset": 28800,
            "value": json.dumps({
                "bedtime": bed,
                "wake_up_time": wake,
                "sleep_trace_duration": 450,
                "items": [{"state": 6, "start_time": bed, "end_time": wake}],
            }),
        },
        "metrics": {"sleep_score": 70},
    }
    watch_sleep = {
        "key": "sleep",
        "sid": "watch-s4",
        "time": wake,
        "zone_offset": 28800,
        "value": {
            "bedtime": bed,
            "wake_up_time": wake,
            "items": [
                {"state": 2, "start_time": bed, "end_time": bed + 3600},
                {"state": 3, "start_time": bed + 3600, "end_time": wake},
            ],
        },
        "raw_item": {
            "sid": "watch-s4",
            "key": "sleep",
            "time": wake,
            "zone_offset": 28800,
            "value": json.dumps({
                "bedtime": bed,
                "wake_up_time": wake,
                "items": [
                    {"state": 2, "start_time": bed, "end_time": bed + 3600},
                    {"state": 3, "start_time": bed + 3600, "end_time": wake},
                ],
            }),
        },
        "metrics": {
            "sleep_score": 88,
            "avg_sleep_heart_rate_bpm": 56,
            "avg_sleep_spo2_percent": 97,
        },
    }
    assert store.upsert_normalized_record(phone_sleep) is True
    assert store.upsert_normalized_record(watch_sleep) is True
    # Sending phone sleep again after watch must be ignored
    assert store.upsert_normalized_record(phone_sleep) is True
    sleep_rows = reader.query(
        "sleep",
        start_at="2026-09-15T00:00:00Z",
        end_at="2026-09-17T00:00:00Z",
    )["records"]
    assert len(sleep_rows) == 1
    assert sleep_rows[0]["raw"]["sleep_source"] == "watch"
    assert sleep_rows[0]["score"] == 88

    # Diet meals + nested diet_food_items
    diet_handled = store.upsert_diet_records([
        {
            "source_meal_id": "meal-1",
            "source_item_id": "meal-1",
            "item_index": 0,
            "meal_date": "2026-09-16",
            "dining": 1,
            "meal_type": "breakfast",
            "eaten_at": "2026-09-16T01:00:00+00:00",
            "food_item": "Oatmeal",
            "amount": 80,
            "amount_unit": "g",
            "calories": 300,
            "protein": 10.5,
            "carbohydrate": 50,
            "fat": 5,
            "raw": {"record": {"id": "meal-1"}, "food": {"name": "Oatmeal"}},
        }
    ])
    assert diet_handled == 1
    diet_query = reader.query(
        "diet",
        start_at="2026-09-16T00:00:00Z",
        end_at="2026-09-16T23:59:59Z",
    )
    assert diet_query["count"] == 1
    assert len(diet_query["records"][0]["diet_food_items"]) == 1
    assert diet_query["records"][0]["diet_food_items"][0]["name"] == "Oatmeal"

    # Nightscout glucose sync + blood_glucose_cli helpers + CGM state + sync jobs
    def ns_handler(request: httpx.Request) -> httpx.Response:
        if request.url.params.get("find[date][$lt]"):
            return httpx.Response(200, json=[])
        return httpx.Response(
            200,
            json=[
                {"_id": "ns-1", "date": 1789550000000, "sgv": 108, "direction": "Flat"},
                {"_id": "ns-2", "date": 1789550300000, "sgv": 117, "direction": "SingleUp"},
            ],
        )

    ns_res = sync_nightscout(
        base_url="https://nightscout.example",
        token="synthetic-token",
        store=store,
        transport=httpx.MockTransport(ns_handler),
    )
    assert ns_res["saved_count"] == 2
    assert store.load_latest_glucose_timestamp_ms() == 1789550300000
    assert len(store.load_nightscout_glucose_samples_after(1789550000000)) == 1
    settings = load_settings()
    assert len(load_latest_nightscout_samples(settings, count=2)) == 2
    assert load_current_wearable_sid(settings) == "wearable-sid-42"

    store.save_cgm_mirror_state(checkpoint_ms=1789550300000, detail={"pending": []})
    assert store.load_cgm_mirror_state()["next_start_time"] == 1789550300000

    store.save_sync_job({
        "job_id": "job-pg-1",
        "metric": "steps",
        "status": "completed",
        "created_at": "2026-09-16T12:00:00+00:00",
        "started_at": "2026-09-16T12:00:01+00:00",
        "completed_at": "2026-09-16T12:00:05+00:00",
        "result": {"status": "completed"},
        "error": None,
    })
    assert store.load_sync_job("job-pg-1")["status"] == "completed"
    assert store.load_latest_sync_job("steps")["job_id"] == "job-pg-1"

    # Raw payloads + S4 audit + normalize on PostgreSQL
    store.save_raw(
        record_type="health_record:weight",
        payload={"metrics": {"weight_kg": 62.5}},
        source_record_id="raw-w1",
    )
    audit = audit_saved_health_records(store=store)
    assert audit["weight"]["records"] == 1
    norm_counts = normalize_saved_s4_history(store=store)
    assert isinstance(norm_counts, dict)

    # MCP tools running against real PostgreSQL with zero SUPABASE_* env vars
    async def run_mcp_tools() -> None:
        server = create_stdio_mcp_server(LocalMCPSettings())
        async with Client(server, raise_exceptions=True) as client:
            metrics_res = await client.call_tool("get_available_metrics", {})
            assert "heart_rate" in metrics_res.structured_content["metrics"]

            data_res = await client.call_tool(
                "get_health_data",
                {
                    "metric": "steps",
                    "start_at": "2026-09-16T00:00:00Z",
                    "end_at": "2026-09-16T23:59:59Z",
                },
            )
            assert data_res.structured_content["count"] == 3

            cov_res = await client.call_tool(
                "get_data_coverage",
                {
                    "metric": "steps",
                    "start_at": "2026-09-16T00:00:00Z",
                    "end_at": "2026-09-16T23:59:59Z",
                },
            )
            assert cov_res.structured_content["count"] == 3

            cycle_res = await client.call_tool("get_cycle_summary", {"as_of": "2026-09-16"})
            assert cycle_res.structured_content["as_of"] == "2026-09-16"

    asyncio.run(run_mcp_tools())


def test_postgres_wake_store_and_morning_context_end_to_end(pg_dsn: str) -> None:
    store = PostgresStore(dsn=pg_dsn)
    reader = PostgresHealthReader(dsn=pg_dsn)
    wake_store = PostgresWakeStore(dsn=pg_dsn)

    # Presence + closest_presence + monotonic unlock
    t_early = datetime(2026, 9, 16, 0, 0, 0, tzinfo=timezone.utc)
    t_late = datetime(2026, 9, 16, 0, 30, 0, tzinfo=timezone.utc)
    presence = wake_store.save_presence(
        observed_at=t_late,
        device="primary_phone",
        event="location_update",
        latitude=31.2304,
        longitude=121.4737,
        accuracy=15.0,
        city="Shanghai",
        district="Pudong",
        country="China",
    )
    assert presence.city == "Shanghai"
    assert presence.district == "Pudong"
    assert wake_store.latest_presence("primary_phone").id == presence.id
    assert (
        wake_store.closest_presence(
            device="primary_phone",
            wake_at=t_late,
            window=timedelta(hours=2),
        ).id
        == presence.id
    )

    # Monotonic unlock: saving older timestamp must NOT regress last_unlock_at
    wake_store.save_unlock(device="primary_phone", observed_at=t_late)
    wake_store.save_unlock(device="primary_phone", observed_at=t_early)
    assert wake_store.latest_unlock_at("primary_phone") == t_late

    # Insert watch sleep session and trigger morning report via SleepReportService
    bed = int(datetime(2026, 9, 15, 16, 0, 0, tzinfo=timezone.utc).timestamp())
    wake = int(datetime(2026, 9, 16, 0, 15, 0, tzinfo=timezone.utc).timestamp())
    store.upsert_normalized_record({
        "key": "sleep",
        "sid": "watch-s4",
        "time": wake,
        "zone_offset": 28800,
        "value": {
            "bedtime": bed,
            "wake_up_time": wake,
            "items": [{"state": 2, "start_time": bed, "end_time": wake}],
        },
        "raw_item": {
            "sid": "watch-s4",
            "key": "sleep",
            "time": wake,
            "zone_offset": 28800,
            "value": json.dumps({
                "bedtime": bed,
                "wake_up_time": wake,
                "items": [{"state": 2, "start_time": bed, "end_time": wake}],
            }),
        },
        "metrics": {
            "sleep_score": 85,
            "total_sleep_seconds": 495,
            "is_incomplete": False,
        },
    })

    triggered: list[tuple[str, str]] = []
    report_service = SleepReportService(
        store=wake_store,
        report_runner=lambda rid, kind: triggered.append((rid, kind)) or True,
        timezone=ZoneInfo("Asia/Shanghai"),
        device="primary_phone",
    )
    result = report_service.check_pending(now=t_late)
    assert result.ok is True
    assert result.status == "report_triggered"
    assert result.report_id is not None
    assert len(triggered) == 1

    # Duplicate claim on same sleep_source_record_id must return None
    dup_claim = wake_store.claim_delivery(
        report_id=str(uuid4()),
        report_date="2026-09-16",
        device="primary_phone",
        sleep_source_record_id=wake_store.get_delivery(result.report_id)["sleep_source_record_id"],
        sleep_fingerprint="fp-dup",
        report_kind="morning",
        includes_yesterday_health=True,
        sleep_snapshot={},
        presence_id=presence.id,
        claimed_at=t_late,
    )
    assert dup_claim is None

    # WakeContextService builds & persists immutable snapshot (ignore-duplicates winner)
    class FakeWeather:
        def fetch_weather(self, *args, **kwargs):
            return WeatherContext(
                available=True,
                timezone="Asia/Shanghai",
                current={"temperature_c": 24.0, "weather_code": 1},
                daily={"temperature_min_c": 20.0, "temperature_max_c": 27.0},
            )

    context_service = WakeContextService(
        store=wake_store,
        weather=FakeWeather(),
        health=MorningHealthService(reader=reader, timezone=ZoneInfo("Asia/Shanghai")),
        timezone_name="Asia/Shanghai",
    )
    ctx = context_service.get(result.report_id)
    assert ctx["report_id"] == result.report_id
    assert ctx["location"]["city"] == "Shanghai"
    assert "latitude" not in ctx["location"]

    # Second save_context_snapshot must keep the first winner
    first_snap = wake_store.get_context_snapshot(result.report_id)
    second_snap = wake_store.save_context_snapshot(
        result.report_id,
        schema_version="v-other",
        source_versions={"other": True},
        payload={"should_not": "overwrite"},
        snapshot_mode="native",
    )
    assert second_snap["schema_version"] == first_snap["schema_version"]


class _MockSupabasePostgREST:
    """In-memory PostgREST simulator enforcing GET-only read-only checks."""

    def __init__(
        self,
        tables: dict[str, list[dict[str, Any]]],
        *,
        fail_on_request: tuple[str, int] | None = None,
        server_max_rows: int | None = None,
        omit_content_range_total: bool = False,
        truncate_empty_on_request: tuple[str, int] | None = None,
        truncate_416_on_request: tuple[str, int] | None = None,
    ) -> None:
        self.tables = tables
        self.fail_on_request = fail_on_request
        self.server_max_rows = server_max_rows
        self.omit_content_range_total = omit_content_range_total
        self.truncate_empty_on_request = truncate_empty_on_request
        self.truncate_416_on_request = truncate_416_on_request
        self.methods_seen: list[str] = []
        self.requests_by_table: dict[str, int] = {}

    def transport(self) -> httpx.MockTransport:
        def handler(request: httpx.Request) -> httpx.Response:
            self.methods_seen.append(request.method)
            if request.method != "GET":
                return httpx.Response(405, json={"error": "read-only source"})
            table = request.url.path.rsplit("/", 1)[-1]
            self.requests_by_table[table] = self.requests_by_table.get(table, 0) + 1
            req_num = self.requests_by_table[table]
            if (
                self.fail_on_request is not None
                and self.fail_on_request == (table, req_num)
            ):
                return httpx.Response(500, json={"error": "simulated_source_failure"})

            rows = [dict(r) for r in self.tables.get(table, [])]
            params = request.url.params

            # Apply simple not.is.null filter if present
            for key, val in params.multi_items():
                if val == "not.is.null":
                    rows = [r for r in rows if r.get(key) is not None]

            order_expr = params.get("order")
            if order_expr:
                def _sort_val(col: str, val: Any) -> Any:
                    if val is None:
                        return ""
                    if isinstance(val, str) and (col.endswith("_at") or col in {"range_start", "range_end"}):
                        try:
                            dt = datetime.fromisoformat(val.replace("Z", "+00:00"))
                            if dt.tzinfo is None:
                                dt = dt.replace(tzinfo=timezone.utc)
                            return dt.astimezone(timezone.utc)
                        except ValueError:
                            return val
                    return val

                order_parts = [p.strip() for p in order_expr.split(",") if p.strip()]
                for part in reversed(order_parts):
                    col, _, direction = part.partition(".")
                    rows.sort(
                        key=lambda r: (r.get(col) is None, _sort_val(col, r.get(col))),
                        reverse=(direction == "desc"),
                    )

            total = len(rows)
            if (
                self.truncate_empty_on_request is not None
                and self.truncate_empty_on_request == (table, req_num)
            ):
                return httpx.Response(200, json=[], headers={"Content-Range": f"*/{total}"})
            if (
                self.truncate_416_on_request is not None
                and self.truncate_416_on_request == (table, req_num)
            ):
                return httpx.Response(416, json=[], headers={"Content-Range": f"*/{total}"})

            offset = int(params.get("offset") or 0)
            limit = int(params.get("limit") or max(total, 1))
            if self.server_max_rows is not None:
                limit = min(limit, self.server_max_rows)
            sliced = rows[offset : offset + limit]

            select = params.get("select", "*")
            if select != "*":
                cols = [c.strip() for c in select.split(",") if c.strip()]
                sliced = [{c: r.get(c) for c in cols} for r in sliced]

            total_token = "*" if self.omit_content_range_total else str(total)
            if not sliced:
                content_range = f"*/{total_token}"
            else:
                content_range = f"{offset}-{offset + len(sliced) - 1}/{total_token}"
            return httpx.Response(
                200,
                json=sliced,
                headers={"Content-Range": content_range},
            )

        return httpx.MockTransport(handler)


def _synthetic_source_dataset() -> dict[str, list[dict[str, Any]]]:
    delivery_id = "11111111-1111-4111-8111-111111111111"
    return {
        "health_records": [
            {
                "id": 10,
                "source": "xiaomi",
                "key": "steps",
                "source_record_id": "rec-steps-1",
                "measured_at": "2026-09-15T23:59:59+00:00",
                "source_updated_at": "2026-09-16T00:01:00+00:00",
                "sid": "watch-1",
                "zone_name": "Asia/Shanghai",
                "zone_offset": 28800,
                "value": {"steps": 111},
                "metrics": {"steps": 111},
                "created_at": "2026-09-16T00:01:00+00:00",
                "updated_at": "2026-09-16T00:01:00+00:00",
            },
            {
                "id": 11,
                "source": "xiaomi",
                "key": "steps",
                "source_record_id": "rec-steps-2",
                "measured_at": "2026-09-16T00:00:00+00:00",
                "source_updated_at": "2026-09-16T00:05:00+00:00",
                "sid": "watch-1",
                "zone_name": "Asia/Shanghai",
                "zone_offset": 28800,
                "value": {"steps": 2222},
                "metrics": {"steps": 2222},
                "created_at": "2026-09-16T00:05:00+00:00",
                "updated_at": "2026-09-16T00:05:00+00:00",
            },
            {
                "id": 12,
                "source": "xiaomi",
                "key": "stress",
                "source_record_id": "rec-stress-1",
                "measured_at": "2026-09-16T12:00:00+00:00",
                "source_updated_at": "2026-09-16T12:05:00+00:00",
                "sid": "watch-1",
                "zone_name": "Asia/Shanghai",
                "zone_offset": 28800,
                "value": {"stress": 37},
                "metrics": {"stress": 37, "level": "normal"},
                "created_at": "2026-09-16T12:05:00+00:00",
                "updated_at": "2026-09-16T12:05:00+00:00",
            },
            {
                "id": 13,
                "source": "xiaomi",
                "key": "steps",
                "source_record_id": "rec-steps-3",
                "measured_at": "2026-09-16T23:59:59+00:00",
                "source_updated_at": "2026-09-17T00:00:10+00:00",
                "sid": "watch-1",
                "zone_name": "Asia/Shanghai",
                "zone_offset": 28800,
                "value": {"steps": 3333},
                "metrics": {"steps": 3333},
                "created_at": "2026-09-17T00:00:10+00:00",
                "updated_at": "2026-09-17T00:00:10+00:00",
            },
            {
                "id": 14,
                "source": "xiaomi",
                "key": "temperature_characteristic",
                "source_record_id": "rec-temp-1",
                "measured_at": "2026-09-17T00:00:00+00:00",
                "source_updated_at": "2026-09-17T00:05:00+00:00",
                "sid": "watch-1",
                "zone_name": "Asia/Shanghai",
                "zone_offset": 28800,
                "value": {"temp": 36.55},
                "metrics": {"delta": 0.15},
                "created_at": "2026-09-17T00:05:00+00:00",
                "updated_at": "2026-09-17T00:05:00+00:00",
            },
        ],
        "heart_rate_samples": [
            {
                "id": 101,
                "source": "xiaomi",
                "measured_at": "2026-09-15T23:59:59+00:00",
                "bpm": 59,
                "source_record_id": "hr-0",
                "raw": {"key": "heart_rate", "sid": "watch-1"},
                "created_at": "2026-09-16T00:00:00+00:00",
            },
            {
                "id": 102,
                "source": "xiaomi",
                "measured_at": "2026-09-16T00:00:00+00:00",
                "bpm": 62,
                "source_record_id": "hr-1",
                "raw": {"key": "heart_rate", "sid": "watch-1"},
                "created_at": "2026-09-16T00:01:00+00:00",
            },
            {
                "id": 103,
                "source": "xiaomi",
                "measured_at": "2026-09-16T08:00:00+00:00",
                "bpm": 74,
                "source_record_id": "hr-2",
                "raw": {"key": "heart_rate", "sid": "watch-1"},
                "created_at": "2026-09-16T08:01:00+00:00",
            },
            {
                "id": 104,
                "source": "xiaomi",
                "measured_at": "2026-09-16T23:59:59+00:00",
                "bpm": 88,
                "source_record_id": "hr-3",
                "raw": {"key": "heart_rate", "sid": "watch-1"},
                "created_at": "2026-09-17T00:00:01+00:00",
            },
            {
                "id": 105,
                "source": "xiaomi",
                "measured_at": "2026-09-17T00:00:00+00:00",
                "bpm": 65,
                "source_record_id": "hr-4",
                "raw": {"key": "heart_rate", "sid": "watch-1"},
                "created_at": "2026-09-17T00:01:00+00:00",
            },
        ],
        "device_presence": [
            {
                "id": 7,
                "observed_at": "2026-09-16T00:10:00+00:00",
                "device": "primary_phone",
                "event": "location_update",
                "latitude": 31.23,
                "longitude": 121.474,
                "accuracy": 12.5,
                "city": "Shanghai",
                "district": "Pudong",
                "region": None,
                "country": "China",
                "source": "automate_location",
                "created_at": "2026-09-16T00:10:05+00:00",
            }
        ],
        "wake_report_deliveries": [
            {
                "id": delivery_id,
                "report_date": "2026-09-16",
                "device": "primary_phone",
                "sleep_source_record_id": "sleep-rec-1",
                "sleep_fingerprint": "fp-1",
                "report_kind": "morning",
                "includes_yesterday_health": True,
                "sleep_snapshot": {"score": 86},
                "presence_id": 7,
                "status": "completed",
                "claimed_at": "2026-09-16T00:20:00+00:00",
                "triggered_at": "2026-09-16T00:20:05+00:00",
                "created_at": "2026-09-16T00:20:00+00:00",
            }
        ],
        "morning_context_snapshots": [
            {
                "report_id": delivery_id,
                "schema_version": "v1",
                "source_versions": {"sleep": "1"},
                "payload": {"report_id": delivery_id, "summary": "ok"},
                "snapshot_mode": "native",
                "generated_at": "2026-09-16T00:21:00+00:00",
            }
        ],
        "xiaomi_sync_state": [
            {
                "source": "xiaomi",
                "key": "steps",
                "discovered": True,
                "initial_backfill_complete": True,
                "next_start_time": 1789516800,
                "source_checked_at": "2026-09-16T01:00:00+00:00",
                "source_check_status": "success",
                "source_latest_at": "2026-09-16T00:00:00+00:00",
                "next_recheck_at": "2026-09-16T01:30:00+00:00",
                "empty_check_count": 0,
                "source_check_detail": {"ok": True},
                "created_at": "2026-09-16T01:00:00+00:00",
                "updated_at": "2026-09-16T01:00:00+00:00",
            }
        ],
    }


def test_migrate_postgres_pagination_field_fidelity_idempotent_reimport_and_closed_interval(
    pg_dsn: str,
) -> None:
    dataset = _synthetic_source_dataset()
    mock_source = _MockSupabasePostgREST(dataset)

    # 1. Dry-run reads counts without writing to PostgreSQL
    dry = migrate_supabase_to_postgres(
        source_url="https://synthetic.supabase.example",
        source_key="sb_secret_synthetic",
        target_dsn=pg_dsn,
        page_size=2,
        dry_run=True,
        transport=mock_source.transport(),
    )
    assert dry["status"] == "dry_run"
    assert dry["tables"]["health_records"] == 5
    assert dry["tables"]["heart_rate_samples"] == 5
    assert set(mock_source.methods_seen) == {"GET"}

    # Target must still be empty after dry-run
    reader = PostgresHealthReader(dsn=pg_dsn)
    assert reader.query("steps", start_at="2026-09-01T00:00:00Z", end_at="2026-09-30T00:00:00Z")["count"] == 0

    # 2. Real migration with page_size=2 (forces 3 pages for 5-row tables)
    result1 = migrate_supabase_to_postgres(
        source_url="https://synthetic.supabase.example",
        source_key="sb_secret_synthetic",
        target_dsn=pg_dsn,
        page_size=2,
        transport=mock_source.transport(),
    )
    assert result1["status"] == "completed"
    assert result1["pages"]["health_records"] == 3
    assert result1["pages"]["heart_rate_samples"] == 3
    assert result1["tables"]["health_records"] == 5
    assert result1["tables"]["heart_rate_samples"] == 5
    assert set(mock_source.methods_seen) == {"GET"}

    # 3. Verification compares exact counts, min/max timestamps, and per-key fields
    ver = verify_migration(
        source_url="https://synthetic.supabase.example",
        source_key="sb_secret_synthetic",
        target_dsn=pg_dsn,
        sample_size=10,
        transport=mock_source.transport(),
    )
    assert ver["ok"] is True
    assert ver["tables"]["health_records"]["source_count"] == 5
    assert ver["tables"]["health_records"]["target_count"] == 5
    assert ver["tables"]["heart_rate_samples"]["source_count"] == 5
    assert ver["tables"]["heart_rate_samples"]["target_count"] == 5
    assert ver["tables"]["morning_context_snapshots"]["ok"] is True
    assert set(mock_source.methods_seen) == {"GET"}

    # 4. Duplicate re-import must be idempotent (no errors, identical row counts)
    result2 = migrate_supabase_to_postgres(
        source_url="https://synthetic.supabase.example",
        source_key="sb_secret_synthetic",
        target_dsn=pg_dsn,
        page_size=2,
        transport=mock_source.transport(),
    )
    assert result2["status"] == "completed"
    ver2 = verify_migration(
        source_url="https://synthetic.supabase.example",
        source_key="sb_secret_synthetic",
        target_dsn=pg_dsn,
        transport=mock_source.transport(),
    )
    assert ver2["ok"] is True

    # 5. Closed-interval queries on migrated generic records and heart_rate_samples
    steps_res = reader.query(
        "steps",
        start_at="2026-09-16T00:00:00Z",
        end_at="2026-09-16T23:59:59Z",
    )
    assert steps_res["count"] == 2
    assert [r["source_record_id"] for r in steps_res["records"]] == [
        "rec-steps-2",
        "rec-steps-3",
    ]
    assert steps_res["records"][0]["value"] == {"steps": 2222}
    assert steps_res["records"][1]["metrics"] == {"steps": 3333}

    stress_res = reader.query(
        "stress",
        start_at="2026-09-16T12:00:00Z",
        end_at="2026-09-16T12:00:00Z",
    )
    assert stress_res["count"] == 1
    assert stress_res["records"][0]["metrics"] == {"stress": 37, "level": "normal"}

    hr_res = reader.query(
        "heart_rate",
        start_at="2026-09-16T00:00:00Z",
        end_at="2026-09-16T23:59:59Z",
    )
    assert hr_res["count"] == 3
    assert [r["bpm"] for r in hr_res["records"]] == [62, 74, 88]

    # 6. Sequence was reset: inserting a new record after migration gets id > 14 / 105
    store = PostgresStore(dsn=pg_dsn)
    assert store.upsert_normalized_record({
        "key": "heart_rate",
        "sid": "watch-1",
        "time": int(datetime(2026, 9, 18, 0, 0, 0, tzinfo=timezone.utc).timestamp()),
        "value": {"bpm": 70},
    }) is True
    after_insert = reader.query(
        "heart_rate",
        start_at="2026-09-18T00:00:00Z",
        end_at="2026-09-18T00:00:00Z",
    )
    assert after_insert["count"] == 1
    assert after_insert["records"][0]["id"] > 105

    # 7. Verification detects divergence cleanly without exposing raw sensitive field values
    ver_mismatch = verify_migration(
        source_url="https://synthetic.supabase.example",
        source_key="sb_secret_synthetic",
        target_dsn=pg_dsn,
        tables=["heart_rate_samples"],
        transport=mock_source.transport(),
    )
    assert ver_mismatch["ok"] is False
    assert ver_mismatch["tables"]["heart_rate_samples"]["source_count"] == 5
    assert ver_mismatch["tables"]["heart_rate_samples"]["target_count"] == 6

    # Field mismatch on same row count must NOT echo raw sensitive source/target values
    with connect_postgres(pg_dsn) as conn:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM public.heart_rate_samples WHERE id > 105")
            cur.execute("UPDATE public.heart_rate_samples SET bpm = 99 WHERE id = 102")
        conn.commit()
    ver_field_mismatch = verify_migration(
        source_url="https://synthetic.supabase.example",
        source_key="sb_secret_synthetic",
        target_dsn=pg_dsn,
        tables=["heart_rate_samples"],
        transport=mock_source.transport(),
    )
    assert ver_field_mismatch["ok"] is False
    mismatches = ver_field_mismatch["tables"]["heart_rate_samples"]["mismatches"]
    assert mismatches
    for item in mismatches:
        assert "source" not in item
        assert "target" not in item
        assert item["kind"] == "field_mismatch"
        assert item["column"] == "bpm"


def test_show_config_and_migration_errors_never_leak_dsn_or_secrets(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from mi_health_link import cli, migrate_postgres

    secret_dsn = "postgresql://mi_health_app:super-secret-pg-pass@127.0.0.1:5432/mi_health_link"
    _clear_supabase_env(monkeypatch)
    monkeypatch.setenv("STORAGE_BACKEND", "postgres")
    monkeypatch.setenv("DATABASE_URL", secret_dsn)

    rc = cli.cmd_show_config(type("Args", (), {})())
    assert rc == 0
    captured = capsys.readouterr()
    assert "super-secret-pg-pass" not in captured.out
    assert secret_dsn not in captured.out
    assert "database_url" not in captured.out.lower()
    parsed = json.loads(captured.out)
    assert parsed["storage_backend"] == "postgres"
    assert parsed["postgres_configured"] is True

    # Migration CLI failure must not print raw DSN or password on stderr
    def boom(**kwargs):
        raise RuntimeError(f"connection failed for {secret_dsn}")

    monkeypatch.setattr(migrate_postgres, "migrate_supabase_to_postgres", boom)
    args = migrate_postgres.build_parser().parse_args([
        "--source-url",
        "https://synthetic.supabase.example",
        "--source-key",
        "sb_secret_synthetic",
        "--target-dsn",
        secret_dsn,
    ])
    err_rc = migrate_postgres.run(args)
    assert err_rc == 1
    err_out = capsys.readouterr()
    assert "super-secret-pg-pass" not in err_out.err
    assert secret_dsn not in err_out.err
    assert "RuntimeError" in err_out.err


def test_migrate_postgres_rolls_back_atomically_on_mid_migration_error(
    pg_dsn: str,
) -> None:
    # Case A: HTTP 500 on page 2 of heart_rate_samples after health_records already staged
    dataset = _synthetic_source_dataset()
    failing_http_source = _MockSupabasePostgREST(
        dataset,
        fail_on_request=("heart_rate_samples", 2),
    )
    with pytest.raises(httpx.HTTPStatusError):
        migrate_supabase_to_postgres(
            source_url="https://synthetic.supabase.example",
            source_key="sb_secret_synthetic",
            target_dsn=pg_dsn,
            tables=["health_records", "heart_rate_samples"],
            page_size=2,
            transport=failing_http_source.transport(),
        )

    with connect_postgres(pg_dsn) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT COUNT(*) AS cnt FROM public.health_records")
            assert cur.fetchone()["cnt"] == 0
            cur.execute("SELECT COUNT(*) AS cnt FROM public.heart_rate_samples")
            assert cur.fetchone()["cnt"] == 0

    # Case B: Constraint violation (bpm = -5 violates CHECK (bpm > 0)) mid-batch rolls back all tables
    bad_dataset = _synthetic_source_dataset()
    bad_dataset["heart_rate_samples"][3]["bpm"] = -5
    bad_source = _MockSupabasePostgREST(bad_dataset)
    with pytest.raises(Exception):
        migrate_supabase_to_postgres(
            source_url="https://synthetic.supabase.example",
            source_key="sb_secret_synthetic",
            target_dsn=pg_dsn,
            tables=["health_records", "heart_rate_samples"],
            page_size=2,
            transport=bad_source.transport(),
        )

    with connect_postgres(pg_dsn) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT COUNT(*) AS cnt FROM public.health_records")
            assert cur.fetchone()["cnt"] == 0
            cur.execute("SELECT COUNT(*) AS cnt FROM public.heart_rate_samples")
            assert cur.fetchone()["cnt"] == 0


def test_storage_backend_selection_no_silent_fallback_dual_auto_and_supabase_rollback(
    pg_dsn: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1. Explicit STORAGE_BACKEND=postgres without DATABASE_URL must fail loudly (no silent fallback)
    explicit_pg_missing_dsn = Settings(
        supabase_url="https://old.supabase.example",
        supabase_service_role_key="sb_secret_old",
        credentials_file=Path("creds.json"),
        region="cn",
        user_agent="test-agent",
        database_url=None,
        storage_backend="postgres",
    )
    with pytest.raises(ValueError, match="DATABASE_URL is required"):
        resolve_storage_backend(explicit_pg_missing_dsn)
    with pytest.raises(ValueError, match="DATABASE_URL is required"):
        build_sync_store(explicit_pg_missing_dsn)
    with pytest.raises(ValueError, match="DATABASE_URL is required"):
        build_health_reader(explicit_pg_missing_dsn)
    with pytest.raises(ValueError, match="DATABASE_URL is required"):
        build_wake_store(explicit_pg_missing_dsn)

    # 2. Dual config with STORAGE_BACKEND=auto stays compatible with Supabase default
    dual_auto = Settings(
        supabase_url="https://old.supabase.example",
        supabase_service_role_key="sb_secret_old",
        credentials_file=Path("creds.json"),
        region="cn",
        user_agent="test-agent",
        database_url=pg_dsn,
        storage_backend="auto",
    )
    assert resolve_storage_backend(dual_auto) == "supabase"

    # 3. Explicit STORAGE_BACKEND=postgres with dual config selects PostgreSQL
    dual_pg = Settings(
        supabase_url="https://old.supabase.example",
        supabase_service_role_key="sb_secret_old",
        credentials_file=Path("creds.json"),
        region="cn",
        user_agent="test-agent",
        database_url=pg_dsn,
        storage_backend="postgres",
    )
    assert resolve_storage_backend(dual_pg) == "postgres"
    assert isinstance(build_health_reader(dual_pg), PostgresHealthReader)
    assert isinstance(build_sync_store(dual_pg), PostgresStore)
    assert isinstance(build_wake_store(dual_pg), PostgresWakeStore)

    # 4. Rollback to Supabase config ONLY accesses mocked Supabase source, NEVER PostgreSQL
    _clear_supabase_env(monkeypatch)
    monkeypatch.setenv("STORAGE_BACKEND", "supabase")
    monkeypatch.setenv("SUPABASE_URL", "https://rollback.supabase.example")
    monkeypatch.setenv("SUPABASE_SERVICE_ROLE_KEY", "sb_secret_rollback")
    monkeypatch.setenv("DATABASE_URL", "postgresql://invalid-host-must-not-connect/db")

    rollback_settings = load_settings()
    assert resolve_storage_backend(rollback_settings) == "supabase"

    supabase_hits: list[str] = []

    def mock_supabase_handler(request: httpx.Request) -> httpx.Response:
        supabase_hits.append(str(request.url))
        return httpx.Response(
            200,
            json=[
                {
                    "id": 1,
                    "source": "xiaomi",
                    "key": "steps",
                    "measured_at": "2026-09-16T00:00:00+00:00",
                    "value": {"steps": 777},
                }
            ],
        )

    reader = build_health_reader(rollback_settings)
    reader.transport = httpx.MockTransport(mock_supabase_handler)
    res = reader.query(
        "steps",
        start_at="2026-09-16T00:00:00Z",
        end_at="2026-09-16T23:59:59Z",
    )
    assert res["count"] == 1
    assert res["records"][0]["value"] == {"steps": 777}
    assert len(supabase_hits) == 1
    assert supabase_hits[0].startswith("https://rollback.supabase.example/rest/v1/health_records")


def test_migrate_postgres_handles_server_capped_pages_unknown_total_and_short_read_rollback(
    pg_dsn: str,
) -> None:
    dataset = _synthetic_source_dataset()

    # Case 1: Server caps each response at 2 rows even though client requests page_size=5,
    # with known Content-Range total = 5 -> must NOT stop after page 1.
    capped_known = _MockSupabasePostgREST(dataset, server_max_rows=2)
    res_known = migrate_supabase_to_postgres(
        source_url="https://synthetic.supabase.example",
        source_key="sb_secret_synthetic",
        target_dsn=pg_dsn,
        tables=["health_records", "heart_rate_samples"],
        page_size=5,
        transport=capped_known.transport(),
    )
    assert res_known["tables"]["health_records"] == 5
    assert res_known["pages"]["health_records"] == 3
    assert res_known["tables"]["heart_rate_samples"] == 5
    assert res_known["pages"]["heart_rate_samples"] == 3

    # Clear tables before Case 2
    with connect_postgres(pg_dsn) as conn:
        with conn.cursor() as cur:
            cur.execute("TRUNCATE TABLE public.health_records, public.heart_rate_samples RESTART IDENTITY")
        conn.commit()

    # Case 2: Server caps at 2 rows AND omits total (Content-Range: 0-1/*) -> must continue until empty page.
    capped_unknown = _MockSupabasePostgREST(
        dataset,
        server_max_rows=2,
        omit_content_range_total=True,
    )
    res_unknown = migrate_supabase_to_postgres(
        source_url="https://synthetic.supabase.example",
        source_key="sb_secret_synthetic",
        target_dsn=pg_dsn,
        tables=["health_records"],
        page_size=5,
        transport=capped_unknown.transport(),
    )
    assert res_unknown["tables"]["health_records"] == 5
    assert res_unknown["pages"]["health_records"] == 3

    # Clear tables before Case 3
    with connect_postgres(pg_dsn) as conn:
        with conn.cursor() as cur:
            cur.execute("TRUNCATE TABLE public.health_records, public.heart_rate_samples RESTART IDENTITY")
        conn.commit()

    # Case 3a: Empty page returned before reaching known Content-Range total -> must fail and roll back!
    truncated_empty = _MockSupabasePostgREST(
        dataset,
        server_max_rows=2,
        truncate_empty_on_request=("heart_rate_samples", 2),
    )
    with pytest.raises(RuntimeError, match="Incomplete paginated read"):
        migrate_supabase_to_postgres(
            source_url="https://synthetic.supabase.example",
            source_key="sb_secret_synthetic",
            target_dsn=pg_dsn,
            tables=["health_records", "heart_rate_samples"],
            page_size=5,
            transport=truncated_empty.transport(),
        )
    with connect_postgres(pg_dsn) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT COUNT(*) AS cnt FROM public.health_records")
            assert cur.fetchone()["cnt"] == 0
            cur.execute("SELECT COUNT(*) AS cnt FROM public.heart_rate_samples")
            assert cur.fetchone()["cnt"] == 0

    # Case 3b: HTTP 416 returned before reaching known total -> must also fail and roll back!
    truncated_416 = _MockSupabasePostgREST(
        dataset,
        server_max_rows=2,
        truncate_416_on_request=("heart_rate_samples", 2),
    )
    with pytest.raises(RuntimeError, match="Incomplete paginated read"):
        migrate_supabase_to_postgres(
            source_url="https://synthetic.supabase.example",
            source_key="sb_secret_synthetic",
            target_dsn=pg_dsn,
            tables=["health_records", "heart_rate_samples"],
            page_size=5,
            transport=truncated_416.transport(),
        )
    with connect_postgres(pg_dsn) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT COUNT(*) AS cnt FROM public.health_records")
            assert cur.fetchone()["cnt"] == 0
            cur.execute("SELECT COUNT(*) AS cnt FROM public.heart_rate_samples")
            assert cur.fetchone()["cnt"] == 0


def test_migrate_postgres_preserves_jsonb_raw_string_and_type_fidelity(pg_dsn: str) -> None:
    dataset = {
        "health_records": [
            {
                "id": 1,
                "source": "xiaomi",
                "key": "sleep_diary",
                "source_record_id": "raw-json-str-1",
                "measured_at": "2026-09-16T08:00:00+08:00",
                "source_updated_at": "2026-09-16T08:05:00+08:00",
                "sid": "app-1",
                "zone_name": "Asia/Shanghai",
                "zone_offset": 28800,
                # Legitimate JSONB string scalar that looks like a JSON object!
                "value": '{"raw_string": 1, "nested": true}',
                "metrics": {"flag": True, "count": 1},
                "created_at": "2026-09-16T00:05:00Z",
                "updated_at": "2026-09-16T00:05:00Z",
            },
            {
                "id": 2,
                "source": "xiaomi",
                "key": "sleep_diary",
                "source_record_id": "raw-num-str-2",
                "measured_at": "2026-09-16T00:10:00+00:00",
                "source_updated_at": None,
                "sid": "app-1",
                "zone_name": "Asia/Shanghai",
                "zone_offset": 28800,
                # Legitimate JSONB string scalar "123" (must NOT become int 123)
                "value": "123",
                "metrics": {},
                "created_at": "2026-09-16T00:10:00+00:00",
                "updated_at": "2026-09-16T00:10:00+00:00",
            },
        ],
        "raw_records": [
            {
                "id": 1,
                "source": "xiaomi",
                "record_type": "raw_string_payload",
                "source_record_id": "rs-1",
                "measured_at": "2026-09-16T00:00:00+00:00",
                "payload": '{"opaque":"keep-as-string"}',
                "fetched_at": "2026-09-16T00:01:00+00:00",
            }
        ],
    }
    mock_source = _MockSupabasePostgREST(dataset)
    migrate_supabase_to_postgres(
        source_url="https://synthetic.supabase.example",
        source_key="sb_secret_synthetic",
        target_dsn=pg_dsn,
        tables=["raw_records", "health_records"],
        transport=mock_source.transport(),
    )

    # Verify PostgreSQL actually stored them as JSONB strings (jsonb_typeof = 'string')
    with connect_postgres(pg_dsn) as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id, jsonb_typeof(value) AS t, value FROM public.health_records ORDER BY id"
            )
            rows = cur.fetchall()
            assert rows[0]["t"] == "string"
            assert rows[0]["value"] == '{"raw_string": 1, "nested": true}'
            assert rows[1]["t"] == "string"
            assert rows[1]["value"] == "123"

    # Verification passes with non-UTC (+08:00) timestamps and raw JSONB strings
    ver_ok = verify_migration(
        source_url="https://synthetic.supabase.example",
        source_key="sb_secret_synthetic",
        target_dsn=pg_dsn,
        tables=["raw_records", "health_records"],
        transport=mock_source.transport(),
    )
    assert ver_ok["ok"] is True

    # Mutating target JSONB string '{"raw_string": 1, "nested": true}' into a JSONB object
    # MUST be detected as a mismatch (never aliased via json.loads).
    with connect_postgres(pg_dsn) as conn:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE public.health_records SET value = '{\"raw_string\": 1, \"nested\": true}'::jsonb WHERE id = 1"
            )
        conn.commit()

    ver_bad = verify_migration(
        source_url="https://synthetic.supabase.example",
        source_key="sb_secret_synthetic",
        target_dsn=pg_dsn,
        tables=["health_records"],
        transport=mock_source.transport(),
    )
    assert ver_bad["ok"] is False
    assert any(
        m["kind"] == "field_mismatch" and m["column"] == "value"
        for m in ver_bad["tables"]["health_records"]["mismatches"]
    )


def test_get_morning_heart_rate_daily_timezone_and_closed_interval_accuracy(pg_dsn: str) -> None:
    store = PostgresStore(dsn=pg_dsn)
    reader = PostgresHealthReader(dsn=pg_dsn)

    # Samples straddling midnight in Asia/Shanghai (+08:00):
    # 2026-09-15T15:59:59Z -> 2026-09-15 23:59:59+08:00 (outside [16:00Z, ...])
    # 2026-09-15T16:00:00Z -> 2026-09-16 00:00:00+08:00 (exact start boundary, day 2026-09-16)
    # 2026-09-16T15:59:59Z -> 2026-09-16 23:59:59+08:00 (exact end boundary, day 2026-09-16)
    # 2026-09-16T16:00:00Z -> 2026-09-17 00:00:00+08:00 (outside end boundary)
    store._upsert_table(
        table="heart_rate_samples",
        on_conflict="source,measured_at",
        body=[
            {"source": "xiaomi", "measured_at": "2026-09-15T15:59:59+00:00", "bpm": 50, "source_record_id": "hr-before", "raw": {}},
            {"source": "xiaomi", "measured_at": "2026-09-15T16:00:00+00:00", "bpm": 60, "source_record_id": "hr-start", "raw": {}},
            {"source": "xiaomi", "measured_at": "2026-09-16T15:59:59+00:00", "bpm": 90, "source_record_id": "hr-end", "raw": {}},
            {"source": "xiaomi", "measured_at": "2026-09-16T16:00:00+00:00", "bpm": 120, "source_record_id": "hr-after", "raw": {}},
            # Non-xiaomi source must be ignored by get_morning_heart_rate_daily
            {"source": "other", "measured_at": "2026-09-16T04:00:00+00:00", "bpm": 150, "source_record_id": "hr-other", "raw": {}},
        ],
    )

    shanghai = reader.query_daily_summaries(
        "heart_rate",
        start_at="2026-09-16T00:00:00+08:00",
        end_at="2026-09-16T23:59:59+08:00",
        timezone="Asia/Shanghai",
    )
    assert shanghai == {
        "metric": "heart_rate",
        "days": [
            {
                "day": "2026-09-16",
                "summary": {
                    "count": 2,
                    "field": "bpm",
                    "avg": 75.0,
                    "min": 60.0,
                    "max": 90.0,
                },
            }
        ],
    }

    utc = reader.query_daily_summaries(
        "heart_rate",
        start_at="2026-09-15T16:00:00Z",
        end_at="2026-09-16T15:59:59Z",
        timezone="UTC",
    )
    assert [d["day"] for d in utc["days"]] == ["2026-09-15", "2026-09-16"]
    assert utc["days"][0]["summary"]["avg"] == 60.0
    assert utc["days"][1]["summary"]["avg"] == 90.0


def test_least_privilege_app_role_and_non_superuser_owner_migration_role(
    ephemeral_postgres_dsn: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify role separation:
    1. A non-superuser table/schema owner role can run init-db + migrate-postgres
       (including transactional ALTER TABLE ... ALTER COLUMN id RESTART WITH ...).
    2. The least-privilege runtime role from deploy/self-hosted/postgres-init/02_app_role.sh
       can execute all runtime sync, reader, RPC, and wake-store operations, while being
       blocked from DDL, updating morning_context_snapshots, and running migrations.
    """
    import os
    from urllib.parse import parse_qs, urlparse
    from mi_health_link import cli

    parsed = urlparse(ephemeral_postgres_dsn)
    sock_dir = parse_qs(parsed.query)["host"][0]
    db_name = "mi_health_role_sep"
    owner_user = "mi_health_owner"
    owner_pass = "owner-role-pass"
    app_user = "mi_health_app"
    app_pass = "app-role-pass"

    with connect_postgres(ephemeral_postgres_dsn) as admin_conn:
        admin_conn.autocommit = True
        with admin_conn.cursor() as cur:
            cur.execute(f"DROP DATABASE IF EXISTS {db_name}")
            cur.execute(f"DROP ROLE IF EXISTS {app_user}")
            cur.execute(f"DROP ROLE IF EXISTS {owner_user}")
            cur.execute(
                f"CREATE ROLE {owner_user} LOGIN PASSWORD '{owner_pass}' "
                "NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT"
            )
            cur.execute(f"CREATE DATABASE {db_name} OWNER {owner_user}")

    with connect_postgres(
        f"postgresql://postgres@/{db_name}?host={quote(sock_dir, safe='')}"
    ) as db_admin_conn:
        with db_admin_conn.cursor() as cur:
            cur.execute(f"ALTER SCHEMA public OWNER TO {owner_user}")
        db_admin_conn.commit()

    owner_dsn = f"postgresql://{owner_user}:{owner_pass}@/{db_name}?host={quote(sock_dir, safe='')}"
    app_dsn = f"postgresql://{app_user}:{app_pass}@/{db_name}?host={quote(sock_dir, safe='')}"

    # 1. Non-superuser owner initializes schema via CLI using MIGRATION_DATABASE_URL
    _clear_supabase_env(monkeypatch)
    monkeypatch.setenv("MIGRATION_DATABASE_URL", owner_dsn)
    try:
        rc = cli.cmd_init_db(type("Args", (), {"dsn": None})())
        assert rc == 0
    finally:
        monkeypatch.delenv("MIGRATION_DATABASE_URL", raising=False)

    # 2. Non-superuser owner runs transactional migration (including ALTER TABLE ... RESTART)
    dataset = _synthetic_source_dataset()
    mock_source = _MockSupabasePostgREST(dataset)
    mig_res = migrate_supabase_to_postgres(
        source_url="https://synthetic.supabase.example",
        source_key="sb_secret_synthetic",
        target_dsn=owner_dsn,
        page_size=2,
        init_schema=False,
        transport=mock_source.transport(),
    )
    assert mig_res["status"] == "completed"
    ver_res = verify_migration(
        source_url="https://synthetic.supabase.example",
        source_key="sb_secret_synthetic",
        target_dsn=owner_dsn,
        transport=mock_source.transport(),
    )
    assert ver_res["ok"] is True

    # 3. Provision least-privilege runtime role using the actual deploy script
    psql_bin = _find_pg_bin("psql")
    assert psql_bin is not None, "psql binary is required to verify 02_app_role.sh"
    script_path = ROOT / "deploy" / "self-hosted" / "postgres-init" / "02_app_role.sh"
    env = dict(os.environ)
    env["PATH"] = f"{Path(psql_bin).parent}:{env.get('PATH', '')}"
    env["PGHOST"] = sock_dir
    env["POSTGRES_USER"] = "postgres"
    env["POSTGRES_DB"] = db_name
    env["MI_HEALTH_APP_USER"] = app_user
    env["MI_HEALTH_APP_PASSWORD"] = app_pass
    subprocess.run(["sh", str(script_path)], check=True, env=env, capture_output=True, text=True)

    # 4. Runtime role CAN perform normal writes, reads, RPC, unlock trigger, and append-only snapshot
    app_store = PostgresStore(dsn=app_dsn)
    app_reader = PostgresHealthReader(dsn=app_dsn)
    app_wake = PostgresWakeStore(dsn=app_dsn)

    assert app_store.upsert_normalized_record({
        "key": "heart_rate",
        "sid": "watch-1",
        "time": int(datetime(2026, 9, 18, 4, 0, 0, tzinfo=timezone.utc).timestamp()),
        "value": {"bpm": 68},
    }) is True
    daily = app_reader.query_daily_summaries(
        "heart_rate",
        start_at="2026-09-18T00:00:00Z",
        end_at="2026-09-18T23:59:59Z",
        timezone="UTC",
    )
    assert len(daily["days"]) == 1
    assert daily["days"][0]["summary"]["avg"] == 68.0

    t_unlock = datetime(2026, 9, 18, 5, 0, 0, tzinfo=timezone.utc)
    app_wake.save_unlock(device="primary_phone", observed_at=t_unlock)
    assert app_wake.latest_unlock_at("primary_phone") == t_unlock

    # Append-only morning_context_snapshots: INSERT + ON CONFLICT DO NOTHING works
    existing_report_id = dataset["wake_report_deliveries"][0]["id"]
    snap = app_wake.save_context_snapshot(
        existing_report_id,
        schema_version="v-ignored",
        source_versions={"x": 1},
        payload={"ignored": True},
        snapshot_mode="native",
    )
    assert snap["schema_version"] == "v1"

    # 5. Runtime role MUST be rejected from DDL, snapshot UPDATE, and migration RESTART
    with connect_postgres(app_dsn) as app_conn:
        with pytest.raises(Exception) as create_exc:
            with app_conn.cursor() as cur:
                cur.execute("CREATE TABLE public.should_fail (id int)")
        assert type(create_exc.value).__name__ == "InsufficientPrivilege"
        app_conn.rollback()

        with pytest.raises(Exception) as upd_exc:
            with app_conn.cursor() as cur:
                cur.execute(
                    "UPDATE public.morning_context_snapshots SET schema_version = 'tampered'"
                )
        assert type(upd_exc.value).__name__ == "InsufficientPrivilege"
        app_conn.rollback()

    with pytest.raises(Exception) as mig_exc:
        migrate_supabase_to_postgres(
            source_url="https://synthetic.supabase.example",
            source_key="sb_secret_synthetic",
            target_dsn=app_dsn,
            tables=["health_records"],
            init_schema=False,
            transport=mock_source.transport(),
        )
    assert type(mig_exc.value).__name__ == "InsufficientPrivilege"

    with connect_postgres(ephemeral_postgres_dsn) as admin_conn:
        admin_conn.autocommit = True
        with admin_conn.cursor() as cur:
            cur.execute(f"DROP DATABASE IF EXISTS {db_name}")
            cur.execute(f"DROP ROLE IF EXISTS {app_user}")
            cur.execute(f"DROP ROLE IF EXISTS {owner_user}")


def test_legacy_schema_compatibility_migration_verification_and_wake_trigger(
    pg_dsn: str,
) -> None:
    """Synthetic regression covering legacy DB shapes observed in production rehearsal:
    - heart_rate_samples & spo2_samples with natural PK (source, measured_at) and NO id column
    - xiaomi_sync_state with nullable source_check_detail = NULL
    - body_measurements with optional height_cm/body_temperature_c/skin_temperature_c (exact Decimal)
    - xiaomi_sync_jobs with optional updated_at
    - device_wake_state idempotent re-migration preserving updated_at without breaking runtime trigger
    - idempotent upgrade of an already-bootstrapped PostgreSQL DB via init_postgres_schema()
    """
    from decimal import Decimal

    legacy_tables: dict[str, list[dict[str, Any]]] = {
        "heart_rate_samples": [
            {
                "source": "xiaomi",
                "measured_at": "2026-09-16T00:00:00+00:00",
                "bpm": 61,
                "source_record_id": "hr-leg-1",
                "raw": {"k": 1},
                "created_at": "2026-09-16T00:01:00+00:00",
            },
            {
                "source": "xiaomi",
                "measured_at": "2026-09-16T00:05:00+00:00",
                "bpm": 72,
                "source_record_id": "hr-leg-2",
                "raw": {"k": 2},
                "created_at": "2026-09-16T00:06:00+00:00",
            },
            {
                "source": "xiaomi",
                "measured_at": "2026-09-16T00:10:00+00:00",
                "bpm": 83,
                "source_record_id": "hr-leg-3",
                "raw": {"k": 3},
                "created_at": "2026-09-16T00:11:00+00:00",
            },
        ],
        "spo2_samples": [
            {
                "source": "xiaomi",
                "measured_at": "2026-09-16T01:00:00+00:00",
                "percent": 98.5,
                "source_record_id": "spo2-leg-1",
                "raw": {"k": 1},
                "created_at": "2026-09-16T01:01:00+00:00",
            },
        ],
        "xiaomi_sync_state": [
            {
                "source": "xiaomi",
                "key": "steps",
                "discovered": True,
                "initial_backfill_complete": True,
                "next_start_time": 1789516800,
                "source_checked_at": "2026-09-16T02:00:00+00:00",
                "source_check_status": "success",
                "source_latest_at": "2026-09-16T01:00:00+00:00",
                "next_recheck_at": "2026-09-16T02:30:00+00:00",
                "empty_check_count": 0,
                "source_check_detail": None,
                "created_at": "2026-09-16T02:00:00+00:00",
                "updated_at": "2026-09-16T02:00:00+00:00",
            },
        ],
        "body_measurements": [
            {
                "id": 5,
                "source": "xiaomi",
                "source_record_id": "bm-leg-1",
                "measured_at": "2026-09-16T03:00:00+00:00",
                "height_cm": Decimal("172.5123456789012345"),
                "weight_kg": Decimal("61.2345678901234567"),
                "bmi": Decimal("20.57"),
                "body_fat_pct": Decimal("18.4"),
                "muscle_mass_kg": Decimal("46.2"),
                "bone_mass_kg": Decimal("2.8"),
                "body_water_pct": Decimal("58.1"),
                "basal_metabolism_kcal": Decimal("1450"),
                "body_temperature_c": Decimal("36.65"),
                "skin_temperature_c": Decimal("35.875"),
                "raw": {"exact": Decimal("0.1234567890123456789")},
                "created_at": "2026-09-16T03:01:00+00:00",
            },
        ],
        "xiaomi_sync_jobs": [
            {
                "job_id": "job-leg-1",
                "metric": "steps",
                "status": "completed",
                "created_at": "2026-09-16T04:00:00+00:00",
                "started_at": "2026-09-16T04:00:01+00:00",
                "completed_at": "2026-09-16T04:00:05+00:00",
                "result": {"ok": True},
                "error": None,
                "updated_at": "2026-09-16T04:00:06+00:00",
            },
        ],
        "device_wake_state": [
            {
                "device": "primary_phone",
                "last_unlock_at": "2026-09-15T06:00:00+00:00",
                "source": "automate_unlock",
                "updated_at": "2026-09-15T06:00:05+00:00",
            },
        ],
    }

    no_id_tables = {"heart_rate_samples", "spo2_samples"}

    def _encode_json(obj: Any) -> bytes:
        from mi_health_link.migrate_postgres import _dump_jsonb

        return _dump_jsonb(obj).encode("utf-8")

    def legacy_handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        table = request.url.path.rsplit("/", 1)[-1]
        params = request.url.params
        select = params.get("select", "*")
        order_expr = params.get("order") or ""

        # Simulate PostgREST 42703 undefined_column when querying `id` on legacy tables
        if table in no_id_tables:
            select_cols = [c.strip() for c in select.split(",") if c.strip()]
            order_cols = [p.strip().partition(".")[0] for p in order_expr.split(",") if p.strip()]
            if "id" in select_cols or "id" in order_cols:
                return httpx.Response(
                    400,
                    json={
                        "code": "42703",
                        "message": f"column {table}.id does not exist",
                    },
                )

        rows = [dict(r) for r in legacy_tables.get(table, [])]
        for key, val in params.multi_items():
            if val == "not.is.null":
                rows = [r for r in rows if r.get(key) is not None]
        if order_expr:
            for part in reversed([p.strip() for p in order_expr.split(",") if p.strip()]):
                col, _, direction = part.partition(".")
                rows.sort(
                    key=lambda r: (r.get(col) is None, str(r.get(col))),
                    reverse=(direction == "desc"),
                )
        total = len(rows)
        offset = int(params.get("offset") or 0)
        limit = int(params.get("limit") or max(total, 1))
        sliced = rows[offset : offset + limit]
        if select != "*":
            cols = [c.strip() for c in select.split(",") if c.strip()]
            sliced = [{c: r.get(c) for c in cols} for r in sliced]
        content_range = f"*/{total}" if not sliced else f"{offset}-{offset + len(sliced) - 1}/{total}"
        return httpx.Response(
            200,
            content=_encode_json(sliced),
            headers={"Content-Range": content_range, "Content-Type": "application/json"},
        )

    transport = httpx.MockTransport(legacy_handler)
    selected = list(legacy_tables.keys())

    # 1. Simulate an existing older PostgreSQL DB (pre-upgrade) and verify idempotent schema upgrade
    with connect_postgres(pg_dsn) as conn:
        with conn.cursor() as cur:
            cur.execute(
                "ALTER TABLE public.body_measurements "
                "DROP COLUMN IF EXISTS height_cm, "
                "DROP COLUMN IF EXISTS body_temperature_c, "
                "DROP COLUMN IF EXISTS skin_temperature_c"
            )
            cur.execute("ALTER TABLE public.xiaomi_sync_jobs DROP COLUMN IF EXISTS updated_at")
            cur.execute(
                "ALTER TABLE public.xiaomi_sync_state "
                "ALTER COLUMN source_check_detail SET NOT NULL"
            )
        conn.commit()
    init_postgres_schema(pg_dsn)

    # 2. Dry-run handles legacy no-id tables without failing on 42703
    dry = migrate_supabase_to_postgres(
        source_url="https://synthetic.supabase.example",
        source_key="sb_secret_synthetic",
        target_dsn=pg_dsn,
        tables=selected,
        dry_run=True,
        transport=transport,
    )
    assert dry["tables"]["heart_rate_samples"] == 3
    assert dry["tables"]["spo2_samples"] == 1

    # 3. First migration (multi-page on heart_rate_samples with page_size=2) + verification
    mig1 = migrate_supabase_to_postgres(
        source_url="https://synthetic.supabase.example",
        source_key="sb_secret_synthetic",
        target_dsn=pg_dsn,
        tables=selected,
        page_size=2,
        transport=transport,
    )
    assert mig1["status"] == "completed"
    assert mig1["pages"]["heart_rate_samples"] == 2
    ver1 = verify_migration(
        source_url="https://synthetic.supabase.example",
        source_key="sb_secret_synthetic",
        target_dsn=pg_dsn,
        tables=selected,
        transport=transport,
    )
    assert ver1["ok"] is True

    # Verify exact Decimal precision on newly added body_measurements columns & NULL source_check_detail
    with connect_postgres(pg_dsn) as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT height_cm, weight_kg, body_temperature_c, skin_temperature_c "
                "FROM public.body_measurements WHERE id = 5"
            )
            bm_row = cur.fetchone()
            assert bm_row["height_cm"] == Decimal("172.5123456789012345")
            assert bm_row["weight_kg"] == Decimal("61.2345678901234567")
            assert bm_row["body_temperature_c"] == Decimal("36.65")
            assert bm_row["skin_temperature_c"] == Decimal("35.875")

            cur.execute(
                "SELECT source_check_detail FROM public.xiaomi_sync_state "
                "WHERE source = 'xiaomi' AND key = 'steps'"
            )
            assert cur.fetchone()["source_check_detail"] is None

            cur.execute("SELECT updated_at FROM public.xiaomi_sync_jobs WHERE job_id = 'job-leg-1'")
            assert cur.fetchone()["updated_at"] == datetime(2026, 9, 16, 4, 0, 6, tzinfo=timezone.utc)

    # 4. Idempotent re-migration MUST preserve device_wake_state.updated_at (trigger bypassed during import)
    #    and keep legacy no-id heart_rate_samples/spo2_samples idempotent
    mig2 = migrate_supabase_to_postgres(
        source_url="https://synthetic.supabase.example",
        source_key="sb_secret_synthetic",
        target_dsn=pg_dsn,
        tables=selected,
        page_size=2,
        transport=transport,
    )
    assert mig2["status"] == "completed"
    ver2 = verify_migration(
        source_url="https://synthetic.supabase.example",
        source_key="sb_secret_synthetic",
        target_dsn=pg_dsn,
        tables=selected,
        transport=transport,
    )
    assert ver2["ok"] is True

    with connect_postgres(pg_dsn) as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT last_unlock_at, updated_at FROM public.device_wake_state "
                "WHERE device = 'primary_phone'"
            )
            wake_row = cur.fetchone()
            assert wake_row["last_unlock_at"] == datetime(2026, 9, 15, 6, 0, 0, tzinfo=timezone.utc)
            assert wake_row["updated_at"] == datetime(2026, 9, 15, 6, 0, 5, tzinfo=timezone.utc)

    # 5. Normal daily writes after migration MUST still execute keep_latest_device_unlock trigger!
    wake_store = PostgresWakeStore(dsn=pg_dsn)
    t_newer = datetime(2026, 9, 16, 7, 0, 0, tzinfo=timezone.utc)
    t_older = datetime(2026, 9, 15, 5, 0, 0, tzinfo=timezone.utc)
    wake_store.save_unlock(device="primary_phone", observed_at=t_newer)
    wake_store.save_unlock(device="primary_phone", observed_at=t_older)
    assert wake_store.latest_unlock_at("primary_phone") == t_newer
    with connect_postgres(pg_dsn) as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT updated_at FROM public.device_wake_state WHERE device = 'primary_phone'"
            )
            assert cur.fetchone()["updated_at"] > datetime(2026, 9, 15, 6, 0, 5, tzinfo=timezone.utc)

    # 6. SQL failure during device_wake_state migration MUST surface real CheckViolation (NOT
    #    InFailedSqlTransaction) and rollback cleanly with trigger STILL enabled!
    bad_wake = {
        "device_wake_state": [
            {
                "device": "primary_phone",
                "last_unlock_at": "2026-09-17T08:00:00+00:00",
                "source": "invalid_source_violates_check",
                "updated_at": "2026-09-17T08:00:05+00:00",
            },
        ],
    }
    with pytest.raises(Exception) as bad_exc:
        migrate_supabase_to_postgres(
            source_url="https://synthetic.supabase.example",
            source_key="sb_secret_synthetic",
            target_dsn=pg_dsn,
            tables=["device_wake_state"],
            init_schema=False,
            transport=_MockSupabasePostgREST(bad_wake).transport(),
        )
    assert type(bad_exc.value).__name__ == "CheckViolation"
    # Trigger must still be enabled after rollback (older unlock must not regress last_unlock_at)
    wake_store.save_unlock(device="primary_phone", observed_at=t_older)
    assert wake_store.latest_unlock_at("primary_phone") == t_newer

    # 7. New heart_rate insert after migrating legacy no-id rows auto-generates id > max(id)
    store = PostgresStore(dsn=pg_dsn)
    assert store.upsert_normalized_record({
        "key": "heart_rate",
        "sid": "watch-1",
        "time": int(datetime(2026, 9, 17, 0, 0, 0, tzinfo=timezone.utc).timestamp()),
        "value": {"bpm": 66},
    }) is True
    with connect_postgres(pg_dsn) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT COUNT(*) AS cnt, MAX(id) AS max_id FROM public.heart_rate_samples")
            hr_stats = cur.fetchone()
            assert hr_stats["cnt"] == 4
            assert hr_stats["max_id"] >= 4

    # 8. Empty legacy no-id table also resolves fallback cleanly
    legacy_tables["spo2_samples"] = []
    dry_empty = migrate_supabase_to_postgres(
        source_url="https://synthetic.supabase.example",
        source_key="sb_secret_synthetic",
        target_dsn=pg_dsn,
        tables=["spo2_samples"],
        dry_run=True,
        transport=transport,
    )
    assert dry_empty["tables"]["spo2_samples"] == 0
