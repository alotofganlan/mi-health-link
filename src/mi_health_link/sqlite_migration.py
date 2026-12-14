from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import json
import sqlite3
from contextlib import closing
from datetime import datetime, timezone

import httpx

from .mcp_health_data import NormalizedHealthReader


_SCHEMAS = {
    "health_records": """source TEXT NOT NULL, key TEXT NOT NULL,
        source_record_id TEXT NOT NULL, measured_at TEXT NOT NULL,
        source_updated_at TEXT, sid TEXT, zone_name TEXT, zone_offset INTEGER,
        value TEXT, metrics TEXT, PRIMARY KEY(source,key,source_record_id)""",
    "heart_rate_samples": """source TEXT NOT NULL, measured_at TEXT NOT NULL,
        bpm INTEGER NOT NULL, source_record_id TEXT, raw TEXT,
        PRIMARY KEY(source,measured_at)""",
}
_JSON = {"value", "metrics", "raw"}


def _instant(value: str) -> str:
    dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        raise ValueError("Timestamp requires an offset")
    return dt.astimezone(timezone.utc).isoformat()


def _insert(db, table, columns, row):
    values = []
    for field in columns:
        value = row.get(field)
        if field in ("source", "key", "measured_at") or (
            table == "health_records" and field == "source_record_id"
        ):
            if not isinstance(value, str) or not value.strip():
                raise SQLiteMigrationError(f"Invalid {table}.{field}", stage="validate",
                                           table=table, field=field)
        if field == "measured_at":
            value = _instant(value)
        elif field in _JSON and value is not None:
            value = json.dumps(value, ensure_ascii=False, allow_nan=False)
        values.append(value)
    placeholders = ",".join("?" for _ in columns)
    db.execute(f"INSERT INTO {table} VALUES ({placeholders})", values)



DEFAULT_MIGRATION_TABLES: tuple[str, ...] = (
    "health_records",
    "heart_rate_samples",
)


class SQLiteMigrationError(RuntimeError):
    """Raised when migrating Supabase records into SQLite fails."""

    def __init__(
        self,
        message: str,
        *,
        stage: str | None = None,
        table: str | None = None,
        field: str | None = None,
    ) -> None:
        super().__init__(message)
        self.stage = stage
        self.table = table
        self.field = field


@dataclass(frozen=True)
class MigrationResult:
    sqlite_path: Path
    table_counts: dict[str, int]
    pages_fetched: dict[str, int]


def migrate_supabase_to_sqlite(
    *,
    supabase_url: str,
    service_role_key: str,
    sqlite_path: Path | str,
    tables: Sequence[str] = DEFAULT_MIGRATION_TABLES,
    page_size: int = 1000,
    transport: httpx.BaseTransport | None = None,
) -> MigrationResult:
    """Replace selected snapshots in one transaction, including schema creation."""
    if page_size < 1 or not tables or set(tables) - _SCHEMAS.keys():
        raise ValueError("Invalid page size or table selection")
    path = Path(sqlite_path)
    counts, pages = {}, {}
    headers = {"apikey": service_role_key, "Authorization": f"Bearer {service_role_key}"}
    stage, table = "open", None
    try:
        with closing(sqlite3.connect(path)) as db, db, httpx.Client(
            transport=transport, headers=headers, timeout=30
        ) as client:
            db.execute("BEGIN IMMEDIATE")
            for table in tables:
                stage = "write"
                db.execute(f"CREATE TABLE IF NOT EXISTS {table} ({_SCHEMAS[table]})")
                columns = [r[1] for r in db.execute(f"PRAGMA table_info({table})")]
                db.execute(f"DELETE FROM {table}")
                counts[table] = pages[table] = 0
                while True:
                    stage = "read"
                    response = client.get(
                        f"{supabase_url.rstrip('/')}/rest/v1/{table}",
                        params={"order": "id.asc", "offset": counts[table], "limit": page_size},
                    )
                    response.raise_for_status()
                    rows = response.json()
                    if not isinstance(rows, list) or not all(isinstance(r, dict) for r in rows):
                        raise ValueError("Invalid page")
                    pages[table] += 1
                    if not rows:
                        break
                    stage = "write"
                    for row in rows:
                        _insert(db, table, columns, row)
                    counts[table] += len(rows)
    except (sqlite3.Error, httpx.HTTPError, ValueError, TypeError):
        raise SQLiteMigrationError(
            f"SQLite migration failed during {stage} ({table or 'database'})",
            stage=stage, table=table,
        ) from None
    return MigrationResult(path, counts, pages)


class SQLiteHealthReader:
    """Read normalized health records from a local SQLite database."""

    def __init__(self, sqlite_path: Path | str) -> None:
        self.sqlite_path = Path(sqlite_path)

    def query(
        self,
        metric: str,
        *,
        start_at: str,
        end_at: str,
        limit: int = 500,
        offset: int = 0,
    ) -> dict[str, Any]:
        source = NormalizedHealthReader._source(metric)
        if source.table not in _SCHEMAS or not 1 <= limit <= 5000 or offset < 0:
            raise ValueError("Unsupported SQLite metric or pagination")
        sql = f"SELECT * FROM {source.table} WHERE source=? AND measured_at BETWEEN ? AND ?"
        params = [source.source, _instant(start_at), _instant(end_at)]
        if source.key_filter:
            sql += " AND key=?"
            params.append(metric)
        sql += " ORDER BY measured_at, source_record_id LIMIT ? OFFSET ?"
        uri = self.sqlite_path.resolve().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True)) as db:
            db.row_factory = sqlite3.Row
            records = [dict(row) for row in db.execute(sql, (*params, limit, offset))]
        for row in records:
            for field in _JSON.intersection(row):
                if row[field] is not None:
                    row[field] = json.loads(row[field])
        return {"metric": metric, "count": len(records), "records": records}

    def close(self) -> None:
        return None
