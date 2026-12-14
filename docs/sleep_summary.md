# `get_sleep_summary` Sleep Summary Guide

`get_sleep_summary(day: str | None = None)` is an MCP tool backed by `src/mi_health_link/sleep_summary.py` and registered in `src/mi_health_link/mcp_server.py`. It computes a Xiaomi Health–compatible daily sleep summary from normalized `sleep_sessions` records via the existing MCP authentication and `NormalizedHealthReader`.

## MCP Interface

- **Tool name**: `get_sleep_summary`
- **Parameters**:
  - `day: str | None = None`: Optional ISO date (`YYYY-MM-DD`) representing a sleep day in `WAKE_TIMEZONE` (default `Asia/Shanghai`). Defaults to today's local date when omitted or empty.
- **Auth & Data Access**: Uses the server's existing OAuth/Bearer `TokenVerifier` and `NormalizedHealthReader` (`reader.query_all("sleep", ...)` with fallback to `reader.query("sleep", ...)`).

## Data Normalization, Sleep Day Grouping & Deduplication

1. **Duration field units**:
   - In `metric_mapping.SLEEP_FIELDS`, Xiaomi sleep durations (`duration`, `sleep_deep_duration`, `sleep_light_duration`, `sleep_rem_duration`, `sleep_awake_duration`, `sleep_trace_duration`) are stored under `raw.metrics.*_seconds` keys while the underlying values are **already in minutes**. `sleep_summary.py` reads them directly as minutes and records this provenance in `sources.duration_unit_note`.
2. **Cross-day queries and local sleep day**:
   - `reader.query("sleep", ...)` filters `sleep_sessions` by `start_at`, whereas Xiaomi assigns a sleep session to the local date of its **wake-up time**.
   - To include overnight sessions starting the previous evening and the full 7-day regularity history, the tool queries `[day - 8, day + 1]` and groups every session by `wake_time` / `end_at` converted to `WAKE_TIMEZONE` (default `Asia/Shanghai`, avoiding stale `raw.sleep_day` values when `zone_offset` is `None`).
3. **Overlap deduplication (`aggregateDaySleep` compatible)**:
   - Within each sleep day, records are sorted by `wake_time` descending and swept for overlaps (`current.bedtime < candidate.wake_time`).
   - When overlapping, the winner is chosen by:
     1. Device priority (`manual` > `watch` > `band` > `third_party`/`apple` > `phone` > `unknown`)
     2. Stage data presence (`deep > 0` or `light > 0` or `rem > 0`)
     3. Longer sleep duration
     4. Complete (`is_incomplete != True`) over incomplete
     5. Later `wake_time` / `update_time`
   - Non-overlapping sessions on the same day are preserved and classified as long sleeps (`duration >= 180` min) vs naps (`duration < 180` min).

## Computed Metrics

- **Stage minutes & percentages**:
  - Aggregates `deep_minutes`, `light_minutes`, `rem_minutes`, and `awake_minutes` over long sleep(s) (or all sessions if no long sleep exists).
  - Stage percentages (`deep`, `light`, `rem`) use **largest-remainder rounding at tenths precision** (`round_percents_to_sum_100`): multiply each exact percentage by 10, round half-up, split into integer floor and tenths remainder (`0..9`), and distribute `100 - sum(floors)` by descending tenths remainder with tie priority `deep` → `rem` → `light`.
- **Awake**:
  - Single long sleep uses `awake_count` and `awake_minutes`; multiple long sleeps add `len(long_sleeps) - 1` transitions to `awake_count`.
- **Sleep efficiency**:
  - Uses explicit `sleep_efficiency_percent` if present; otherwise computes `round_half_up(duration_minutes / in_bed_minutes * 100)` where `in_bed_minutes = round_half_up((wake_time - bedtime) / 60)` (or `sleep_trace_duration` fallback), requiring `duration_minutes <= in_bed_minutes`.
  - Normal threshold: `>= 85%` (`正常`), `< 85%` (`偏低`).
- **7-day bedtime regularity**:
  - Window: `[day - 6, day]` (7 calendar days including `day`).
  - For each day in the window, picks the **earliest bedtime** among long sleeps (`duration >= 180` min).
  - Requires at least 4 valid long-sleep days including `day`.
  - Converts each bedtime to local offset seconds from local midnight, adding `86400` when `< 43200` (before 12:00).
  - Applies IQR outlier filtering on prior days using linear-interpolated Q1/Q3 and `fence = max(10800s, 1.5 * IQR)` while always retaining `day`.
  - Computes `avg = round_half_up(mean(retained))`, `diff = today_offset - avg`, and truncates toward zero: `sign(diff) * floor(abs(diff) / 60)` minutes.
  - Buckets:
    - `-30 <= dev <= 30`: `regular` (`规律`)
    - `dev > 120`: `severe` (`极不规律`)
    - Otherwise (`dev < -30` or `30 < dev <= 120`): `mild` (`较不规律`)
- **Score grading**:
  - `>= 90`: `EXCELLENT` (`优` / `睡眠质量优`)
  - `80..89`: `GOOD` (`良好` / `睡眠质量良好`)
  - `60..79`: `FAIR` (`一般` / `睡眠质量一般`)
  - `< 60`: `POOR` (`有待提高` / `睡眠质量有待提高`)
- **Support-factor evaluations & tags**:
  - Deep-sleep normal range respects `sleep_algorithm_version`: `1` (new algorithm) uses `15%..20%`; `0` (legacy algorithm) uses `20%..40%`; when `None`, falls back to `has_rem`.
  - Produces structured support-factor evaluations (`duration`, `onset`, `deep`, `awake`, `efficiency`, `regularity`), problem dimensions (`A`–`F`), and preview text when a valid score is available.

## Optional Modules & Graceful Degradation

`get_sleep_summary` works out of the box without any APK, emulator dependencies, or Xiaomi Cloud network calls. Two optional sibling modules are lazily imported so missing dependencies, missing APK/credentials, or runtime errors never affect base sleep metrics:

1. **Optional native sleep score replay (`src/mi_health_link/sleep_replay.py`)**:
   - Reuses the existing `MI_HEALTH_MENSTRUAL_APK` environment variable and `.[menstrual-replay]` optional dependency extra (`unicorn`, `pyelftools`).
   - **No APK or native `.so` binary is bundled, and no default APK path is hardcoded.** Users who want native score replay must supply their own legally obtained compatible Mi Fitness APK (3.62.0; `lib/arm64-v8a/libsleepquality.so` is read-only SHA-256 verified and emulated offline inside a syscall-blocked ARM64 Unicorn sandbox with time/instruction limits).
   - Receives the deduplicated, chronologically sorted `sleep` rows for `day` and `day - 1`.
   - If `MI_HEALTH_MENSTRUAL_APK` is unset, `.[menstrual-replay]` is not installed, SHA-256 verification fails, or emulation hits a limit, it degrades cleanly (`score.value = None` or falls back to any stored `sleep_sessions.score`) with an explicit machine-readable `reason` (e.g., `apk_not_found`, `missing_emulator_dependency`, `apk_verification_failed`).
2. **Optional Xiaomi Cloud same-age peer comparison (`src/mi_health_link/sleep_peer.py`)**:
   - **Never imported or called** unless a valid integer sleep score (`1..100`) is available.
   - Makes read-only Xiaomi Cloud requests to `/app/v1/statistics/get_sleep_users_distribution` (and `/healthapp/user/get_miot_user_profile` to derive completed-years age if `MI_HEALTH_USER_AGE` / `MI_HEALTH_USER_BIRTHDAY` is not set). Never guesses age when unavailable.
   - Uses a short bounded request timeout (`MI_HEALTH_SLEEP_PEER_TIMEOUT_SECONDS`, default `4.0` s, clamped `0.5`–`10.0` s), in-memory TTL/day caching (6 hours, invalidated on local date rollover), and a 60-second failure cooldown.
   - If local Xiaomi credentials, valid age, or Xiaomi Cloud connectivity are unavailable, it degrades cleanly (`percent = None`, `source = "unavailable"`, sanitized `reason`) without exposing credentials, age, birthday, or raw upstream error text.

## Provenance, Missing Fields & Privacy

- `sources` documents the origin of every section (`records`, `duration_unit_note`, `stages`, `efficiency`, `regularity`, `score`, `peer_comparison`, `evaluations`).
- `missing` lists explicit machine-readable reasons whenever any metric is unavailable, skipped, marked incomplete (`kept_session_marked_incomplete`), or contains unmapped native evaluation codes (`evaluation_code_text_mapping_unverified`).
- Output session summaries omit device `sid`, `source_record_id`, and any account credentials or personal profile fields (such as age or birthday).
