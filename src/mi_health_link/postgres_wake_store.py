from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from .postgres_schema import connect_postgres, import_psycopg, serialize_pg_row
from .wake_store import Delivery, Presence, WakeStore, _parse_datetime


class PostgresWakeStore:
    """Self-hosted PostgreSQL wake/morning-report store matching WakeStore."""

    def __init__(self, dsn: str) -> None:
        self.dsn = dsn

    def _connect(self):
        return connect_postgres(self.dsn)

    def save_presence(
        self,
        *,
        observed_at: datetime,
        device: str,
        event: str,
        latitude: float,
        longitude: float,
        accuracy: float | None,
        city: str | None,
        district: str | None,
        country: str | None,
    ) -> Presence:
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "INSERT INTO public.device_presence "
                    "(observed_at, device, event, latitude, longitude, accuracy, "
                    "city, district, country, source) "
                    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, 'automate_location') "
                    "RETURNING *",
                    (
                        observed_at.isoformat(),
                        device,
                        event,
                        round(latitude, 3),
                        round(longitude, 3),
                        accuracy,
                        city,
                        district,
                        country,
                    ),
                )
                row = cur.fetchone()
            conn.commit()
        if not row:
            raise RuntimeError("PostgreSQL did not return the saved presence")
        return WakeStore._presence(serialize_pg_row(dict(row)))

    def claim_delivery(
        self,
        *,
        report_id: str,
        report_date: str,
        device: str,
        sleep_source_record_id: str,
        sleep_fingerprint: str,
        report_kind: str,
        includes_yesterday_health: bool,
        sleep_snapshot: dict[str, Any],
        presence_id: int | None,
        claimed_at: datetime,
    ) -> Delivery | None:
        _, _, _, Jsonb = import_psycopg()
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "INSERT INTO public.wake_report_deliveries "
                    "(id, report_date, device, sleep_source_record_id, sleep_fingerprint, "
                    "report_kind, includes_yesterday_health, sleep_snapshot, presence_id, "
                    "status, claimed_at) "
                    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, 'triggering', %s) "
                    "ON CONFLICT DO NOTHING RETURNING *",
                    (
                        report_id,
                        report_date,
                        device,
                        sleep_source_record_id,
                        sleep_fingerprint,
                        report_kind,
                        bool(includes_yesterday_health),
                        Jsonb(sleep_snapshot),
                        presence_id,
                        claimed_at.isoformat(),
                    ),
                )
                row = cur.fetchone()
            conn.commit()
        if not row:
            return None
        return WakeStore._delivery(serialize_pg_row(dict(row)))

    def release_delivery(self, report_id: str) -> None:
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "DELETE FROM public.wake_report_deliveries "
                    "WHERE id = %s AND status = 'triggering'",
                    (report_id,),
                )
            conn.commit()

    def closest_presence(
        self,
        *,
        device: str,
        wake_at: datetime,
        window: timedelta,
    ) -> Presence | None:
        start = wake_at - window
        end = wake_at + window
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT * FROM public.device_presence "
                    "WHERE device = %s AND source = 'automate_location' "
                    "AND observed_at >= %s::timestamptz "
                    "AND observed_at <= %s::timestamptz "
                    "ORDER BY observed_at ASC",
                    (device, start.isoformat(), end.isoformat()),
                )
                rows = cur.fetchall()
        candidates = [
            WakeStore._presence(serialize_pg_row(dict(row)))
            for row in rows
        ]
        if not candidates:
            return None
        return min(
            candidates,
            key=lambda item: abs((item.observed_at - wake_at).total_seconds()),
        )

    def latest_sleep_sync_at(self) -> datetime | None:
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT source_checked_at FROM public.xiaomi_sync_state "
                    "WHERE source = 'xiaomi' AND key = 'sleep' LIMIT 1"
                )
                row = cur.fetchone()
        if not row or not row.get("source_checked_at"):
            return None
        value = row["source_checked_at"]
        return value if isinstance(value, datetime) else _parse_datetime(value)

    def list_sleep_rows(self, report_date: str) -> list[dict[str, Any]]:
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT source_record_id, start_at, end_at, score, "
                    "avg_hr, avg_spo2, avg_hrv_ms, raw "
                    "FROM public.sleep_sessions "
                    "WHERE source = 'xiaomi' "
                    "AND raw->>'sleep_day' = %s "
                    "AND raw->>'sleep_source' = 'watch' "
                    "ORDER BY end_at ASC",
                    (report_date,),
                )
                rows = cur.fetchall()
        return [serialize_pg_row(dict(row)) for row in rows]

    def list_deliveries(
        self,
        device: str,
        report_date: str,
    ) -> list[dict[str, Any]]:
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT * FROM public.wake_report_deliveries "
                    "WHERE device = %s AND report_date = %s "
                    "ORDER BY created_at ASC",
                    (device, report_date),
                )
                rows = cur.fetchall()
        return [serialize_pg_row(dict(row)) for row in rows]

    def get_delivery(self, report_id: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT * FROM public.wake_report_deliveries "
                    "WHERE id = %s LIMIT 1",
                    (report_id,),
                )
                row = cur.fetchone()
        return serialize_pg_row(dict(row)) if row else None

    def get_context_snapshot(self, report_id: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT * FROM public.morning_context_snapshots "
                    "WHERE report_id = %s LIMIT 1",
                    (report_id,),
                )
                row = cur.fetchone()
        return serialize_pg_row(dict(row)) if row else None

    def save_context_snapshot(
        self,
        report_id: str,
        *,
        schema_version: str,
        source_versions: dict[str, Any],
        payload: dict[str, Any],
        snapshot_mode: str,
    ) -> dict[str, Any]:
        if snapshot_mode not in {"native", "legacy_hydrated"}:
            raise ValueError("snapshot_mode must be native or legacy_hydrated")
        _, _, _, Jsonb = import_psycopg()
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "INSERT INTO public.morning_context_snapshots "
                    "(report_id, schema_version, source_versions, payload, snapshot_mode) "
                    "VALUES (%s, %s, %s, %s, %s) "
                    "ON CONFLICT (report_id) DO NOTHING RETURNING *",
                    (
                        report_id,
                        schema_version,
                        Jsonb(source_versions),
                        Jsonb(payload),
                        snapshot_mode,
                    ),
                )
                row = cur.fetchone()
            conn.commit()
        if row:
            return serialize_pg_row(dict(row))
        winner = self.get_context_snapshot(report_id)
        if winner is None:
            raise RuntimeError("PostgreSQL did not return or persist the context snapshot")
        return winner

    def get_presence(self, presence_id: int) -> Presence | None:
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT * FROM public.device_presence WHERE id = %s LIMIT 1",
                    (int(presence_id),),
                )
                row = cur.fetchone()
        if not row:
            return None
        return WakeStore._presence(serialize_pg_row(dict(row)))

    def save_unlock(self, *, device: str, observed_at: datetime) -> None:
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "INSERT INTO public.device_wake_state "
                    "(device, last_unlock_at, source, updated_at) "
                    "VALUES (%s, %s::timestamptz, 'automate_unlock', now()) "
                    "ON CONFLICT (device) DO UPDATE SET "
                    "last_unlock_at = GREATEST("
                    "public.device_wake_state.last_unlock_at, EXCLUDED.last_unlock_at"
                    "), "
                    "updated_at = now()",
                    (device, observed_at.isoformat()),
                )
            conn.commit()

    def latest_unlock_at(self, device: str) -> datetime | None:
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT last_unlock_at FROM public.device_wake_state "
                    "WHERE device = %s LIMIT 1",
                    (device,),
                )
                row = cur.fetchone()
        if not row or not row.get("last_unlock_at"):
            return None
        value = row["last_unlock_at"]
        return value if isinstance(value, datetime) else _parse_datetime(value)

    def latest_presence(self, device: str) -> Presence | None:
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT * FROM public.device_presence "
                    "WHERE device = %s AND source = 'automate_location' "
                    "ORDER BY observed_at DESC LIMIT 1",
                    (device,),
                )
                row = cur.fetchone()
        if not row:
            return None
        return WakeStore._presence(serialize_pg_row(dict(row)))

    def list_sleep_rows_for_days(self, days: tuple[str, ...]) -> list[dict[str, Any]]:
        if not days:
            return []
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT source_record_id, start_at, end_at, score, "
                    "avg_hr, avg_spo2, avg_hrv_ms, raw "
                    "FROM public.sleep_sessions "
                    "WHERE source = 'xiaomi' "
                    "AND raw->>'sleep_day' = ANY(%s) "
                    "AND raw->>'sleep_source' = 'watch' "
                    "ORDER BY end_at ASC",
                    (list(days),),
                )
                rows = cur.fetchall()
        return [serialize_pg_row(dict(row)) for row in rows]

    def list_deliveries_for_days(
        self,
        device: str,
        days: tuple[str, ...],
    ) -> list[dict[str, Any]]:
        if not days:
            return []
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT * FROM public.wake_report_deliveries "
                    "WHERE device = %s AND report_date = ANY(%s::date[]) "
                    "ORDER BY created_at ASC",
                    (device, list(days)),
                )
                rows = cur.fetchall()
        return [serialize_pg_row(dict(row)) for row in rows]

    def complete_delivery(self, report_id: str, triggered_at: datetime) -> None:
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "UPDATE public.wake_report_deliveries "
                    "SET status = 'completed', triggered_at = %s::timestamptz "
                    "WHERE id = %s AND status = 'triggering'",
                    (triggered_at.isoformat(), report_id),
                )
            conn.commit()
