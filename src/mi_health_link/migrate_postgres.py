from __future__ import annotations

import argparse
from datetime import date, datetime, timezone
from decimal import Decimal
import json
import os
import sys
from typing import Any, Callable

import httpx

from .config import load_settings
from .postgres_schema import (
    ALL_TABLES,
    IDENTITY_TABLES,
    TABLE_COLUMNS,
    TABLE_JSONB_COLUMNS,
    TABLE_PRIMARY_KEYS,
    TABLE_TIME_COLUMNS,
    connect_postgres,
    import_psycopg,
    init_postgres_schema,
    validate_table_and_columns,
)


def _load_json(data: str | bytes) -> Any:
    # Keep integer tokens as Python ints and fractional/exponent tokens exact.
    return json.loads(data, parse_float=Decimal)


def _dump_jsonb(value: Any) -> str:
    """Emit Decimal as an unquoted JSON number without a binary float conversion."""
    if isinstance(value, Decimal):
        if not value.is_finite():
            raise ValueError("Non-finite JSON number")
        return str(value)
    if isinstance(value, list):
        return "[" + ",".join(map(_dump_jsonb, value)) + "]"
    if isinstance(value, dict):
        items = (json.dumps(key) + ":" + _dump_jsonb(item) for key, item in value.items())
        return "{" + ",".join(items) + "}"
    return json.dumps(value, allow_nan=False)


def _normalize_timestamp_for_compare(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        dt = value
    else:
        text = str(value).strip()
        if not text:
            return None
        normalized = text.replace("Z", "+00:00").replace("z", "+00:00")
        # Handle Postgres short timezone offset like "+00"
        if len(normalized) >= 3 and normalized[-3] in "+-" and normalized[-2:].isdigit():
            normalized = normalized + ":00"
        try:
            dt = datetime.fromisoformat(normalized)
        except ValueError:
            return text
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).isoformat()


def _canonical_jsonb_value(value: Any) -> Any:
    """Recursively tag JSONB values by JSON type so strings, bools, numbers, and objects never alias."""
    if value is None:
        return ("null", None)
    if isinstance(value, bool):
        return ("bool", value)
    if isinstance(value, (int, Decimal, float)):
        return ("num", Decimal(str(value)) if isinstance(value, float) else value)
    if isinstance(value, str):
        return ("str", value)
    if isinstance(value, list):
        return ("list", tuple(_canonical_jsonb_value(item) for item in value))
    if isinstance(value, dict):
        return (
            "dict",
            tuple(
                sorted(
                    (str(k), _canonical_jsonb_value(v))
                    for k, v in value.items()
                )
            ),
        )
    return (type(value).__name__, value)


def _normalize_field_for_compare(table: str, column: str, value: Any) -> Any:
    if value is None:
        return None
    if column in TABLE_JSONB_COLUMNS.get(table, ()):
        # Preserve exact JSONB scalar/object types: do NOT json.loads() raw JSON strings.
        return _canonical_jsonb_value(value)
    if isinstance(value, (bool, int, Decimal, float)):
        return _canonical_jsonb_value(value)
    if isinstance(value, datetime):
        return _normalize_timestamp_for_compare(value)
    if isinstance(value, date):
        return value.isoformat()
    text = str(value)
    if column.endswith("_at") or column in {"range_start", "range_end"}:
        return _normalize_timestamp_for_compare(text)
    return text


def _compare_rows(
    table: str,
    source_rows: list[dict[str, Any]],
    target_rows: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    mismatches: list[dict[str, Any]] = []
    if len(source_rows) != len(target_rows):
        mismatches.append({
            "kind": "sample_length_mismatch",
            "source_len": len(source_rows),
            "target_len": len(target_rows),
        })
        return mismatches

    columns = TABLE_COLUMNS[table]
    for index, (src, dst) in enumerate(zip(source_rows, target_rows)):
        for col in columns:
            if col not in src:
                continue
            src_val = _normalize_field_for_compare(table, col, src.get(col))
            dst_val = _normalize_field_for_compare(table, col, dst.get(col))
            if src_val != dst_val:
                mismatches.append({
                    "kind": "field_mismatch",
                    "row_index": index,
                    "column": col,
                })
                if len(mismatches) >= 20:
                    return mismatches
    return mismatches


def _parse_content_range_total(response: httpx.Response) -> int | None:
    header = response.headers.get("Content-Range", "")
    if "/" not in header:
        return None
    total_str = header.rsplit("/", 1)[-1].strip()
    if not total_str or total_str == "*":
        return None
    try:
        return int(total_str)
    except ValueError:
        return None


def _content_range_total(response: httpx.Response, fallback: int) -> int:
    parsed = _parse_content_range_total(response)
    return fallback if parsed is None else parsed


_FALLBACK_NATURAL_KEYS: dict[str, tuple[str, ...]] = {
    "heart_rate_samples": ("source", "measured_at"),
    "spo2_samples": ("source", "measured_at"),
}


def _is_missing_column_error(response: httpx.Response, column: str) -> bool:
    if response.status_code != 400:
        return False
    body = response.text or ""
    body_lower = body.lower()
    return (
        "42703" in body
        or "PGRST204" in body
        or f"{column.lower()} does not exist" in body_lower
        or f".{column.lower()} does not exist" in body_lower
    )


class ReadOnlySupabaseSource:
    """Strictly read-only PostgREST reader (HTTP GET only; never writes or deletes)."""

    def __init__(
        self,
        url: str,
        service_role_key: str,
        *,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self.url = url.rstrip("/")
        self.service_role_key = service_role_key
        self.transport = transport
        self._resolved_keys: dict[str, tuple[str, ...]] = {}

    def _headers(self, *, count_exact: bool = False, range_header: str | None = None) -> dict[str, str]:
        headers = {
            "apikey": self.service_role_key,
            "Accept": "application/json",
        }
        if count_exact:
            headers["Prefer"] = "count=exact"
        if range_header is not None:
            headers["Range"] = range_header
            headers["Range-Unit"] = "items"
        if not self.service_role_key.startswith("sb_secret_"):
            headers["Authorization"] = f"Bearer {self.service_role_key}"
        return headers

    def _get(
        self,
        client: httpx.Client,
        table: str,
        *,
        params: dict[str, str] | list[tuple[str, str]],
        count_exact: bool = False,
        range_header: str | None = None,
    ) -> httpx.Response:
        if table not in TABLE_COLUMNS:
            raise ValueError(f"Unsupported table: {table}")
        response = client.get(
            f"{self.url}/rest/v1/{table}",
            params=params,
            headers=self._headers(count_exact=count_exact, range_header=range_header),
        )
        return response

    def key_columns(self, table: str) -> tuple[str, ...]:
        return self._resolved_keys.get(table, TABLE_PRIMARY_KEYS[table])

    def _fallback_keys(self, table: str) -> tuple[str, ...] | None:
        fallback = _FALLBACK_NATURAL_KEYS.get(table)
        if not fallback or self.key_columns(table) == fallback:
            return None
        return fallback

    def _pk_order(self, table: str, *, desc: bool = False) -> str:
        direction = "desc" if desc else "asc"
        return ",".join(f"{col}.{direction}" for col in self.key_columns(table))

    def count_rows(self, table: str) -> int:
        with httpx.Client(timeout=30.0, transport=self.transport) as client:
            first_col = self.key_columns(table)[0]
            response = self._get(
                client,
                table,
                params={"select": first_col, "limit": "1"},
                count_exact=True,
            )
            if _is_missing_column_error(response, first_col):
                fallback = self._fallback_keys(table)
                if fallback is not None:
                    self._resolved_keys[table] = fallback
                    response = self._get(
                        client,
                        table,
                        params={"select": fallback[0], "limit": "1"},
                        count_exact=True,
                    )
            if response.status_code == 416:
                return 0
            response.raise_for_status()
            rows = _load_json(response.content)
            fallback_count = len(rows) if isinstance(rows, list) else 0
            return _content_range_total(response, fallback_count)

    def iter_pages(
        self,
        table: str,
        *,
        page_size: int = 500,
    ):
        if int(page_size) <= 0:
            raise ValueError("page_size must be positive")
        order_expr = self._pk_order(table, desc=False)
        known_total: int | None = None
        offset = 0
        with httpx.Client(timeout=60.0, transport=self.transport) as client:
            while True:
                end = offset + int(page_size) - 1
                response = self._get(
                    client,
                    table,
                    params={
                        "select": "*",
                        "order": order_expr,
                        "limit": str(int(page_size)),
                        "offset": str(offset),
                    },
                    count_exact=True,
                    range_header=f"{offset}-{end}",
                )
                if offset == 0 and _is_missing_column_error(response, self.key_columns(table)[0]):
                    fallback = self._fallback_keys(table)
                    if fallback is not None:
                        self._resolved_keys[table] = fallback
                        order_expr = self._pk_order(table, desc=False)
                        continue
                if response.status_code == 416:
                    resp_total = _parse_content_range_total(response)
                    if resp_total != offset or known_total not in (None, offset):
                        raise RuntimeError(
                            f"Incomplete paginated read for {table}: unexpected HTTP 416 at {offset}"
                        )
                    break
                response.raise_for_status()
                resp_total = _parse_content_range_total(response)
                if resp_total is not None:
                    if known_total is not None and known_total != resp_total:
                        raise RuntimeError(f"Source count changed while reading {table}")
                    known_total = resp_total
                rows = _load_json(response.content)
                if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
                    raise ValueError(f"Invalid page for {table} at offset {offset}")
                if (
                    offset == 0
                    and rows
                    and self.key_columns(table)[0] not in rows[0]
                    and (fallback := self._fallback_keys(table)) is not None
                ):
                    self._resolved_keys[table] = fallback
                    order_expr = self._pk_order(table, desc=False)
                    known_total = None
                    continue
                if known_total is not None and offset + len(rows) > known_total:
                    raise RuntimeError(f"Excess rows while reading {table}")
                if not rows:
                    if known_total is not None and offset < known_total:
                        raise RuntimeError(
                            f"Incomplete paginated read for {table}: "
                            f"received {offset} of {known_total} rows"
                        )
                    break
                yield rows
                offset += len(rows)
                if known_total is not None and offset >= known_total:
                    break

    def fetch_edge_rows(
        self,
        table: str,
        *,
        limit: int = 20,
        desc: bool = False,
    ) -> list[dict[str, Any]]:
        with httpx.Client(timeout=30.0, transport=self.transport) as client:
            for _ in range(2):
                order_expr = self._pk_order(table, desc=desc)
                response = self._get(
                    client,
                    table,
                    params={
                        "select": "*",
                        "order": order_expr,
                        "limit": str(int(limit)),
                    },
                )
                if _is_missing_column_error(response, self.key_columns(table)[0]):
                    fallback = self._fallback_keys(table)
                    if fallback is not None:
                        self._resolved_keys[table] = fallback
                        continue
                if response.status_code == 416:
                    return []
                response.raise_for_status()
                payload = _load_json(response.content)
                rows = (
                    [dict(row) for row in payload if isinstance(row, dict)]
                    if isinstance(payload, list)
                    else []
                )
                if (
                    rows
                    and self.key_columns(table)[0] not in rows[0]
                    and (fallback := self._fallback_keys(table)) is not None
                ):
                    self._resolved_keys[table] = fallback
                    continue
                return rows
        return []

    def time_bounds(self, table: str) -> tuple[str | None, str | None]:
        time_col = TABLE_TIME_COLUMNS.get(table)
        if not time_col:
            return None, None
        with httpx.Client(timeout=30.0, transport=self.transport) as client:
            first_resp = self._get(
                client,
                table,
                params={
                    "select": time_col,
                    time_col: "not.is.null",
                    "order": f"{time_col}.asc",
                    "limit": "1",
                },
            )
            first_resp.raise_for_status()
            first_rows = _load_json(first_resp.content)

            last_resp = self._get(
                client,
                table,
                params={
                    "select": time_col,
                    time_col: "not.is.null",
                    "order": f"{time_col}.desc",
                    "limit": "1",
                },
            )
            last_resp.raise_for_status()
            last_rows = _load_json(last_resp.content)

        min_val = (
            _normalize_timestamp_for_compare(first_rows[0].get(time_col))
            if isinstance(first_rows, list) and first_rows and isinstance(first_rows[0], dict)
            else None
        )
        max_val = (
            _normalize_timestamp_for_compare(last_rows[0].get(time_col))
            if isinstance(last_rows, list) and last_rows and isinstance(last_rows[0], dict)
            else None
        )
        return min_val, max_val


def _resolve_tables(tables: list[str] | tuple[str, ...] | None) -> tuple[str, ...]:
    if not tables:
        return ALL_TABLES
    requested = [t.strip() for t in tables if t and t.strip()]
    unknown = [t for t in requested if t not in TABLE_COLUMNS]
    if unknown:
        raise ValueError(f"Unsupported table(s): {', '.join(unknown)}")
    # Preserve FK dependency order from ALL_TABLES.
    requested_set = set(requested)
    return tuple(t for t in ALL_TABLES if t in requested_set)


def _upsert_migration_rows(
    conn: Any,
    table: str,
    rows: list[dict[str, Any]],
    *,
    key_columns: tuple[str, ...] | None = None,
) -> int:
    if not rows:
        return 0
    _, sql, _, Jsonb = import_psycopg()
    pk_cols = list(key_columns or TABLE_PRIMARY_KEYS[table])
    jsonb_cols = TABLE_JSONB_COLUMNS.get(table, frozenset())
    allowed_cols = set(TABLE_COLUMNS[table])

    columns: list[str] = []
    seen: set[str] = set()
    for row in rows:
        for col in row:
            if col in allowed_cols and col not in seen:
                seen.add(col)
                columns.append(col)

    validate_table_and_columns(table, columns)
    missing_pk = [col for col in pk_cols if col not in seen]
    if missing_pk:
        raise ValueError(
            f"Migration row for {table} is missing primary key column(s): {', '.join(missing_pk)}"
        )

    update_cols = [col for col in columns if col not in set(pk_cols)]
    if update_cols:
        conflict_action = sql.SQL("DO UPDATE SET {}").format(
            sql.SQL(", ").join(
                sql.SQL("{} = EXCLUDED.{}").format(
                    sql.Identifier(col),
                    sql.Identifier(col),
                )
                for col in update_cols
            )
        )
    else:
        conflict_action = sql.SQL("DO NOTHING")

    stmt = sql.SQL(
        "INSERT INTO public.{table} ({cols}) VALUES ({placeholders}) "
        "ON CONFLICT ({pk}) {action}"
    ).format(
        table=sql.Identifier(table),
        cols=sql.SQL(", ").join(sql.Identifier(col) for col in columns),
        placeholders=sql.SQL(", ").join(sql.Placeholder() for _ in columns),
        pk=sql.SQL(", ").join(sql.Identifier(col) for col in pk_cols),
        action=conflict_action,
    )

    batch_params = []
    for row in rows:
        params = []
        for col in columns:
            val = row.get(col)
            if val is not None and col in jsonb_cols:
                val = Jsonb(val, dumps=_dump_jsonb)
            params.append(val)
        batch_params.append(params)
    with conn.cursor() as cur:
        cur.executemany(stmt, batch_params)
    return len(rows)


def _reset_identity_sequence(conn: Any, table: str) -> None:
    if table not in IDENTITY_TABLES:
        return
    _, sql, _, _ = import_psycopg()
    with conn.cursor() as cur:
        cur.execute(
            "SELECT 1 FROM information_schema.columns "
            "WHERE table_schema = 'public' AND table_name = %s "
            "AND column_name = 'id' AND is_identity = 'YES'",
            (table,),
        )
        if cur.fetchone() is None:
            return
        # RESTART participates in the import transaction, unlike setval().
        relation = sql.Identifier("public", table)
        cur.execute(sql.SQL("LOCK TABLE {} IN ACCESS EXCLUSIVE MODE").format(relation))
        cur.execute(sql.SQL("SELECT COALESCE(MAX(id), 0) + 1 AS next_id FROM {}").format(relation))
        next_id = cur.fetchone()["next_id"]
        cur.execute(
            sql.SQL("ALTER TABLE {} ALTER COLUMN id RESTART WITH {}").format(
                relation, sql.Literal(next_id)
            )
        )


def migrate_supabase_to_postgres(
    *,
    source_url: str,
    source_key: str,
    target_dsn: str,
    tables: list[str] | tuple[str, ...] | None = None,
    page_size: int = 500,
    init_schema: bool = True,
    dry_run: bool = False,
    transport: httpx.BaseTransport | None = None,
    progress: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """Read-only migration from Supabase PostgREST into self-hosted PostgreSQL.

    Runs all table writes inside a single atomic PostgreSQL transaction so any
    mid-migration failure rolls back cleanly without leaving partial target data.
    """
    emit = progress or (lambda _msg: None)
    selected_tables = _resolve_tables(tables)
    source = ReadOnlySupabaseSource(
        source_url,
        source_key,
        transport=transport,
    )

    if dry_run:
        counts = {}
        for table in selected_tables:
            count = source.count_rows(table)
            counts[table] = count
            emit(f"[dry-run] {table}: {count} source rows")
        return {
            "status": "dry_run",
            "tables": counts,
            "total_rows": sum(counts.values()),
        }

    if init_schema:
        emit("[migrate] ensuring standalone PostgreSQL schema")
        init_postgres_schema(target_dsn)

    migrated_counts: dict[str, int] = {}
    pages_by_table: dict[str, int] = {}

    with connect_postgres(target_dsn) as conn:
        try:
            for table in selected_tables:
                table_rows = 0
                table_pages = 0
                emit(f"[migrate] reading {table}")
                if table == "device_wake_state":
                    # Preserve source updated_at on idempotent re-imports without
                    # altering normal runtime writes; transaction rollback restores
                    # the trigger automatically on any failure.
                    with conn.cursor() as cur:
                        cur.execute(
                            "ALTER TABLE public.device_wake_state DISABLE TRIGGER USER"
                        )
                for page in source.iter_pages(table, page_size=page_size):
                    table_pages += 1
                    table_rows += _upsert_migration_rows(
                        conn,
                        table,
                        page,
                        key_columns=source.key_columns(table),
                    )
                if table == "device_wake_state":
                    with conn.cursor() as cur:
                        cur.execute(
                            "ALTER TABLE public.device_wake_state ENABLE TRIGGER USER"
                        )
                migrated_counts[table] = table_rows
                pages_by_table[table] = table_pages
                emit(
                    f"[migrate] staged {table}: {table_rows} rows across {table_pages} page(s)"
                )
            for table in selected_tables:
                _reset_identity_sequence(conn, table)
            conn.commit()
        except Exception:
            conn.rollback()
            raise

    return {
        "status": "completed",
        "tables": migrated_counts,
        "pages": pages_by_table,
        "total_rows": sum(migrated_counts.values()),
    }


def verify_migration(
    *,
    source_url: str,
    source_key: str,
    target_dsn: str,
    tables: list[str] | tuple[str, ...] | None = None,
    sample_size: int = 20,
    transport: httpx.BaseTransport | None = None,
) -> dict[str, Any]:
    """Read-only verification comparing Supabase source against PostgreSQL target."""
    if int(sample_size) <= 0:
        raise ValueError("sample_size must be positive")
    selected_tables = _resolve_tables(tables)
    source = ReadOnlySupabaseSource(
        source_url,
        source_key,
        transport=transport,
    )
    psycopg, sql, _, _ = import_psycopg()

    report_tables: dict[str, dict[str, Any]] = {}
    all_ok = True

    with connect_postgres(target_dsn) as conn:
        # Scope decoding to verification. Keep native NUMERIC values out of API serializers.
        psycopg.types.json.set_json_loads(_load_json, context=conn)
        for table in selected_tables:
            src_count = source.count_rows(table)
            src_min, src_max = source.time_bounds(table)
            src_first = source.fetch_edge_rows(table, limit=sample_size, desc=False)
            src_last = source.fetch_edge_rows(table, limit=sample_size, desc=True)

            with conn.cursor() as cur:
                cur.execute(
                    sql.SQL("SELECT COUNT(*) AS cnt FROM public.{table}").format(
                        table=sql.Identifier(table)
                    )
                )
                dst_count = int((cur.fetchone() or {}).get("cnt") or 0)

                time_col = TABLE_TIME_COLUMNS.get(table)
                dst_min: str | None = None
                dst_max: str | None = None
                if time_col:
                    cur.execute(
                        sql.SQL(
                            "SELECT MIN({t}) AS min_t, MAX({t}) AS max_t "
                            "FROM public.{table}"
                        ).format(
                            t=sql.Identifier(time_col),
                            table=sql.Identifier(table),
                        )
                    )
                    bounds = cur.fetchone() or {}
                    dst_min = _normalize_timestamp_for_compare(bounds.get("min_t"))
                    dst_max = _normalize_timestamp_for_compare(bounds.get("max_t"))

                pk_cols = source.key_columns(table)
                asc_order = sql.SQL(", ").join(
                    sql.SQL("{} ASC").format(sql.Identifier(col)) for col in pk_cols
                )
                desc_order = sql.SQL(", ").join(
                    sql.SQL("{} DESC").format(sql.Identifier(col)) for col in pk_cols
                )

                cur.execute(
                    sql.SQL(
                        "SELECT * FROM public.{table} ORDER BY {order} LIMIT %s"
                    ).format(table=sql.Identifier(table), order=asc_order),
                    (int(sample_size),),
                )
                dst_first = cur.fetchall()

                cur.execute(
                    sql.SQL(
                        "SELECT * FROM public.{table} ORDER BY {order} LIMIT %s"
                    ).format(table=sql.Identifier(table), order=desc_order),
                    (int(sample_size),),
                )
                dst_last = cur.fetchall()

            mismatches = [
                *[{"edge": "first", **m} for m in _compare_rows(table, src_first, dst_first)],
                *[{"edge": "last", **m} for m in _compare_rows(table, src_last, dst_last)],
            ]
            table_ok = (
                src_count == dst_count
                and src_min == dst_min
                and src_max == dst_max
                and not mismatches
            )
            if not table_ok:
                all_ok = False
            report_tables[table] = {
                "ok": table_ok,
                "source_count": src_count,
                "target_count": dst_count,
                "source_min_time": src_min,
                "target_min_time": dst_min,
                "source_max_time": src_max,
                "target_max_time": dst_max,
                "checked_first_rows": len(src_first),
                "checked_last_rows": len(src_last),
                "mismatches": mismatches,
            }

    return {
        "ok": all_ok,
        "tables": report_tables,
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m mi_health_link.migrate_postgres",
        description=(
            "Read-only migration and verification from Supabase PostgREST "
            "to self-hosted PostgreSQL."
        ),
    )
    parser.add_argument(
        "--source-url",
        default=None,
        help="Supabase project URL (defaults to SUPABASE_URL).",
    )
    parser.add_argument(
        "--source-key",
        default=None,
        help="Supabase server-side key (defaults to SUPABASE_SERVICE_ROLE_KEY).",
    )
    parser.add_argument(
        "--target-dsn",
        default=None,
        help=(
            "Target PostgreSQL migration connection URI "
            "(prefer MIGRATION_DATABASE_URL or DATABASE_URL env var to avoid exposing secrets in argv)."
        ),
    )
    parser.add_argument(
        "--tables",
        default=None,
        help="Optional comma-separated subset of tables to migrate/verify.",
    )
    parser.add_argument(
        "--page-size",
        type=int,
        default=500,
        help="PostgREST read page size (default: 500).",
    )
    parser.add_argument(
        "--sample-size",
        type=int,
        default=20,
        help="Edge sample size per table for field-level verification (default: 20).",
    )
    parser.add_argument(
        "--skip-init-schema",
        action="store_true",
        help="Do not run standalone PostgreSQL schema initialization before migrating.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Read source row counts without writing to PostgreSQL.",
    )
    parser.add_argument(
        "--verify-only",
        action="store_true",
        help="Only run read-only verification without migrating rows.",
    )
    parser.add_argument(
        "--no-verify",
        action="store_true",
        help="Skip post-migration verification.",
    )
    return parser


def run(args: argparse.Namespace) -> int:
    settings = load_settings()
    source_url = (args.source_url or settings.supabase_url or "").strip().rstrip("/")
    source_key = (args.source_key or settings.supabase_service_role_key or "").strip()
    target_dsn = (
        args.target_dsn
        or (os.getenv("MIGRATION_DATABASE_URL") or "").strip()
        or settings.database_url
        or ""
    ).strip()

    if not source_url or not source_key:
        print(
            "Source Supabase URL and service key are required "
            "(--source-url/--source-key or SUPABASE_URL/SUPABASE_SERVICE_ROLE_KEY).",
            file=sys.stderr,
        )
        return 2
    if not args.dry_run and not target_dsn:
        print(
            "Target PostgreSQL DSN is required "
            "(--target-dsn, MIGRATION_DATABASE_URL, or DATABASE_URL).",
            file=sys.stderr,
        )
        return 2

    tables = (
        [part.strip() for part in str(args.tables).split(",") if part.strip()]
        if args.tables
        else None
    )

    def progress(msg: str) -> None:
        print(msg, file=sys.stderr, flush=True)

    try:
        output: dict[str, Any] = {}
        if not args.verify_only:
            output["migration"] = migrate_supabase_to_postgres(
                source_url=source_url,
                source_key=source_key,
                target_dsn=target_dsn,
                tables=tables,
                page_size=args.page_size,
                init_schema=not args.skip_init_schema,
                dry_run=args.dry_run,
                progress=progress,
            )
        if not args.dry_run and (args.verify_only or not args.no_verify):
            verification = verify_migration(
                source_url=source_url,
                source_key=source_key,
                target_dsn=target_dsn,
                tables=tables,
                sample_size=args.sample_size,
            )
            output["verification"] = verification
            print(json.dumps(output, ensure_ascii=False, indent=2))
            return 0 if verification["ok"] else 1
        print(json.dumps(output, ensure_ascii=False, indent=2))
        return 0
    except Exception as exc:
        err_name = type(exc).__name__
        if err_name == "InsufficientPrivilege":
            print(
                f"Migration failed: {err_name} "
                "(ensure MIGRATION_DATABASE_URL uses the table/schema owner role, "
                "not the least-privilege runtime app role)",
                file=sys.stderr,
            )
        else:
            print(f"Migration failed: {err_name}", file=sys.stderr)
        return 1


def main(argv: list[str] | None = None) -> None:
    raise SystemExit(run(build_parser().parse_args(argv)))


if __name__ == "__main__":
    main()
