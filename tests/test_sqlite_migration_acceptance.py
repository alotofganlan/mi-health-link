from __future__ import annotations

import asyncio
import base64
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import socket
import sqlite3
import subprocess
import sys
import time
from typing import Any
from urllib.parse import parse_qs, urlsplit

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
import dotenv
import httpx
import jwt
import jwt.api_jwt
import mcp.server.auth.handlers.token as mcp_token_handler
import mcp.server.auth.middleware.bearer_auth as mcp_bearer_auth
import pytest

import mi_health_link.config as mhl_config
import mi_health_link.mcp_config as mhl_mcp_config
from mi_health_link.local_oauth import (
    LocalOAuthConfigError,
    create_app_from_env,
)
from mi_health_link.mcp_health_data import NormalizedHealthReader
from mi_health_link.sqlite_migration import (
    SQLiteHealthReader,
    SQLiteMigrationError,
    migrate_supabase_to_sqlite,
)


# ---------------------------------------------------------------------------
# Constants & canonical mock fixtures
# ---------------------------------------------------------------------------

FIXED_CLOCK_START = datetime(2026, 1, 1, 12, 0, 0, tzinfo=timezone.utc)
QUERY_WINDOW_START = "2026-01-01T00:00:00Z"
QUERY_WINDOW_END = "2026-01-01T01:00:00Z"
NEXT_DAY_WINDOW_START = "2026-01-02T00:00:00Z"
NEXT_DAY_WINDOW_END = "2026-01-02T01:00:00Z"

MOCK_SUPABASE_ORIGIN = "https://mock-supabase.invalid"
MOCK_LEGACY_ISSUER = f"{MOCK_SUPABASE_ORIGIN}/auth/v1"
MOCK_LEGACY_JWKS_URL = f"{MOCK_LEGACY_ISSUER}/.well-known/jwks.json"
MOCK_LEGACY_PUBLISHABLE_KEY = "sb_publishable_mock_acceptance_only"
MOCK_LEGACY_SERVICE_ROLE_KEY = "sb_secret_mock_acceptance_do_not_leak"
MOCK_LEGACY_KID = "legacy-mock-key-1"

LOCAL_ORIGIN = "https://local-health.example.test"
LOCAL_PUBLIC_URL = f"{LOCAL_ORIGIN}/mcp"
LOCAL_ISSUER_URL = LOCAL_ORIGIN
LOCAL_CLIENT_ID = "acceptance-test-client"
LOCAL_REDIRECT_URI = "https://client.example.test/callback"
LOCAL_KID = "local-key-1"

HEALTH_RECORDS_BUSINESS_FIELDS: tuple[str, ...] = (
    "source",
    "key",
    "source_record_id",
    "measured_at",
    "source_updated_at",
    "sid",
    "zone_name",
    "zone_offset",
    "value",
    "metrics",
)
HEART_RATE_BUSINESS_FIELDS: tuple[str, ...] = (
    "source",
    "measured_at",
    "bpm",
    "source_record_id",
    "raw",
)
TIMESTAMP_FIELDS: frozenset[str] = frozenset({"measured_at", "source_updated_at"})
JSON_FIELDS: frozenset[str] = frozenset({"value", "metrics", "raw"})
EXCLUDED_AUDIT_FIELDS: frozenset[str] = frozenset(
    {"id", "created_at", "updated_at", "imported_at"}
)

ENV_PREFIXES_TO_CLEAR: tuple[str, ...] = (
    "SUPABASE_",
    "MCP_",
    "DATABASE_",
    "POSTGRES_",
    "STORAGE_",
    "SQLITE_",
    "XIAOMI_",
    "WAKE_",
    "ALGO_CURSE_",
    "NIGHTSCOUT_",
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "NO_PROXY",
    "http_proxy",
    "https_proxy",
    "all_proxy",
    "no_proxy",
)


def make_record_a() -> dict[str, Any]:
    return {
        "id": 101,
        "source": "xiaomi",
        "key": "temperature_characteristic",
        "source_record_id": "a",
        "measured_at": "2026-01-01T00:00:00Z",
        "source_updated_at": None,
        "sid": None,
        "zone_name": "Asia/Shanghai",
        "zone_offset": 28800,
        "value": {"v": 0},
        "metrics": {},
        "created_at": "2026-01-01T00:00:05Z",
        "updated_at": "2026-01-01T00:00:05Z",
    }


def make_record_b() -> dict[str, Any]:
    return {
        "id": 102,
        "source": "xiaomi",
        "key": "temperature_characteristic",
        "source_record_id": "b",
        "measured_at": "2026-01-01T01:00:00Z",
        "source_updated_at": "2026-01-01T01:01:00Z",
        "sid": "007",
        "zone_name": "Asia/Shanghai",
        "zone_offset": 28800,
        "value": {"v": 36.5},
        "metrics": {"tags": ["晨间", "复测"]},
        "created_at": "2026-01-01T01:01:05Z",
        "updated_at": "2026-01-01T01:01:05Z",
    }


def make_record_h() -> dict[str, Any]:
    return {
        "id": 201,
        "source": "xiaomi",
        "measured_at": "2026-01-01T00:30:00Z",
        "bpm": 72,
        "source_record_id": "h",
        "raw": {
            "key": "heart_rate",
            "sid": None,
            "zone_name": "Asia/Shanghai",
            "zone_offset": 28800,
        },
        "created_at": "2026-01-01T00:30:05Z",
    }


def make_standard_snapshot() -> dict[str, list[dict[str, Any]]]:
    return {
        "health_records": [make_record_a(), make_record_b()],
        "heart_rate_samples": [make_record_h()],
    }


# ---------------------------------------------------------------------------
# Isolation: Frozen clock, outbound network blocker, and mock Supabase
# ---------------------------------------------------------------------------


class OutboundNetworkBlockedError(RuntimeError):
    """Raised when test code attempts an unmocked or closed outbound request."""


class FrozenClock:
    def __init__(self, initial: datetime) -> None:
        self._current = initial.astimezone(timezone.utc)

    def now(self, tz: timezone | None = None) -> datetime:
        if tz is None:
            return self._current.replace(tzinfo=None)
        return self._current.astimezone(tz)

    def timestamp(self) -> float:
        return self._current.timestamp()

    def advance(self, *, seconds: float) -> None:
        self._current = self._current + timedelta(seconds=seconds)


def _make_frozen_datetime_cls(clock: FrozenClock) -> type[datetime]:
    class _FrozenDatetime(datetime):
        @classmethod
        def now(cls, tz: timezone | None = None) -> datetime:
            return clock.now(tz)

    return _FrozenDatetime


class _ClockTimeProxy:
    def __init__(self, clock: FrozenClock) -> None:
        self._clock = clock

    def time(self) -> float:
        return self._clock.timestamp()

    def __getattr__(self, name: str) -> Any:
        return getattr(time, name)


def _parse_iso_instant(value: Any) -> datetime | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise TypeError(f"Expected ISO timestamp string, got {type(value).__name__}")
    parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _strict_json_equal(left: Any, right: Any) -> bool:
    if type(left) is not type(right):
        return False
    if isinstance(left, dict):
        if set(left.keys()) != set(right.keys()):
            return False
        return all(_strict_json_equal(left[k], right[k]) for k in left)
    if isinstance(left, list):
        if len(left) != len(right):
            return False
        return all(_strict_json_equal(a, b) for a, b in zip(left, right))
    return left == right


def _decode_json_cell(value: Any) -> Any:
    if isinstance(value, str):
        return json.loads(value)
    return value


class SnapshotMismatchError(AssertionError):
    """Raised when reopened SQLite does not match the source snapshot."""


def _table_business_key(table: str, row: dict[str, Any]) -> tuple[Any, ...]:
    if table == "health_records":
        return (row.get("source"), row.get("key"), row.get("source_record_id"))
    if table == "heart_rate_samples":
        instant = _parse_iso_instant(row.get("measured_at"))
        return (row.get("source"), instant.isoformat() if instant else None)
    raise ValueError(f"Unsupported table for comparison: {table}")


def _table_business_fields(table: str) -> tuple[str, ...]:
    if table == "health_records":
        return HEALTH_RECORDS_BUSINESS_FIELDS
    if table == "heart_rate_samples":
        return HEART_RATE_BUSINESS_FIELDS
    raise ValueError(f"Unsupported table for comparison: {table}")


def assert_sqlite_matches_snapshot(
    sqlite_path: Path,
    snapshot: dict[str, list[dict[str, Any]]],
) -> None:
    """Compare source snapshot against a freshly reopened SQLite database.

    Reports table name, business key, and field name on mismatch while
    strictly omitting sensitive health values from error messages.
    """
    conn = sqlite3.connect(str(sqlite_path))
    conn.row_factory = sqlite3.Row
    try:
        for table, expected_rows in snapshot.items():
            cursor = conn.execute(f'SELECT * FROM "{table}"')
            actual_rows = [dict(r) for r in cursor.fetchall()]

            expected_by_key = {
                _table_business_key(table, row): row for row in expected_rows
            }
            actual_by_key = {
                _table_business_key(table, row): row for row in actual_rows
            }

            missing_keys = sorted(
                set(expected_by_key) - set(actual_by_key), key=repr
            )
            extra_keys = sorted(
                set(actual_by_key) - set(expected_by_key), key=repr
            )

            issues: list[str] = []
            if missing_keys:
                issues.append(f"table={table} missing_keys={missing_keys!r}")
            if extra_keys:
                issues.append(f"table={table} extra_keys={extra_keys!r}")
            if len(actual_rows) != len(expected_rows) and not issues:
                issues.append(
                    f"table={table} count_mismatch expected={len(expected_rows)} actual={len(actual_rows)}"
                )

            fields = _table_business_fields(table)
            for key in sorted(set(expected_by_key) & set(actual_by_key), key=repr):
                exp_row = expected_by_key[key]
                act_row = actual_by_key[key]
                differing_fields: list[str] = []
                for col in fields:
                    if col in EXCLUDED_AUDIT_FIELDS:
                        continue
                    exp_val = exp_row.get(col)
                    act_val = act_row.get(col)
                    if col in TIMESTAMP_FIELDS:
                        equal = _parse_iso_instant(exp_val) == _parse_iso_instant(act_val)
                    elif col in JSON_FIELDS:
                        equal = _strict_json_equal(
                            _decode_json_cell(exp_val),
                            _decode_json_cell(act_val),
                        )
                    else:
                        equal = type(exp_val) is type(act_val) and exp_val == act_val
                    if not equal:
                        differing_fields.append(col)
                if differing_fields:
                    # Deliberately omit expected/actual field values to avoid leaking health data.
                    issues.append(
                        f"table={table} key={key!r} mismatched_fields={differing_fields!r}"
                    )

            if issues:
                raise SnapshotMismatchError("; ".join(issues))
    finally:
        conn.close()


def _normalize_query_record(metric: str, row: dict[str, Any]) -> dict[str, Any]:
    table = "heart_rate_samples" if metric == "heart_rate" else "health_records"
    normalized: dict[str, Any] = {}
    for col in _table_business_fields(table):
        val = row.get(col)
        if col in TIMESTAMP_FIELDS:
            instant = _parse_iso_instant(val)
            normalized[col] = instant.isoformat() if instant else None
        elif col in JSON_FIELDS:
            normalized[col] = _decode_json_cell(val)
        else:
            normalized[col] = val
    return normalized


def assert_query_results_match(
    metric: str,
    local_result: dict[str, Any],
    legacy_result: dict[str, Any],
) -> None:
    assert local_result["metric"] == legacy_result["metric"] == metric
    assert local_result["count"] == legacy_result["count"]
    local_records = [
        _normalize_query_record(metric, r) for r in local_result["records"]
    ]
    legacy_records = [
        _normalize_query_record(metric, r) for r in legacy_result["records"]
    ]
    assert len(local_records) == len(legacy_records)
    for idx, (loc, leg) in enumerate(zip(local_records, legacy_records)):
        assert _strict_json_equal(loc, leg), (
            f"Query record mismatch at index {idx} for metric={metric}"
        )


def _generate_rsa_key() -> tuple[rsa.RSAPrivateKey, str]:
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = private_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode("ascii")
    return private_key, pem


def _rsa_jwks(private_key: rsa.RSAPrivateKey, *, kid: str) -> dict[str, Any]:
    jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(private_key.public_key()))
    jwk["kid"] = kid
    jwk["use"] = "sig"
    jwk["alg"] = "RS256"
    return {"keys": [jwk]}


def _sign_jwt(
    private_key: rsa.RSAPrivateKey,
    *,
    kid: str,
    issuer: str,
    audience: str,
    subject: str,
    scope: str,
    now_ts: float,
    ttl_seconds: int = 3600,
    client_id: str = LOCAL_CLIENT_ID,
) -> str:
    iat = int(now_ts)
    return jwt.encode(
        {
            "sub": subject,
            "iss": issuer,
            "aud": audience,
            "iat": iat,
            "nbf": iat,
            "exp": iat + ttl_seconds,
            "scope": scope,
            "client_id": client_id,
        },
        private_key,
        algorithm="RS256",
        headers={"kid": kid},
    )


@dataclass
class MockSupabaseServer:
    tables: dict[str, list[dict[str, Any]]]
    legacy_private_key: rsa.RSAPrivateKey
    rest_open: bool = True
    jwks_open: bool = True
    fail_on_page: dict[tuple[str, int], int] = field(default_factory=dict)
    rest_read_requests: list[httpx.Request] = field(default_factory=list)
    write_requests: list[httpx.Request] = field(default_factory=list)
    jwks_requests: list[httpx.Request] = field(default_factory=list)
    table_page_requests: dict[str, int] = field(default_factory=dict)

    def close(self) -> None:
        self.rest_open = False
        self.jwks_open = False

    def open_legacy(self, tables: dict[str, list[dict[str, Any]]] | None = None) -> None:
        if tables is not None:
            self.tables = tables
        self.rest_open = True
        self.jwks_open = True

    def reset_counters(self) -> None:
        self.rest_read_requests.clear()
        self.write_requests.clear()
        self.jwks_requests.clear()
        self.table_page_requests.clear()

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        origin = f"{request.url.scheme}://{request.url.netloc.decode('ascii')}"
        if origin != MOCK_SUPABASE_ORIGIN:
            raise OutboundNetworkBlockedError(
                f"Blocked unmatched outbound HTTP request: {request.method} {request.url}"
            )

        path = request.url.path
        if path == "/auth/v1/.well-known/jwks.json":
            if not self.jwks_open:
                raise OutboundNetworkBlockedError(
                    f"Blocked request to closed mock JWKS endpoint: {request.url}"
                )
            self.jwks_requests.append(request)
            return httpx.Response(
                200,
                json=_rsa_jwks(self.legacy_private_key, kid=MOCK_LEGACY_KID),
                request=request,
            )

        if path.startswith("/rest/v1/"):
            if not self.rest_open:
                raise OutboundNetworkBlockedError(
                    f"Blocked request to closed mock Supabase REST endpoint: {request.url}"
                )
            if request.method.upper() != "GET":
                self.write_requests.append(request)
                return httpx.Response(
                    405,
                    json={"message": "Read-only mock source rejects write requests"},
                    request=request,
                )

            table = path.removeprefix("/rest/v1/")
            if table not in self.tables:
                return httpx.Response(
                    404,
                    json={"message": f"Unknown table: {table}"},
                    request=request,
                )

            self.rest_read_requests.append(request)
            params = request.url.params

            # Determine pagination offset/limit (supports both query params and Range header)
            limit: int | None = None
            offset = 0
            if "limit" in params:
                limit = int(params["limit"])
            if "offset" in params:
                offset = int(params["offset"])
            range_header = request.headers.get("range")
            if range_header and "-" in range_header and limit is None:
                start_s, end_s = range_header.split("-", 1)
                offset = int(start_s)
                limit = int(end_s) - offset + 1

            page_index = (offset // limit) if (limit and limit > 0) else 0
            self.table_page_requests[table] = self.table_page_requests.get(table, 0) + 1

            fault_status = self.fail_on_page.get((table, page_index))
            if fault_status is not None:
                return httpx.Response(
                    fault_status,
                    json={"message": "Simulated upstream transient error"},
                    request=request,
                )

            rows = [dict(row) for row in self.tables[table]]

            # Apply PostgREST filters (source, key, measured_at gte/lte)
            source_filter = params.get("source")
            if source_filter and source_filter.startswith("eq."):
                expected_source = source_filter[3:]
                rows = [r for r in rows if r.get("source") == expected_source]

            key_filter = params.get("key")
            if key_filter and key_filter.startswith("eq."):
                expected_key = key_filter[3:]
                rows = [r for r in rows if r.get("key") == expected_key]

            for expr in params.get_list("measured_at"):
                if expr.startswith("gte."):
                    bound = _parse_iso_instant(expr[4:])
                    rows = [
                        r
                        for r in rows
                        if (inst := _parse_iso_instant(r.get("measured_at"))) is not None
                        and bound is not None
                        and inst >= bound
                    ]
                elif expr.startswith("lte."):
                    bound = _parse_iso_instant(expr[4:])
                    rows = [
                        r
                        for r in rows
                        if (inst := _parse_iso_instant(r.get("measured_at"))) is not None
                        and bound is not None
                        and inst <= bound
                    ]

            order_param = params.get("order") or ""
            if order_param:
                first_clause = order_param.split(",")[0]
                col_name, _, direction = first_clause.partition(".")
                reverse = direction.lower() == "desc"

                def _sort_key(row: dict[str, Any]) -> Any:
                    val = row.get(col_name)
                    if col_name in TIMESTAMP_FIELDS and val is not None:
                        return _parse_iso_instant(val)
                    return "" if val is None else val

                rows.sort(key=_sort_key, reverse=reverse)

            total = len(rows)
            sliced = rows[offset : offset + limit] if limit is not None else rows[offset:]
            end_idx = offset + len(sliced) - 1 if sliced else offset
            headers = {"Content-Range": f"{offset}-{end_idx}/{total}"}
            return httpx.Response(200, json=sliced, headers=headers, request=request)

        raise OutboundNetworkBlockedError(
            f"Blocked unmatched path on mock origin: {request.method} {request.url}"
        )

    def as_sync_transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handle_request)

    def as_async_transport(self) -> httpx.MockTransport:
        async def _async_handler(request: httpx.Request) -> httpx.Response:
            return self.handle_request(request)

        return httpx.MockTransport(_async_handler)


# ---------------------------------------------------------------------------
# Test harness context & pytest fixture
# ---------------------------------------------------------------------------


@dataclass
class AcceptanceHarness:
    tmp_path: Path
    work_dir: Path
    sqlite_path: Path
    clock: FrozenClock
    mock_supabase: MockSupabaseServer
    local_private_key: rsa.RSAPrivateKey
    local_private_key_pem: str
    legacy_private_key: rsa.RSAPrivateKey
    monkeypatch: pytest.MonkeyPatch

    def clear_all_app_env(self) -> None:
        for key in list(os.environ):
            if any(key.startswith(prefix) for prefix in ENV_PREFIXES_TO_CLEAR):
                self.monkeypatch.delenv(key, raising=False)

    def configure_local_env(
        self,
        *,
        include_signing_key: bool = True,
        allowed_subject: str = "alice",
        required_scopes: str = "openid",
        sqlite_path: Path | None = None,
    ) -> None:
        self.clear_all_app_env()
        self.monkeypatch.setenv("MCP_SQLITE_PATH", str(sqlite_path or self.sqlite_path))
        self.monkeypatch.setenv("MCP_PUBLIC_URL", LOCAL_PUBLIC_URL)
        self.monkeypatch.setenv("MCP_LOCAL_OAUTH_ISSUER_URL", LOCAL_ISSUER_URL)
        self.monkeypatch.setenv("MCP_ALLOWED_SUBJECT", allowed_subject)
        self.monkeypatch.setenv("MCP_REQUIRED_SCOPES", required_scopes)
        self.monkeypatch.setenv(
            "MCP_LOCAL_OAUTH_CLIENTS_JSON",
            json.dumps(
                [
                    {
                        "client_id": LOCAL_CLIENT_ID,
                        "redirect_uris": [LOCAL_REDIRECT_URI],
                        "scopes": ["openid"],
                    }
                ]
            ),
        )
        if include_signing_key:
            self.monkeypatch.setenv(
                "MCP_LOCAL_OAUTH_SIGNING_KEY", self.local_private_key_pem
            )

    def configure_legacy_env(
        self,
        *,
        include_issuer: bool = True,
        allowed_subject: str = "alice",
        required_scopes: str = "openid",
    ) -> None:
        self.clear_all_app_env()
        self.monkeypatch.setenv("MCP_PUBLIC_URL", LOCAL_PUBLIC_URL)
        if include_issuer:
            self.monkeypatch.setenv("SUPABASE_AUTH_ISSUER_URL", MOCK_LEGACY_ISSUER)
        self.monkeypatch.setenv("SUPABASE_AUTH_JWKS_URL", MOCK_LEGACY_JWKS_URL)
        self.monkeypatch.setenv("MCP_ALLOWED_SUBJECT", allowed_subject)
        self.monkeypatch.setenv("MCP_REQUIRED_SCOPES", required_scopes)
        self.monkeypatch.setenv("SUPABASE_PROJECT_URL", MOCK_SUPABASE_ORIGIN)
        self.monkeypatch.setenv("SUPABASE_PUBLISHABLE_KEY", MOCK_LEGACY_PUBLISHABLE_KEY)
        self.monkeypatch.setenv("SUPABASE_URL", MOCK_SUPABASE_ORIGIN)
        self.monkeypatch.setenv(
            "SUPABASE_SERVICE_ROLE_KEY", MOCK_LEGACY_SERVICE_ROLE_KEY
        )

    def sign_local_token(
        self,
        *,
        subject: str = "alice",
        issuer: str = LOCAL_ISSUER_URL,
        audience: str = LOCAL_PUBLIC_URL,
        scope: str = "openid",
        ttl_seconds: int = 3600,
        private_key: rsa.RSAPrivateKey | None = None,
        kid: str = LOCAL_KID,
    ) -> str:
        return _sign_jwt(
            private_key or self.local_private_key,
            kid=kid,
            issuer=issuer,
            audience=audience,
            subject=subject,
            scope=scope,
            now_ts=self.clock.timestamp(),
            ttl_seconds=ttl_seconds,
        )

    def sign_legacy_token(
        self,
        *,
        subject: str = "alice",
        scope: str = "openid",
        ttl_seconds: int = 3600,
    ) -> str:
        return _sign_jwt(
            self.legacy_private_key,
            kid=MOCK_LEGACY_KID,
            issuer=MOCK_LEGACY_ISSUER,
            audience="authenticated",
            subject=subject,
            scope=scope,
            now_ts=self.clock.timestamp(),
            ttl_seconds=ttl_seconds,
        )


@pytest.fixture(scope="module")
def ephemeral_rsa_keys() -> tuple[rsa.RSAPrivateKey, str, rsa.RSAPrivateKey]:
    local_private_key, local_private_key_pem = _generate_rsa_key()
    legacy_private_key, _ = _generate_rsa_key()
    return local_private_key, local_private_key_pem, legacy_private_key


@pytest.fixture
def harness(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    ephemeral_rsa_keys: tuple[rsa.RSAPrivateKey, str, rsa.RSAPrivateKey],
) -> AcceptanceHarness:
    work_dir = tmp_path / "workdir"
    work_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.chdir(work_dir)

    # Disable real dotenv loading everywhere
    monkeypatch.setattr(dotenv, "load_dotenv", lambda *args, **kwargs: False)
    monkeypatch.setattr(mhl_config, "load_dotenv", lambda *args, **kwargs: False)
    monkeypatch.setattr(mhl_mcp_config, "load_dotenv", lambda *args, **kwargs: False)

    # Clear all potentially conflicting environment variables
    for key in list(os.environ):
        if any(key.startswith(prefix) for prefix in ENV_PREFIXES_TO_CLEAR):
            monkeypatch.delenv(key, raising=False)

    # Freeze test clock for OAuth/JWT verification & issuance
    clock = FrozenClock(FIXED_CLOCK_START)
    clock_time_proxy = _ClockTimeProxy(clock)
    monkeypatch.setattr(mcp_token_handler, "time", clock_time_proxy)
    monkeypatch.setattr(mcp_bearer_auth, "time", clock_time_proxy)
    monkeypatch.setattr(jwt.api_jwt, "datetime", _make_frozen_datetime_cls(clock))

    local_private_key, local_private_key_pem, legacy_private_key = ephemeral_rsa_keys

    mock_supabase = MockSupabaseServer(
        tables=make_standard_snapshot(),
        legacy_private_key=legacy_private_key,
    )

    # Route all outbound HTTPX calls strictly through our mock router; reject all others.
    def _blocked_sync_handle(self: Any, request: httpx.Request) -> httpx.Response:
        return mock_supabase.handle_request(request)

    async def _blocked_async_handle(self: Any, request: httpx.Request) -> httpx.Response:
        return mock_supabase.handle_request(request)

    def _blocked_socket_connect(*args: Any, **kwargs: Any) -> Any:
        raise OutboundNetworkBlockedError(
            f"Blocked direct outbound socket connection: args={args!r}"
        )

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", _blocked_sync_handle)
    monkeypatch.setattr(
        httpx.AsyncHTTPTransport, "handle_async_request", _blocked_async_handle
    )
    monkeypatch.setattr(socket, "create_connection", _blocked_socket_connect)

    return AcceptanceHarness(
        tmp_path=tmp_path,
        work_dir=work_dir,
        sqlite_path=tmp_path / "migrated.sqlite3",
        clock=clock,
        mock_supabase=mock_supabase,
        local_private_key=local_private_key,
        local_private_key_pem=local_private_key_pem,
        legacy_private_key=legacy_private_key,
        monkeypatch=monkeypatch,
    )


# ---------------------------------------------------------------------------
# In-process ASGI, OAuth PKCE S256, and MCP JSON-RPC helpers
# ---------------------------------------------------------------------------


def _pkce_s256(verifier: str) -> str:
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")


@asynccontextmanager
async def _open_asgi_client(app: Any, *, base_url: str = LOCAL_ORIGIN):
    inner = getattr(app, "app", app)
    router = getattr(inner, "router", None)
    if router is not None and hasattr(router, "lifespan_context"):
        async with router.lifespan_context(inner):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url=base_url,
            ) as client:
                yield client
    else:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url=base_url,
        ) as client:
            yield client


async def _request_auth_code(
    client: httpx.AsyncClient,
    *,
    code_verifier: str,
    scope: str = "openid",
    state: str = "acceptance-state-1",
    resource: str = LOCAL_PUBLIC_URL,
) -> str:
    response = await client.get(
        "/authorize",
        params={
            "response_type": "code",
            "client_id": LOCAL_CLIENT_ID,
            "redirect_uri": LOCAL_REDIRECT_URI,
            "code_challenge": _pkce_s256(code_verifier),
            "code_challenge_method": "S256",
            "scope": scope,
            "state": state,
            "resource": resource,
        },
        follow_redirects=False,
    )
    assert response.status_code in (302, 303), (
        f"Expected redirect from /authorize, got {response.status_code}: {response.text}"
    )
    location = response.headers["location"]
    parsed = urlsplit(location)
    assert f"{parsed.scheme}://{parsed.netloc}{parsed.path}" == LOCAL_REDIRECT_URI
    query = parse_qs(parsed.query)
    assert query.get("state") == [state]
    assert "code" in query and query["code"][0], f"Missing code in redirect: {location}"
    return query["code"][0]


async def _exchange_auth_code(
    client: httpx.AsyncClient,
    *,
    code: str,
    code_verifier: str,
    resource: str = LOCAL_PUBLIC_URL,
) -> httpx.Response:
    return await client.post(
        "/token",
        data={
            "grant_type": "authorization_code",
            "client_id": LOCAL_CLIENT_ID,
            "redirect_uri": LOCAL_REDIRECT_URI,
            "code": code,
            "code_verifier": code_verifier,
            "resource": resource,
        },
    )


async def _obtain_alice_local_token(
    client: httpx.AsyncClient,
    *,
    code_verifier: str = "alice-pkce-verifier-with-sufficient-entropy-0123456789",
) -> str:
    code = await _request_auth_code(client, code_verifier=code_verifier)
    token_resp = await _exchange_auth_code(
        client, code=code, code_verifier=code_verifier
    )
    assert token_resp.status_code == 200, (
        f"Expected 200 from /token, got {token_resp.status_code}: {token_resp.text}"
    )
    payload = token_resp.json()
    access_token = payload.get("access_token")
    assert isinstance(access_token, str) and access_token
    return access_token


async def _mcp_initialize(
    client: httpx.AsyncClient,
    *,
    token: str,
) -> dict[str, str]:
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/json, text/event-stream",
        "Content-Type": "application/json",
        "MCP-Protocol-Version": "2025-03-26",
    }
    resp = await client.post(
        "/mcp",
        headers=headers,
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-03-26",
                "capabilities": {},
                "clientInfo": {"name": "acceptance-client", "version": "1.0"},
            },
        },
    )
    assert resp.status_code == 200, (
        f"MCP initialize failed with {resp.status_code}: {resp.text}"
    )
    session_headers: dict[str, str] = {
        "Accept": "application/json, text/event-stream",
        "Content-Type": "application/json",
        "MCP-Protocol-Version": "2025-03-26",
    }
    session_id = resp.headers.get("mcp-session-id")
    if session_id:
        session_headers["Mcp-Session-Id"] = session_id
    return session_headers


async def _mcp_call_get_health_data(
    client: httpx.AsyncClient,
    *,
    session_headers: dict[str, str],
    authorization: str | None,
    metric: str = "temperature_characteristic",
    start_at: str = QUERY_WINDOW_START,
    end_at: str = QUERY_WINDOW_END,
    request_id: int = 2,
) -> httpx.Response:
    headers = dict(session_headers)
    if authorization is not None:
        headers["Authorization"] = authorization
    return await client.post(
        "/mcp",
        headers=headers,
        json={
            "jsonrpc": "2.0",
            "id": request_id,
            "method": "tools/call",
            "params": {
                "name": "get_health_data",
                "arguments": {
                    "metric": metric,
                    "start_at": start_at,
                    "end_at": end_at,
                },
            },
        },
    )


def _extract_tool_structured_content(response: httpx.Response) -> dict[str, Any]:
    assert response.status_code == 200, (
        f"Expected 200 from POST /mcp, got {response.status_code}: {response.text}"
    )
    body = response.json()
    assert "result" in body, f"Missing JSON-RPC result: {body}"
    result = body["result"]
    assert result.get("isError") is False, f"Tool returned error: {result}"
    if "structuredContent" in result and isinstance(result["structuredContent"], dict):
        return result["structuredContent"]
    content = result.get("content") or []
    assert content and isinstance(content[0], dict) and "text" in content[0]
    return json.loads(content[0]["text"])


class _SpySQLiteHealthReader:
    """Wraps a real SQLiteHealthReader to assert rejected requests never enter it."""

    def __init__(self, inner: SQLiteHealthReader) -> None:
        self.inner = inner
        self.query_calls: list[dict[str, Any]] = []

    def query(self, metric: str, *, start_at: str, end_at: str, limit: int = 500, offset: int = 0) -> dict[str, Any]:
        self.query_calls.append(
            {"metric": metric, "start_at": start_at, "end_at": end_at, "limit": limit}
        )
        return self.inner.query(
            metric, start_at=start_at, end_at=end_at, limit=limit, offset=offset
        )

    def close(self) -> None:
        self.inner.close()


def _migrate_and_enter_local_mode(harness: AcceptanceHarness) -> None:
    migrate_supabase_to_sqlite(
        supabase_url=MOCK_SUPABASE_ORIGIN,
        service_role_key=MOCK_LEGACY_SERVICE_ROLE_KEY,
        sqlite_path=harness.sqlite_path,
        page_size=1,
    )
    harness.mock_supabase.close()
    harness.mock_supabase.reset_counters()
    harness.configure_local_env()


def _assert_no_health_data_leaked(response: httpx.Response) -> None:
    body = response.text
    for forbidden in ("temperature_characteristic", "36.5", "007", "晨间", "复测"):
        assert forbidden not in body, f"Leaked health data token {forbidden!r} in rejected response"


# ===========================================================================
# Migration & Diff Detection Tests (M01 - M10)
# ===========================================================================


def test_m01_paginated_full_import_matches_source_without_writes(
    harness: AcceptanceHarness,
) -> None:
    """M01: Paginated (1 row/page) full import of A, B and H matches source with zero writes."""
    if os.getenv("MI_HEALTH_LINK_ACCEPTANCE_FORCE_FAIL") == "1":
        pytest.fail("Forced acceptance failure for I01 failure-propagation check")

    snapshot = make_standard_snapshot()
    harness.mock_supabase.tables = snapshot

    result = migrate_supabase_to_sqlite(
        supabase_url=MOCK_SUPABASE_ORIGIN,
        service_role_key=MOCK_LEGACY_SERVICE_ROLE_KEY,
        sqlite_path=harness.sqlite_path,
        page_size=1,
    )

    assert result.table_counts["health_records"] == 2
    assert result.table_counts["heart_rate_samples"] == 1
    assert harness.mock_supabase.write_requests == []
    assert harness.mock_supabase.table_page_requests.get("health_records", 0) >= 2
    assert harness.mock_supabase.table_page_requests.get("heart_rate_samples", 0) >= 1

    # Reopen SQLite from scratch and verify exact table/key/field parity
    assert_sqlite_matches_snapshot(harness.sqlite_path, snapshot)


def test_m02_empty_source_tables_import_to_queryable_zero_row_sqlite(
    harness: AcceptanceHarness,
) -> None:
    """M02: Both source tables empty -> import succeeds and both tables are queryable with 0 rows."""
    empty_snapshot: dict[str, list[dict[str, Any]]] = {
        "health_records": [],
        "heart_rate_samples": [],
    }
    harness.mock_supabase.tables = empty_snapshot

    result = migrate_supabase_to_sqlite(
        supabase_url=MOCK_SUPABASE_ORIGIN,
        service_role_key=MOCK_LEGACY_SERVICE_ROLE_KEY,
        sqlite_path=harness.sqlite_path,
        page_size=1,
    )

    assert result.table_counts["health_records"] == 0
    assert result.table_counts["heart_rate_samples"] == 0
    assert_sqlite_matches_snapshot(harness.sqlite_path, empty_snapshot)

    reader = SQLiteHealthReader(harness.sqlite_path)
    try:
        hr = reader.query("heart_rate", start_at=QUERY_WINDOW_START, end_at=QUERY_WINDOW_END)
        temp = reader.query(
            "temperature_characteristic",
            start_at=QUERY_WINDOW_START,
            end_at=QUERY_WINDOW_END,
        )
        assert hr["count"] == 0 and hr["records"] == []
        assert temp["count"] == 0 and temp["records"] == []
    finally:
        reader.close()


def test_m03_idempotent_double_import_preserves_rows_and_content(
    harness: AcceptanceHarness,
) -> None:
    """M03: Importing the identical snapshot twice into the same SQLite is idempotent."""
    snapshot = make_standard_snapshot()
    harness.mock_supabase.tables = snapshot

    first = migrate_supabase_to_sqlite(
        supabase_url=MOCK_SUPABASE_ORIGIN,
        service_role_key=MOCK_LEGACY_SERVICE_ROLE_KEY,
        sqlite_path=harness.sqlite_path,
        page_size=1,
    )
    second = migrate_supabase_to_sqlite(
        supabase_url=MOCK_SUPABASE_ORIGIN,
        service_role_key=MOCK_LEGACY_SERVICE_ROLE_KEY,
        sqlite_path=harness.sqlite_path,
        page_size=1,
    )

    assert first.table_counts == {"health_records": 2, "heart_rate_samples": 1}
    assert second.table_counts == {"health_records": 2, "heart_rate_samples": 1}
    assert harness.mock_supabase.write_requests == []
    assert_sqlite_matches_snapshot(harness.sqlite_path, snapshot)


def test_m04_same_batch_different_key_same_source_record_id_no_overwrite(
    harness: AcceptanceHarness,
) -> None:
    """M04: Batch with A and another valid generic record differing only in key keeps both."""
    record_a = make_record_a()
    record_a_other_key = dict(record_a)
    record_a_other_key["id"] = 103
    record_a_other_key["key"] = "stress"
    record_a_other_key["value"] = {"stress": 25}

    snapshot = {
        "health_records": [record_a, record_a_other_key],
        "heart_rate_samples": [],
    }
    harness.mock_supabase.tables = snapshot

    result = migrate_supabase_to_sqlite(
        supabase_url=MOCK_SUPABASE_ORIGIN,
        service_role_key=MOCK_LEGACY_SERVICE_ROLE_KEY,
        sqlite_path=harness.sqlite_path,
        page_size=10,
    )

    assert result.table_counts["health_records"] == 2
    assert_sqlite_matches_snapshot(harness.sqlite_path, snapshot)


def test_m05_missing_source_record_id_fails_atomically_preserving_existing_a(
    harness: AcceptanceHarness,
) -> None:
    """M05: With A already stored, a batch containing B and a row missing source_record_id fails atomically."""
    initial_snapshot = {
        "health_records": [make_record_a()],
        "heart_rate_samples": [],
    }
    harness.mock_supabase.tables = initial_snapshot
    migrate_supabase_to_sqlite(
        supabase_url=MOCK_SUPABASE_ORIGIN,
        service_role_key=MOCK_LEGACY_SERVICE_ROLE_KEY,
        sqlite_path=harness.sqlite_path,
        page_size=10,
    )

    bad_row = make_record_b()
    bad_row["id"] = 199
    bad_row["source_record_id"] = None
    harness.mock_supabase.tables = {
        "health_records": [make_record_b(), bad_row],
        "heart_rate_samples": [],
    }

    with pytest.raises(SQLiteMigrationError) as exc_info:
        migrate_supabase_to_sqlite(
            supabase_url=MOCK_SUPABASE_ORIGIN,
            service_role_key=MOCK_LEGACY_SERVICE_ROLE_KEY,
            sqlite_path=harness.sqlite_path,
            page_size=10,
        )

    err = exc_info.value
    err_text = str(err)
    assert "health_records" in err_text or err.table == "health_records"
    assert "source_record_id" in err_text or err.field == "source_record_id"
    assert MOCK_LEGACY_SERVICE_ROLE_KEY not in err_text

    # Original A must remain untouched and B must not have been committed
    assert_sqlite_matches_snapshot(harness.sqlite_path, initial_snapshot)


def test_m06_source_read_503_on_second_page_fails_without_partial_publish(
    harness: AcceptanceHarness,
) -> None:
    """M06: Page 1 succeeds and page 2 persistently returns 503 -> fails marking read stage, no partial data."""
    harness.mock_supabase.tables = make_standard_snapshot()
    harness.mock_supabase.fail_on_page = {("health_records", 1): 503}

    with pytest.raises(SQLiteMigrationError) as exc_info:
        migrate_supabase_to_sqlite(
            supabase_url=MOCK_SUPABASE_ORIGIN,
            service_role_key=MOCK_LEGACY_SERVICE_ROLE_KEY,
            sqlite_path=harness.sqlite_path,
            page_size=1,
        )

    err = exc_info.value
    err_text = str(err).lower()
    assert (
        (err.stage is not None and "read" in err.stage.lower())
        or "read" in err_text
        or "source" in err_text
    )
    assert MOCK_LEGACY_SERVICE_ROLE_KEY not in str(err)

    # Ensure half-imported data is NOT published in the target SQLite file
    if harness.sqlite_path.exists():
        conn = sqlite3.connect(str(harness.sqlite_path))
        try:
            tables = {
                row[0]
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()
            }
            if "health_records" in tables:
                count = conn.execute("SELECT COUNT(*) FROM health_records").fetchone()[0]
                assert count == 0, f"Partial rows published on 503 failure: {count}"
        finally:
            conn.close()


def test_m07_sqlite_path_pointing_to_directory_reports_open_failure(
    harness: AcceptanceHarness,
) -> None:
    """M07: Target SQLite path pointing to an existing directory reports open failure cleanly."""
    dir_target = harness.tmp_path / "db_is_a_directory"
    dir_target.mkdir()

    before_workdir_entries = set(harness.work_dir.iterdir())
    before_dir_entries = set(dir_target.iterdir())

    with pytest.raises(SQLiteMigrationError) as exc_info:
        migrate_supabase_to_sqlite(
            supabase_url=MOCK_SUPABASE_ORIGIN,
            service_role_key=MOCK_LEGACY_SERVICE_ROLE_KEY,
            sqlite_path=dir_target,
            page_size=1,
        )

    err_text = str(exc_info.value).lower()
    assert any(word in err_text for word in ("open", "directory", "path", "sqlite"))
    assert MOCK_LEGACY_SERVICE_ROLE_KEY not in str(exc_info.value)
    assert set(harness.work_dir.iterdir()) == before_workdir_entries
    assert set(dir_target.iterdir()) == before_dir_entries


def test_m08_diff_check_detects_value_tampering_without_leaking_health_values(
    harness: AcceptanceHarness,
) -> None:
    """M08: Mutating B's value from 36.5 to 36.6 fails diff check with table/key/field and no health values."""
    snapshot = make_standard_snapshot()
    harness.mock_supabase.tables = snapshot
    migrate_supabase_to_sqlite(
        supabase_url=MOCK_SUPABASE_ORIGIN,
        service_role_key=MOCK_LEGACY_SERVICE_ROLE_KEY,
        sqlite_path=harness.sqlite_path,
        page_size=1,
    )

    conn = sqlite3.connect(str(harness.sqlite_path))
    try:
        conn.execute(
            "UPDATE health_records SET value = ? WHERE source_record_id = 'b'",
            (json.dumps({"v": 36.6}),),
        )
        conn.commit()
    finally:
        conn.close()

    with pytest.raises(SnapshotMismatchError) as exc_info:
        assert_sqlite_matches_snapshot(harness.sqlite_path, snapshot)

    message = str(exc_info.value)
    assert "health_records" in message
    assert "'b'" in message or "b" in message
    assert "value" in message
    assert "36.5" not in message
    assert "36.6" not in message


def test_m09_diff_check_detects_missing_record_a(harness: AcceptanceHarness) -> None:
    """M09: Deleting A in temp SQLite fails diff check reporting missing key a."""
    snapshot = make_standard_snapshot()
    harness.mock_supabase.tables = snapshot
    migrate_supabase_to_sqlite(
        supabase_url=MOCK_SUPABASE_ORIGIN,
        service_role_key=MOCK_LEGACY_SERVICE_ROLE_KEY,
        sqlite_path=harness.sqlite_path,
        page_size=1,
    )

    conn = sqlite3.connect(str(harness.sqlite_path))
    try:
        conn.execute("DELETE FROM health_records WHERE source_record_id = 'a'")
        conn.commit()
    finally:
        conn.close()

    with pytest.raises(SnapshotMismatchError) as exc_info:
        assert_sqlite_matches_snapshot(harness.sqlite_path, snapshot)

    message = str(exc_info.value)
    assert "health_records" in message
    assert "missing_keys" in message
    assert "'a'" in message


def test_m10_diff_check_detects_extra_record_c(harness: AcceptanceHarness) -> None:
    """M10: Inserting extra key c in temp SQLite fails diff check reporting extra key c."""
    snapshot = make_standard_snapshot()
    harness.mock_supabase.tables = snapshot
    migrate_supabase_to_sqlite(
        supabase_url=MOCK_SUPABASE_ORIGIN,
        service_role_key=MOCK_LEGACY_SERVICE_ROLE_KEY,
        sqlite_path=harness.sqlite_path,
        page_size=1,
    )

    conn = sqlite3.connect(str(harness.sqlite_path))
    try:
        conn.execute(
            """
            INSERT INTO health_records (
                source, key, source_record_id, measured_at,
                source_updated_at, sid, zone_name, zone_offset, value, metrics
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                "xiaomi",
                "temperature_characteristic",
                "c",
                "2026-01-01T02:00:00Z",
                None,
                None,
                "Asia/Shanghai",
                28800,
                json.dumps({"v": 37.0}),
                json.dumps({}),
            ),
        )
        conn.commit()
    finally:
        conn.close()

    with pytest.raises(SnapshotMismatchError) as exc_info:
        assert_sqlite_matches_snapshot(harness.sqlite_path, snapshot)

    message = str(exc_info.value)
    assert "health_records" in message
    assert "extra_keys" in message
    assert "'c'" in message


# ===========================================================================
# Supabase-Free Local App & Self-Hosted OAuth Tests (L01 - L05)
# ===========================================================================


def test_l01_local_cold_start_health_ok_with_zero_supabase_requests(
    harness: AcceptanceHarness,
) -> None:
    """L01: Cold-start local app with Supabase closed/cleared serves GET /health == ok with 0 remote calls."""
    _migrate_and_enter_local_mode(harness)

    async def run() -> None:
        app = create_app_from_env(
            clock=harness.clock.timestamp,
            identity_resolver=lambda _params: "alice",
        )
        async with _open_asgi_client(app) as client:
            resp = await client.get("/health")
            assert resp.status_code == 200
            assert resp.json()["status"] == "ok"

    asyncio.run(run())
    assert harness.mock_supabase.rest_read_requests == []
    assert harness.mock_supabase.jwks_requests == []


def test_l02_local_oauth_pkce_flow_and_get_health_data_matches_legacy(
    harness: AcceptanceHarness,
) -> None:
    """L02: alice completes PKCE S256 OAuth code exchange and queries [00:00Z, 01:00Z] matching legacy."""
    # Capture legacy baseline query before closing mock Supabase
    legacy_reader = NormalizedHealthReader(
        MOCK_SUPABASE_ORIGIN,
        MOCK_LEGACY_SERVICE_ROLE_KEY,
        transport=harness.mock_supabase.as_sync_transport(),
    )
    legacy_baseline = legacy_reader.query(
        "temperature_characteristic",
        start_at=QUERY_WINDOW_START,
        end_at=QUERY_WINDOW_END,
    )
    assert legacy_baseline["count"] == 2

    _migrate_and_enter_local_mode(harness)

    async def run() -> dict[str, Any]:
        app = create_app_from_env(
            clock=harness.clock.timestamp,
            identity_resolver=lambda _params: "alice",
        )
        async with _open_asgi_client(app) as client:
            access_token = await _obtain_alice_local_token(client)
            session_headers = await _mcp_initialize(client, token=access_token)
            call_resp = await _mcp_call_get_health_data(
                client,
                session_headers=session_headers,
                authorization=f"Bearer {access_token}",
                metric="temperature_characteristic",
                start_at=QUERY_WINDOW_START,
                end_at=QUERY_WINDOW_END,
                request_id=42,
            )
            return _extract_tool_structured_content(call_resp)

    local_result = asyncio.run(run())

    assert local_result["count"] == 2
    assert [r["source_record_id"] for r in local_result["records"]] == ["a", "b"]
    assert_query_results_match(
        "temperature_characteristic", local_result, legacy_baseline
    )
    assert harness.mock_supabase.rest_read_requests == []
    assert harness.mock_supabase.jwks_requests == []


def test_l03_local_restart_reauthorize_and_query_heart_rate_without_remote(
    harness: AcceptanceHarness,
) -> None:
    """L03: After restarting local app, re-authorize and query heart_rate -> only H (bpm=72), no remote calls."""
    _migrate_and_enter_local_mode(harness)

    async def run() -> dict[str, Any]:
        # First instance: start, verify healthy, then tear down (simulate restart)
        app1 = create_app_from_env(
            clock=harness.clock.timestamp,
            identity_resolver=lambda _params: "alice",
        )
        async with _open_asgi_client(app1) as client1:
            assert (await client1.get("/health")).status_code == 200
        del app1

        # Second fresh instance against the same SQLite DB
        app2 = create_app_from_env(
            clock=harness.clock.timestamp,
            identity_resolver=lambda _params: "alice",
        )
        async with _open_asgi_client(app2) as client2:
            access_token = await _obtain_alice_local_token(
                client2,
                code_verifier="alice-reauth-pkce-verifier-after-restart-9876543210",
            )
            session_headers = await _mcp_initialize(client2, token=access_token)
            call_resp = await _mcp_call_get_health_data(
                client2,
                session_headers=session_headers,
                authorization=f"Bearer {access_token}",
                metric="heart_rate",
                start_at=QUERY_WINDOW_START,
                end_at=QUERY_WINDOW_END,
            )
            return _extract_tool_structured_content(call_resp)

    result = asyncio.run(run())
    assert result["metric"] == "heart_rate"
    assert result["count"] == 1
    assert len(result["records"]) == 1
    assert result["records"][0]["bpm"] == 72
    assert _parse_iso_instant(result["records"][0]["measured_at"]) == _parse_iso_instant(
        "2026-01-01T00:30:00Z"
    )
    assert harness.mock_supabase.rest_read_requests == []
    assert harness.mock_supabase.jwks_requests == []


def test_l04_local_authorized_query_next_day_returns_empty_records(
    harness: AcceptanceHarness,
) -> None:
    """L04: Authorized query for next day same hour succeeds with empty record set."""
    _migrate_and_enter_local_mode(harness)

    async def run() -> dict[str, Any]:
        app = create_app_from_env(
            clock=harness.clock.timestamp,
            identity_resolver=lambda _params: "alice",
        )
        async with _open_asgi_client(app) as client:
            access_token = await _obtain_alice_local_token(client)
            session_headers = await _mcp_initialize(client, token=access_token)
            call_resp = await _mcp_call_get_health_data(
                client,
                session_headers=session_headers,
                authorization=f"Bearer {access_token}",
                metric="temperature_characteristic",
                start_at=NEXT_DAY_WINDOW_START,
                end_at=NEXT_DAY_WINDOW_END,
            )
            return _extract_tool_structured_content(call_resp)

    result = asyncio.run(run())
    assert result["metric"] == "temperature_characteristic"
    assert result["count"] == 0
    assert result["records"] == []


def test_l05_local_missing_signing_key_fails_closed_no_anonymous_read(
    harness: AcceptanceHarness,
) -> None:
    """L05: Local mode missing signing key and any alternative key source fails closed."""
    _migrate_and_enter_local_mode(harness)
    harness.configure_local_env(include_signing_key=False)

    with pytest.raises(LocalOAuthConfigError) as exc_info:
        create_app_from_env(
            clock=harness.clock.timestamp,
            identity_resolver=lambda _params: "alice",
        )

    msg = str(exc_info.value).lower()
    assert any(word in msg for word in ("signing", "key", "oauth"))


# ===========================================================================
# Authorization Rejection & PKCE Security Tests (A01 - A11)
# ===========================================================================


def _run_protected_rejection_case(
    harness: AcceptanceHarness,
    *,
    authorization_builder: Any,
    expected_statuses: tuple[int, ...] = (401,),
    require_bearer_challenge: bool = False,
) -> httpx.Response:
    _migrate_and_enter_local_mode(harness)
    spy_reader = _SpySQLiteHealthReader(SQLiteHealthReader(harness.sqlite_path))

    async def run() -> httpx.Response:
        app = create_app_from_env(
            clock=harness.clock.timestamp,
            identity_resolver=lambda _params: "alice",
            health_reader=spy_reader,
        )
        async with _open_asgi_client(app) as client:
            good_token = await _obtain_alice_local_token(client)
            session_headers = await _mcp_initialize(client, token=good_token)
            auth_header = authorization_builder(good_token)
            return await _mcp_call_get_health_data(
                client,
                session_headers=session_headers,
                authorization=auth_header,
                metric="temperature_characteristic",
                start_at=QUERY_WINDOW_START,
                end_at=QUERY_WINDOW_END,
            )

    try:
        response = asyncio.run(run())
    finally:
        spy_reader.close()

    assert response.status_code in expected_statuses, (
        f"Expected status in {expected_statuses}, got {response.status_code}: {response.text}"
    )
    if require_bearer_challenge:
        www_auth = response.headers.get("www-authenticate", "")
        assert "bearer" in www_auth.lower(), (
            f"Expected Bearer challenge in WWW-Authenticate, got: {www_auth!r}"
        )
    assert spy_reader.query_calls == [], (
        f"Rejected request entered health reader: {spy_reader.query_calls}"
    )
    _assert_no_health_data_leaked(response)
    assert harness.mock_supabase.jwks_requests == []
    assert harness.mock_supabase.rest_read_requests == []
    return response


def test_a01_missing_authorization_header_returns_401_with_bearer_challenge(
    harness: AcceptanceHarness,
) -> None:
    """A01: Missing Authorization header returns HTTP 401 with Bearer WWW-Authenticate challenge."""
    _run_protected_rejection_case(
        harness,
        authorization_builder=lambda _good: None,
        expected_statuses=(401,),
        require_bearer_challenge=True,
    )


def test_a02_invalid_bearer_string_returns_401(harness: AcceptanceHarness) -> None:
    """A02: Garbage Bearer token string returns HTTP 401."""
    _run_protected_rejection_case(
        harness,
        authorization_builder=lambda _good: "Bearer not-a-valid-jwt-token",
        expected_statuses=(401,),
    )


def test_a03_expired_local_access_token_returns_401(harness: AcceptanceHarness) -> None:
    """A03: Expired local access token returns HTTP 401."""

    def _expire_good_token(good_token: str) -> str:
        harness.clock.advance(seconds=3601)
        return f"Bearer {good_token}"

    _run_protected_rejection_case(
        harness,
        authorization_builder=_expire_good_token,
        expected_statuses=(401,),
    )


def test_a04_tampered_local_access_token_returns_401(harness: AcceptanceHarness) -> None:
    """A04: Tampered local access token returns HTTP 401."""

    def _tamper(good_token: str) -> str:
        parts = good_token.split(".")
        assert len(parts) == 3, "Expected JWT access token"
        sig = parts[2]
        flipped_char = "A" if sig[-1] != "A" else "B"
        tampered = f"{parts[0]}.{parts[1]}.{sig[:-1]}{flipped_char}"
        return f"Bearer {tampered}"

    _run_protected_rejection_case(
        harness,
        authorization_builder=_tamper,
        expected_statuses=(401,),
    )


def test_a05_wrong_issuer_token_returns_401(harness: AcceptanceHarness) -> None:
    """A05: Token issued by another issuer returns HTTP 401."""
    other_issuer_token = harness.sign_local_token(
        issuer="https://other-issuer.example.test",
    )
    _run_protected_rejection_case(
        harness,
        authorization_builder=lambda _good: f"Bearer {other_issuer_token}",
        expected_statuses=(401,),
    )


def test_a06_wrong_audience_resource_token_returns_401(
    harness: AcceptanceHarness,
) -> None:
    """A06: Token targeting a different resource/audience returns HTTP 401."""
    other_resource_token = harness.sign_local_token(
        audience="https://other-resource.example.test/mcp",
    )
    _run_protected_rejection_case(
        harness,
        authorization_builder=lambda _good: f"Bearer {other_resource_token}",
        expected_statuses=(401,),
    )


def test_a07_disallowed_subject_bob_rejected(harness: AcceptanceHarness) -> None:
    """A07: Token with subject=bob is rejected with HTTP 401 or 403."""
    bob_token = harness.sign_local_token(subject="bob")
    _run_protected_rejection_case(
        harness,
        authorization_builder=lambda _good: f"Bearer {bob_token}",
        expected_statuses=(401, 403),
    )


def test_a08_missing_openid_scope_rejected(harness: AcceptanceHarness) -> None:
    """A08: Valid subject missing required openid scope is rejected with HTTP 403 or 401."""
    no_openid_token = harness.sign_local_token(subject="alice", scope="profile")
    _run_protected_rejection_case(
        harness,
        authorization_builder=lambda _good: f"Bearer {no_openid_token}",
        expected_statuses=(403, 401),
    )


def test_a09_legacy_valid_token_rejected_in_local_mode_without_jwks_lookup(
    harness: AcceptanceHarness,
) -> None:
    """A09: Valid legacy Supabase token is rejected with 401 in local-only mode with 0 legacy JWKS calls."""
    legacy_token = harness.sign_legacy_token(subject="alice", scope="openid")
    _run_protected_rejection_case(
        harness,
        authorization_builder=lambda _good: f"Bearer {legacy_token}",
        expected_statuses=(401,),
    )
    assert harness.mock_supabase.jwks_requests == []


def test_a10_wrong_pkce_verifier_returns_400_invalid_grant(
    harness: AcceptanceHarness,
) -> None:
    """A10: Exchanging an authorization code with the wrong PKCE verifier returns 400 invalid_grant."""
    _migrate_and_enter_local_mode(harness)

    async def run() -> httpx.Response:
        app = create_app_from_env(
            clock=harness.clock.timestamp,
            identity_resolver=lambda _params: "alice",
        )
        async with _open_asgi_client(app) as client:
            code = await _request_auth_code(
                client,
                code_verifier="good-pkce-verifier-value-for-a10-test-0123456789",
            )
            return await _exchange_auth_code(
                client,
                code=code,
                code_verifier="wrong-pkce-verifier-value-for-a10-test-9876543210",
            )

    resp = asyncio.run(run())
    assert resp.status_code == 400
    payload = resp.json()
    assert payload.get("error") == "invalid_grant"
    assert "access_token" not in payload


def test_a11_reused_authorization_code_returns_400_invalid_grant(
    harness: AcceptanceHarness,
) -> None:
    """A11: Replaying an already-redeemed authorization code returns 400 invalid_grant."""
    _migrate_and_enter_local_mode(harness)

    async def run() -> tuple[httpx.Response, httpx.Response]:
        app = create_app_from_env(
            clock=harness.clock.timestamp,
            identity_resolver=lambda _params: "alice",
        )
        verifier = "single-use-pkce-verifier-for-a11-test-0123456789"
        async with _open_asgi_client(app) as client:
            code = await _request_auth_code(client, code_verifier=verifier)
            first = await _exchange_auth_code(client, code=code, code_verifier=verifier)
            second = await _exchange_auth_code(client, code=code, code_verifier=verifier)
            return first, second

    first_resp, second_resp = asyncio.run(run())
    assert first_resp.status_code == 200
    assert first_resp.json().get("access_token")

    assert second_resp.status_code == 400
    payload = second_resp.json()
    assert payload.get("error") == "invalid_grant"
    assert "access_token" not in payload


# ===========================================================================
# Legacy Rollback & Standalone Runner Tests (R01 - R03, I01)
# ===========================================================================


def test_r01_rollback_to_legacy_supabase_mode_reads_mock_source_and_keeps_sqlite_intact(
    harness: AcceptanceHarness,
) -> None:
    """R01: After local query succeeds, rolling back to legacy Supabase env queries mock source (A only) while SQLite keeps A & B."""
    full_snapshot = make_standard_snapshot()
    harness.mock_supabase.tables = full_snapshot
    _migrate_and_enter_local_mode(harness)

    # Step 1: Verify local mode query succeeds with A & B, then destroy local app instance
    async def run_local() -> dict[str, Any]:
        local_app = create_app_from_env(
            clock=harness.clock.timestamp,
            identity_resolver=lambda _params: "alice",
        )
        async with _open_asgi_client(local_app) as client:
            token = await _obtain_alice_local_token(client)
            session_headers = await _mcp_initialize(client, token=token)
            resp = await _mcp_call_get_health_data(
                client,
                session_headers=session_headers,
                authorization=f"Bearer {token}",
                metric="temperature_characteristic",
            )
            return _extract_tool_structured_content(resp)

    local_result = asyncio.run(run_local())
    assert local_result["count"] == 2

    # Step 2: Remove local config and restore legacy Supabase config with mock source having ONLY A
    harness.mock_supabase.open_legacy(
        tables={
            "health_records": [make_record_a()],
            "heart_rate_samples": [],
        }
    )
    harness.mock_supabase.reset_counters()
    harness.configure_legacy_env(allowed_subject="alice")
    legacy_token = harness.sign_legacy_token(subject="alice", scope="openid")

    async def run_legacy() -> dict[str, Any]:
        legacy_app = create_app_from_env(clock=harness.clock.timestamp)
        async with _open_asgi_client(legacy_app) as client:
            session_headers = await _mcp_initialize(client, token=legacy_token)
            resp = await _mcp_call_get_health_data(
                client,
                session_headers=session_headers,
                authorization=f"Bearer {legacy_token}",
                metric="temperature_characteristic",
            )
            return _extract_tool_structured_content(resp)

    legacy_result = asyncio.run(run_legacy())

    assert len(harness.mock_supabase.jwks_requests) >= 1
    assert len(harness.mock_supabase.rest_read_requests) >= 1
    assert legacy_result["count"] == 1
    assert [r["source_record_id"] for r in legacy_result["records"]] == ["a"]

    # Temp SQLite must remain untouched with both A and B (and H)
    assert_sqlite_matches_snapshot(harness.sqlite_path, full_snapshot)


def test_r02_legacy_missing_supabase_issuer_fails_without_local_or_anonymous_fallback(
    harness: AcceptanceHarness,
) -> None:
    """R02: Legacy mode missing SUPABASE_AUTH_ISSUER_URL fails explicitly without local/anonymous fallback."""
    harness.configure_legacy_env(include_issuer=False)

    with pytest.raises(ValueError) as exc_info:
        create_app_from_env(clock=harness.clock.timestamp)

    assert "SUPABASE_AUTH_ISSUER_URL" in str(exc_info.value)


def test_r03_legacy_invalid_token_returns_401_without_rest_reads(
    harness: AcceptanceHarness,
) -> None:
    """R03: Legacy protected MCP query with an invalid token returns HTTP 401 with 0 Supabase REST reads."""
    harness.mock_supabase.open_legacy(make_standard_snapshot())
    harness.mock_supabase.reset_counters()
    harness.configure_legacy_env(allowed_subject="alice")

    async def run() -> httpx.Response:
        legacy_app = create_app_from_env(clock=harness.clock.timestamp)
        async with _open_asgi_client(legacy_app) as client:
            return await _mcp_call_get_health_data(
                client,
                session_headers={
                    "Accept": "application/json, text/event-stream",
                    "Content-Type": "application/json",
                    "MCP-Protocol-Version": "2025-03-26",
                },
                authorization="Bearer invalid-legacy-token",
                metric="temperature_characteristic",
            )

    response = asyncio.run(run())
    assert response.status_code == 401
    assert harness.mock_supabase.rest_read_requests == []
    _assert_no_health_data_leaked(response)


def test_i01_standalone_suite_runs_twice_cleanly_and_propagates_failure(
    tmp_path: Path,
) -> None:
    """I01: Outer runner executes all 29 business acceptance tests twice cleanly and fails non-zero on assertion failure."""
    assert os.getenv("_MI_HEALTH_LINK_I01_INNER") != "1", "Prevent recursive I01 execution"

    repo_root = Path(__file__).resolve().parents[1]
    suite_file = Path(__file__).resolve()
    clean_home = tmp_path / "home"
    clean_tmp = tmp_path / "subtmp"
    clean_home.mkdir()
    clean_tmp.mkdir()

    clean_env: dict[str, str] = {
        "PATH": os.environ.get("PATH", ""),
        "HOME": str(clean_home),
        "TMPDIR": str(clean_tmp),
        "TEMP": str(clean_tmp),
        "TMP": str(clean_tmp),
        "PYTHONPATH": str(repo_root / "src"),
        "PYTHONDONTWRITEBYTECODE": "1",
        "_MI_HEALTH_LINK_I01_INNER": "1",
    }
    env_before = dict(os.environ)

    def _run_business_suite(run_index: int) -> subprocess.CompletedProcess[str]:
        run_basetemp = clean_tmp / f"pytest-run-{run_index}"
        cmd = [
            sys.executable,
            "-m",
            "pytest",
            "-q",
            "-o",
            "addopts=",
            f"--basetemp={run_basetemp}",
            "-k",
            "not test_i01_",
            str(suite_file),
        ]
        return subprocess.run(
            cmd,
            cwd=str(clean_home),
            env=clean_env,
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )

    run1 = _run_business_suite(1)
    run2 = _run_business_suite(2)

    assert run1.returncode == 0, (
        f"Standalone acceptance run 1 failed (exit={run1.returncode}):\n{run1.stdout}\n{run1.stderr}"
    )
    assert run2.returncode == 0, (
        f"Standalone acceptance run 2 failed (exit={run2.returncode}):\n{run2.stdout}\n{run2.stderr}"
    )

    # Confirm all 29 business examples ran and passed identically in both runs
    m1 = re.search(r"(\d+)\s+passed", run1.stdout)
    m2 = re.search(r"(\d+)\s+passed", run2.stdout)
    assert m1 is not None and int(m1.group(1)) == 29, f"Unexpected run 1 summary: {run1.stdout}"
    assert m2 is not None and int(m2.group(1)) == 29, f"Unexpected run 2 summary: {run2.stdout}"

    # Verify zero leftover sqlite files in clean working dir or repo root and unchanged env
    assert list(clean_home.rglob("*.sqlite*")) == []
    assert list(clean_home.rglob("*.db")) == []
    assert dict(os.environ) == env_before

    # Verify runner returns non-zero when any assertion fails
    failing_env = {**clean_env, "MI_HEALTH_LINK_ACCEPTANCE_FORCE_FAIL": "1"}
    fail_run = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-q",
            "-o",
            "addopts=",
            f"--basetemp={clean_tmp / 'pytest-run-fail'}",
            "-k",
            "test_m01_",
            str(suite_file),
        ],
        cwd=str(clean_home),
        env=failing_env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert fail_run.returncode != 0, (
        f"Expected non-zero exit code on forced assertion failure:\n{fail_run.stdout}"
    )
