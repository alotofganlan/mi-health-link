"""Regression coverage for the exact numbers on the PostgREST wire."""

from decimal import Decimal

import httpx

from mi_health_link.migrate_postgres import (
    _compare_rows,
    migrate_supabase_to_postgres,
    verify_migration,
)
from mi_health_link.postgres_schema import connect_postgres
from test_postgres_migration_acceptance import ephemeral_pg_cluster


def test_adjacent_large_json_integers_are_distinct():
    assert _compare_rows(
        "health_records",
        [{"value": {"v": 9007199254740992}}],
        [{"value": {"v": 9007199254740993}}],
    ) == [{"kind": "field_mismatch", "row_index": 0, "column": "value"}]


def test_exact_numeric_and_jsonb_round_trip(ephemeral_pg_cluster):
    # Construct raw responses so the fixture itself never rounds a JSON number.
    common = ('"id":1,"source":"xiaomi","source_record_id":"p",'
              '"measured_at":"2026-01-01T00:00:00Z"')
    fields = {
        "health_records": '"key":"temperature_characteristic",'
                          '"value":{"v":0.1234567890123456789,"ids":[9007199254740992]}',
        "body_measurements": '"weight_kg":60.1234567890123456789',
    }

    def source(request):
        assert request.method == "GET"
        table = request.url.path.rsplit("/", 1)[-1]
        return httpx.Response(
            200, content="[{" + common + "," + fields[table] + "}]",
            headers={"Content-Range": "0-0/1"},
        )

    dsn = ephemeral_pg_cluster["dsn"]
    options = dict(
        source_url="https://source.invalid", source_key="mock", target_dsn=dsn,
        tables=list(fields), transport=httpx.MockTransport(source),
    )
    migrate_supabase_to_postgres(**options, init_schema=False)
    with connect_postgres(dsn) as conn:
        row = conn.execute(
            "SELECT value->>'v' AS v, jsonb_typeof(value->'v') AS kind, "
            "value #>> '{ids,0}' AS n FROM health_records"
        ).fetchone()
        assert row == {"v": "0.1234567890123456789", "kind": "number", "n": "9007199254740992"}
        assert conn.execute("SELECT weight_kg FROM body_measurements").fetchone()[
            "weight_kg"
        ] == Decimal("60.1234567890123456789")
    assert verify_migration(**options)["ok"]

    for path, changed in (("{ids,0}", "9007199254740993"), ("{v}", "0.1234567890123456788")):
        migrate_supabase_to_postgres(**options, init_schema=False)
        with connect_postgres(dsn) as conn:
            conn.execute(
                "UPDATE health_records SET value = jsonb_set(value, %s::text[], %s::jsonb)",
                (path, changed),
            )
            conn.execute("UPDATE body_measurements SET weight_kg = 60.1234567890123456788")
        report = verify_migration(**options)
        assert not report["ok"]
        for table, column in (("health_records", "value"), ("body_measurements", "weight_kg")):
            assert [m["column"] for m in report["tables"][table]["mismatches"]] == [column, column]
