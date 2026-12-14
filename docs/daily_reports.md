# Xiaomi Daily Aggregate Reports MCP Guide (`get_daily_reports` & `get_sleep_summary`)

`get_daily_reports` exposes Xiaomi Cloud's 9 verified daily aggregate report categories across 8 canonical metric keys through the MCP server (`src/mi_health_link/mcp_server.py`), backed by `src/mi_health_link/daily_reports.py`.

## On-Demand Read Model (按需读取)

- **Live cloud read, no database writes**: `get_daily_reports` fetches daily aggregate reports on demand via `daily_reports.fetch_daily_reports(keys, start_day, end_day)` (with a short in-memory sanitized TTL cache, default 300 s, and a bounded per-request timeout configured via `MI_HEALTH_DAILY_REPORT_TIMEOUT_SECONDS`, default `5.0` s, clamped `0.5`–`10.0` s). It does **not** write to Supabase or alter normalized storage tables, sync jobs, or configuration.
- **Raw queries unchanged**: Existing normalized storage tools (`get_health_data`, `get_health_bundle`, `get_data_coverage`, `get_available_metrics`, etc.) remain unchanged and never call Xiaomi daily report endpoints.
- **Non-blocking & timeout protected**: Synchronous cloud fetches execute in a worker thread via `asyncio.to_thread` wrapped in `asyncio.wait_for` (`DAILY_REPORTS_FETCH_TIMEOUT_SECONDS = 30.0`, `SLEEP_DAILY_REPORT_TIMEOUT_SECONDS = 15.0`) so upstream latency never blocks the ASGI event loop.

## Supported Keys (8 Keys / 9 Categories)

| Key | Verified Xiaomi Daily Report Coverage |
| --- | --- |
| `sleep` | Daily sleep aggregate (`sleep_score`, durations, `today_deep_ratio`, HR/SpO2 stats, evaluation codes, `segment_details`) |
| `heart_rate` | Daily heart rate aggregate **plus heart rate zone aggregates** (2 categories under 1 key) |
| `spo2` | Daily blood oxygen aggregate |
| `stress` | Daily stress aggregate |
| `steps` | Daily steps aggregate |
| `calories` | Daily calories aggregate |
| `valid_stand` | Daily valid standing aggregate |
| `intensity` | Daily moderate-to-vigorous activity intensity aggregate |

Default (`metrics=None`) requests all 8 keys in canonical order.

## MCP Interface & Strict Validation

- **Tool name**: `get_daily_reports(start_day: str | None = None, end_day: str | None = None, metrics: list[str] | None = None)`
- **Date window (`WAKE_TIMEZONE`, default `Asia/Shanghai`)**:
  - Neither `start_day` nor `end_day`: defaults to today as a single day (`[today, today]`).
  - Only `start_day`: queries that single day (`[start_day, start_day]`).
  - Only `end_day` (without `start_day`): rejected with `ValueError`.
  - Both `start_day` and `end_day`: inclusive `[start_day, end_day]`.
  - Both values must strictly match `YYYY-MM-DD` and represent valid calendar dates.
  - `end_day < start_day` is rejected.
  - Inclusive range length cannot exceed **31 days** (`(end_day - start_day).days + 1 <= 31`).
- **Metrics validation**:
  - `None` selects all 8 keys.
  - Empty list `[]`, non-string values, or any key outside the 8 canonical keys raises `ValueError`.
  - Duplicate valid keys are deduplicated while preserving request order.

## Return Structure, Null/Missing Semantics & No Unit Guessing

```json
{
  "start_day": "2025-05-12",
  "end_day": "2025-05-14",
  "day_count": 3,
  "timezone": "Asia/Shanghai",
  "requested_metrics": ["sleep", "heart_rate", "steps", "spo2"],
  "days": {
    "2025-05-12": {
      "sleep": { "sleep_score": 84, "total_duration": 430, "segment_details_count": 1 },
      "heart_rate": { "avg_hr": 69, "min_hr": 50, "max_hr": 144 },
      "steps": { "steps": 0, "distance": 0 }
    }
  },
  "errors": {},
  "missing": {
    "empty_days": ["2025-05-13"],
    "metrics_missing_all_days": ["spo2"],
    "partial_day_missing": { "2025-05-14": ["heart_rate", "steps"] },
    "note": "..."
  },
  "compaction": {
    "multi_day": true,
    "compacted_fields": ["sleep.segment_details"],
    "note": "..."
  },
  "source": "xiaomi_daily_report",
  "provenance": {
    "fetch_mode": "on_demand_xiaomi_cloud",
    "storage": "not_persisted_to_db",
    "metric_keys_count": 8,
    "report_categories_count": 9,
    "heart_rate_note": "...",
    "units_note": "..."
  }
}
```

### Null Values & Missing Data (空值与缺失说明)

1. **Omitted metric keys**: If Xiaomi returns no data for a metric on a given day (or all its sub-fields are null/empty), that key is omitted from `days[YYYY-MM-DD]`.
2. **Omitted empty dates**: Dates in `[start_day, end_day]` with zero returned metrics are omitted from `days` and listed in `missing.empty_days`.
3. **Range-wide vs partial absence**:
   - `missing.metrics_missing_all_days` lists requested metrics with zero returned days across the whole window.
   - `missing.partial_day_missing` lists per-day missing metrics only for dates present in `days` and excludes metrics already listed in `metrics_missing_all_days` to avoid bloat over multi-day ranges.
4. **Null sub-fields vs zero values**: `None`, empty strings `""`, and empty containers (`{}`, `[]`) inside a metric dict are omitted for compactness, whereas **valid zero/boolean values (`0`, `0.0`, `False`) are strictly preserved**.
5. **Errors vs absence**: Upstream errors or timeouts appear in `errors` using sanitized error codes (for example `fetch_timeout`, `daily_report_fetch_failed`, or safe upstream codes). Credentials, tokens, cookies, and account/device identifiers are never returned. A missing key with no matching entry in `errors` means Xiaomi had no daily report data for that day/metric.

### No Unit Guessing (不猜单位)

- `get_daily_reports` preserves Xiaomi's original daily report field names and numeric values verbatim (aside from stripping identifiers and compacting verbose segment arrays).
- The tool **does not infer, rename, or convert units**. Callers must not assume units (for example, seconds vs minutes, meters vs kilometers, or kcal vs cal) unless verified for the specific Xiaomi daily report field.

### Multi-Day Compaction

- **Multi-day queries (`day_count > 1`)**: Verbose segment/detail arrays (such as `sleep.segment_details`, `segments`, `items`, `samples`, `points`) are replaced with `<field>_count` integers (e.g., `segment_details_count`) and recorded under `compaction.compacted_fields`. All scalar numeric values and compact aggregate structures (such as heart rate zones) are preserved.
- **Single-day queries (`day_count == 1`)**: Compact `segment_details` are preserved; only abnormally large nested point/item arrays inside segments are summarized via `*_count`.

## `get_sleep_summary` Integration & Testing Injection

- **Cloud-first without APK**: When `get_sleep_summary(day)` runs with default server wiring (`health_reader=None`, `daily_report_fetcher=None`), it fetches `fetch_daily_reports(["sleep"], target_date, target_date)` off the event loop with timeout protection and passes the day's sanitized `sleep` value dict (`daily_report`) and any safe error code (`daily_report_error`) to `build_sleep_summary(...)`. When Xiaomi Cloud returns a valid `sleep_score` (`1..100`), `get_sleep_summary` uses it directly without requiring any APK or invoking optional native replay.
- **Graceful cloud degradation & optional native fallback**: If Xiaomi Cloud has no valid score, returns an error, raises an exception, or times out, `get_sleep_summary` degrades cleanly to normalized storage records (with `daily_report=None` and a safe `daily_report_error` when applicable), optionally falling back to native `sleep_replay` if configured, or to stored/unavailable score provenance.
- **Offline testing & dependency injection**:
  - `create_mcp_server(..., daily_report_fetcher=...)` accepts an injectable fetcher (sync or async) for deterministic offline tests.
  - When `health_reader` is injected without `daily_report_fetcher`, `get_sleep_summary` stays offline by default and does not call Xiaomi Cloud.
