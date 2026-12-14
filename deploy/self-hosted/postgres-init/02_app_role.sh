#!/bin/sh
set -eu

# Create a dedicated least-privilege application role (never use the postgres
# superuser in DATABASE_URL for runtime sync or MCP queries).
APP_USER="${MI_HEALTH_APP_USER:-mi_health_app}"
APP_PASSWORD="${MI_HEALTH_APP_PASSWORD:?MI_HEALTH_APP_PASSWORD must be set}"

psql -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname "$POSTGRES_DB" \
  -v app_user="$APP_USER" \
  -v app_password="$APP_PASSWORD" <<'EOSQL'
SELECT format(
    'CREATE ROLE %I LOGIN PASSWORD %L NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT',
    :'app_user',
    :'app_password'
)
WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = :'app_user')
\gexec

REVOKE CREATE ON SCHEMA public FROM PUBLIC;
SELECT format('GRANT CONNECT ON DATABASE %I TO %I', current_database(), :'app_user') \gexec
SELECT format('GRANT USAGE ON SCHEMA public TO %I', :'app_user') \gexec

SELECT format(
    'GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE public.%I TO %I',
    tbl,
    :'app_user'
)
FROM unnest(ARRAY[
    'raw_records',
    'health_records',
    'heart_rate_samples',
    'spo2_samples',
    'intensity_samples',
    'body_measurements',
    'menstrual_records',
    'sleep_sessions',
    'sleep_stages',
    'workouts',
    'xiaomi_sync_state',
    'xiaomi_sync_jobs',
    'glucose_samples',
    'xiaomi_coverage_ranges',
    'diet_meals',
    'diet_food_items',
    'device_presence',
    'wake_report_deliveries',
    'device_wake_state'
]) AS tbl
\gexec

-- morning_context_snapshots is append-only (immutable once written).
SELECT format('GRANT SELECT, INSERT ON TABLE public.morning_context_snapshots TO %I', :'app_user') \gexec

SELECT format('GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO %I', :'app_user') \gexec
SELECT format(
    'GRANT EXECUTE ON FUNCTION public.get_morning_heart_rate_daily(timestamptz, timestamptz, text) TO %I',
    :'app_user'
) \gexec
EOSQL
