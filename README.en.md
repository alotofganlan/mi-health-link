<div align="center">

<img src="src/mi_health_link/static/icon.png" alt="Mi Health Link Icon" width="88" />

# Mi Health Link (`mi-health-link`)

**Self-hosted Xiaomi Health Cloud sync & MCP server — PostgreSQL-first, single-user data sovereignty, zero cloud lock-in**

[简体中文](README.md) | English

[![CI](https://github.com/alotofganlan/mi-health-link/actions/workflows/ci.yml/badge.svg)](https://github.com/alotofganlan/mi-health-link/actions/workflows/ci.yml)
[![Docker Image](https://github.com/alotofganlan/mi-health-link/actions/workflows/docker.yml/badge.svg)](https://github.com/alotofganlan/mi-health-link/actions/workflows/docker.yml)
![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-3776AB)
[![License: MIT](https://img.shields.io/badge/license-MIT-green)](LICENSE)

</div>

`mi-health-link` (display name: **Mi Health Link**) is a **single-user, self-hosted** Xiaomi Health (Mi Fitness) data sync backend and [Model Context Protocol (MCP)](https://modelcontextprotocol.io/) server. It periodically normalizes your Xiaomi health records into **your own PostgreSQL database** (self-hosted PostgreSQL 16+ first, with legacy Supabase compatibility) and connects to local MCP clients over `stdio` or remote clients such as ChatGPT over OAuth 2.1–protected Streamable HTTP.

> **Disclaimer**: This is an independent, community-maintained self-hosted project. It is **not affiliated with Xiaomi** and is **not a medical device**. All health summaries, sleep evaluations, and menstrual/ovulation estimates are for personal record-keeping only and **must not be used for medical diagnosis, treatment, or contraception**. The repository is currently preparing its public documentation and community foundations toward the planned **`v0.7.0`** release (see [ROADMAP.md](ROADMAP.md) and [CHANGELOG.md](CHANGELOG.md)).

---

## Key Features

- **Self-Hosted PostgreSQL First, No Cloud Lock-In**: One-command Docker Compose stack with PostgreSQL 16 (including a dedicated least-privilege `mi_health_app` role), Streamable HTTP / `stdio` MCP server, and a 15-minute incremental sync worker (`sync-loop`). Also supports external/remote PostgreSQL instances and preserves compatibility with existing Supabase setups.
- **Terminal QR Code Login**: `mi-health-link login` renders a QR code directly in your terminal for Mi Account / Mi Home scan approval (minimizing password risk-control friction while retaining `--password`), with automatic `passToken` session refresh.
- **Dynamic Cloud Device Capability Gating**: Reads your bound Xiaomi wearables and product capability configs from Xiaomi Cloud (24-hour cache, zero hardcoded model tables) to automatically skip hardware-unsupported metrics (such as ECG, blood pressure, skin temperature, running ability index, race prediction, PAI, and sleep rhythm), while allowing explicit `--key` overrides.
- **Sentinel & Clock Anomaly Protection**: Normalization automatically rejects pre-2010 uncalibrated watch timestamps, drops all-zero / out-of-range sentinel records, and nullifies unmeasured `<= 0` physiological subfields while preserving valid `0` or negative values such as relative skin-temperature deltas.
- **41 Health Metrics + On-Demand Daily Reports + Cloud-First Sleep Summary**:
  - Syncs and normalizes **41 health metrics** across sleep & stages, steps, heart rate, resting HR, SpO2, stress, temperature, workouts, body composition, diet, menstrual logs, glucose, extended HR/single-point/dynamic metrics, and 5 special endpoints (`sleep_animal`, `sleep_diary`, `sleep_wake_circle`, `mc_ecg`, `mc_blood_pressure`);
  - `get_user_profile` reads Xiaomi Cloud profile fields, daily goals, and active rings on demand (height in cm, weight in kg, max HR in bpm; ring order/targets/units follow `regular_goal_list` with `third_ring` broken out separately; birth date is omitted unless `include_birth=true`; read-only and never persisted);
  - `get_daily_reports` fetches **8 keys / 9 categories** of Xiaomi Cloud daily aggregate reports on demand (up to 31 days per query, read-only, never persisted to the database, no unit guessing);
  - `get_sleep_summary` prioritizes Xiaomi Cloud's official daily sleep report (**no APK required**), combined with normalized local sleep sessions for efficiency, 7-day bedtime regularity, and optional same-age peer comparison;
- **Single-User Defense in Depth**: Hardened non-root (`UID 10001`) read-only container image; mandatory OAuth 2.1 RS256/ES256 JWT verification with single-subject allowlisting (`MCP_ALLOWED_SUBJECT`) for remote HTTP; zero network listeners in local `stdio` mode; separate admin/migration vs. runtime database roles.
- **Optional Integrations**: Android Automate unlock & coarsened location updates, Slack-triggered ChatGPT morning briefings, Nightscout CGM sync, and ntfy session-expiry alerts.

---

## Deployment Modes (Self-Hosted PostgreSQL First)

Choose the deployment topology that matches how you connect to MCP:

| Dimension | Mode A: Local Self-Hosted PG + `stdio` (Simplest) | Mode B: Remote Self-Hosted PG + Keycloak (Recommended Remote) | Mode C: Supabase Compatibility (Optional Managed) |
| --- | --- | --- | --- |
| **Target Client** | Local MCP hosts (Claude Desktop, Cursor, Kettu, etc.) | ChatGPT custom MCP app / remote MCP clients | ChatGPT custom MCP app / existing Supabase deployments |
| **Database** | Local Docker PostgreSQL 16 or existing local PG | VPS Docker PG 16 or external/remote self-hosted PG | Supabase managed PostgreSQL |
| **Auth & Network** | Local process pipe; **no public domain, HTTPS, or OAuth needed** | Public HTTPS reverse proxy + self-hosted Keycloak OAuth 2.1 (or compatible OIDC) | Public HTTPS reverse proxy + Supabase Auth OAuth 2.1 |
| **Data Sovereignty** | Stays entirely on your local machine | Both data and identity stay on servers you control | Hosted on Supabase; read-only migration to self-hosted PG built in |
| **Guide** | [Docker Guide](docs/DOCKER.md) / [Self-Hosted Guide](docs/SELF_HOSTED_POSTGRES_OAUTH.md) | [Docker Guide](docs/DOCKER.md) / [Self-Hosted Guide](docs/SELF_HOSTED_POSTGRES_OAUTH.md) | [Supabase Deployment Guide](DEPLOYMENT.md) |

> **Migrating from Supabase to Self-Hosted PostgreSQL?** Built-in `mi-health-link migrate-postgres` performs strictly read-only HTTP `GET` reads from Supabase, atomic transactional writes into PostgreSQL, automated consistency verification, and documented rollback steps. See [docs/SELF_HOSTED_POSTGRES_OAUTH.md](docs/SELF_HOSTED_POSTGRES_OAUTH.md#5-从只读-supabase-迁移到-postgresql核验与回退).

---

## Architecture & Data Flow

```mermaid
flowchart TD
    MI["Xiaomi Health Cloud"] -->|"Periodic sync / On-demand read-only"| SYNC["Mi Health Link Sync Worker<br/>(sync-loop / auto-sync)"]
    SYNC -->|"Least-privilege role (mi_health_app)"| DB["Your Database<br/>(Self-hosted PostgreSQL 16+ first<br/>or legacy Supabase)"]
    DB --> MCP["Mi Health Link MCP Server<br/>(127.0.0.1:8765 or local stdio)"]
    MCP -->|"Local pipe (stdio)"| LOCAL["Local MCP Client<br/>(Claude Desktop / Cursor / Kettu)"]
    MCP -->|"HTTPS Reverse Proxy + OAuth 2.1 JWT<br/>(Keycloak or Supabase Auth)"| REMOTE["ChatGPT / Remote MCP Client"]
```

Xiaomi session credentials (`xiaomi-credentials.json`), database passwords, and third-party tokens stay strictly on your own machine or VPS and are never shared with ChatGPT or MCP clients.

---

## Quick Start (Docker Compose + Self-Hosted PostgreSQL)

Multi-architecture container builds (`linux/amd64`, `linux/arm64`) run as a hardened non-root read-only container (see `.github/workflows/docker.yml`). `docker-compose.yml` pins the default image to the stable release tag **`ghcr.io/alotofganlan/mi-health-link:0.7.0`** (never floating `:latest` or `:main`):

```bash
git clone https://github.com/alotofganlan/mi-health-link.git
cd mi-health-link
cp .env.example .env && chmod 600 .env
```

Set PostgreSQL backend variables and strong passwords in `.env` (no Supabase settings required):

```dotenv
STORAGE_BACKEND=postgres
POSTGRES_ADMIN_PASSWORD=<REPLACE_WITH_STRONG_ADMIN_PASSWORD>
POSTGRES_APP_PASSWORD=<REPLACE_WITH_STRONG_APP_PASSWORD>
XIAOMI_REGION=cn
```

**Once `v0.7.0` is published**, pull the pinned image and start the stack:

```bash
docker compose up -d postgres
docker compose run --rm mcp login        # Terminal QR login (pass --password for password login)
docker compose run --rm mcp devices      # Inspect bound wearables & auto-skipped metrics
docker compose run --rm mcp discover     # Initial discovery & history backfill
docker compose up -d mcp sync            # Start MCP (127.0.0.1:8765) + 15-min incremental sync
```

> **Pre-Release / Source Verification Route**: Before `v0.7.0` is officially released and pushed to GHCR, `ghcr.io/alotofganlan/mi-health-link:0.7.0` does not exist on the remote registry yet. Build from source first and pass `--pull never` so Compose uses your local image:
>
> ```bash
> docker compose build
> docker compose up -d postgres
> docker compose run --rm --pull never mcp login
> docker compose run --rm --pull never mcp devices
> docker compose run --rm --pull never mcp discover
> docker compose up -d --pull never mcp sync
> ```

- **Local `stdio` (No Domain / No OAuth)**: Connect local desktop MCP clients directly over `stdio`. See [docs/DOCKER.md](docs/DOCKER.md#三本机-mcp-客户端直连stdio-模式无需公网域名与-oauth).
- **Remote / External PostgreSQL**: Point `DATABASE_URL` to an external PostgreSQL 14+/16+ server and initialize schema idempotently via `init-db`. See [docs/DOCKER.md](docs/DOCKER.md#二模式-2连接远程或外部自托管-postgresql).
- **Remote ChatGPT / MCP Access**: Enable self-hosted Keycloak (`docker compose --profile keycloak up -d`) behind an HTTPS reverse proxy (Caddy/Nginx). See [docs/DOCKER.md](docs/DOCKER.md) and [docs/SELF_HOSTED_POSTGRES_OAUTH.md](docs/SELF_HOSTED_POSTGRES_OAUTH.md).
- **Upgrades & Updates**: Version upgrade mechanics and release-tracking guidance are maintained separately in `docs/UPDATES.md`. For backup and disaster recovery procedures, see [docs/BACKUP_AND_RESTORE.md](docs/BACKUP_AND_RESTORE.md).

---

## Synthetic Examples

> All outputs and conversations below are **completely synthetic examples** containing no real account identifiers, device IDs, or personal health data.

### 1. Dynamic Device Capability Detection (`mi-health-link devices`)

Standard bands and watches without a skin-temperature sensor automatically skip unsupported hardware metrics and **never** require or prompt for any APK:

```json
{
  "status": "evaluated",
  "bound_models": ["synthetic.band.example"],
  "active_features": ["heart_rate", "sleep", "spo2", "stress"],
  "excluded_hardware_metrics": [
    "mc_blood_pressure",
    "mc_ecg",
    "temperature_feature",
    "temperature_single",
    "temperature_trend"
  ],
  "supports_skin_temperature": false,
  "native_temperature_ovulation_apk_optional": false,
  "native_temperature_ovulation_apk_configured": false
}
```

### 2. Example Prompts in ChatGPT or Local MCP Clients

Select or mention `Mi Health Link` when querying new dates or metrics:

```text
List the health metrics currently available for my account.
```

```text
Summarize yesterday's sleep, steps, heart rate, stress, and workouts using the daily sleep summary. Do not guess missing values.
```

```text
Compare my resting heart rate, sleep duration, and activity volume over the last 30 days versus the previous 30 days.
```

```text
When is my next predicted menstrual period? Explain the basis and whether data coverage is complete.
```

**Synthetic `get_sleep_summary` response excerpt**:

```json
{
  "day": "2026-11-18",
  "source": "xiaomi_daily_report",
  "score": { "value": 84, "source": "xiaomi_daily_report" },
  "main_sleep": {
    "duration_minutes": 452,
    "efficiency_pct": 93.4,
    "stages_pct": { "deep": 24, "light": 54, "rem": 22 }
  },
  "regularity_7d": { "bedtime_iqr_minutes": 28, "status": "regular" },
  "peer_comparison": { "status": "ok", "percentile": 76 }
}
```

### 3. Optional ChatGPT Morning Briefing Task Prompt

If you additionally enable Android Automate + Slack triggers (see [docs/AUTOMATE_FLOW.md](docs/AUTOMATE_FLOW.md) and [docs/SLACK_SETUP.md](docs/SLACK_SETUP.md)), copy the following prompt into your ChatGPT Slack task:

```text
Monitor this Slack channel for new messages. Continue only when a message contains "Xiaomi Health morning report ready"; otherwise ignore it.

Read report_id and report_kind from the message and call Mi Health Link MCP's get_morning_context(report_id). Review each field together with data_coverage before generating the morning briefing. Analyze all available data normally; partial or sync_failed only means coverage may be incomplete, not that all fields are missing. Never guess missing health values, coordinates, or weather, and do not wait repeatedly for the same report_id to change.

Reply with the full morning briefing inside ChatGPT. Do not repost full health details back to Slack; keep Slack limited to the trigger phrase, report_id, report_kind, and title.
```

---

## Capabilities, Boundaries & Disclaimers

### 41 Health Metrics & On-Demand Cloud Reports

- **Normalized metrics**: Sleep & stages, steps, distance, calories, moderate-to-vigorous intensity, valid stand, heart rate, resting HR, SpO2, stress, abnormal HR events, temperature trend/single/features, weight & body composition, workouts & training load, vitality, PAI, running ability & race prediction, menstrual boundaries & symptoms, diet meals/items, single & continuous glucose.
- **Extended & special-endpoint metrics**: 12 extended HR/single-point/sleep/dynamic metrics (with triple precondition gating on `body_momentum` and `light_sensitivity_value` plus `<= 0` filtering) and 5 special endpoints (`sleep_animal`, `sleep_diary`, `sleep_wake_circle`, `mc_ecg`, `mc_blood_pressure`). All 17 additional metrics are queryable/backfillable via MCP, excluded from daily morning snapshots by default, and stripped of account/device IDs and raw medical download URLs before storage.
- **On-demand daily reports (`get_daily_reports`)**: Read-only Xiaomi Cloud queries across 8 keys / 9 categories (up to 31 days), never persisted to the database and never guessing field units. See [docs/daily_reports.md](docs/daily_reports.md).
- **Cloud-first sleep summary (`get_sleep_summary`)**: Reads Xiaomi Cloud's official daily sleep report first (**no APK needed**), with graceful degradation for optional same-age peer comparison. See [docs/sleep_summary.md](docs/sleep_summary.md).

### Cycle Prediction Limits & Optional Native Skin-Temperature Replay

- **Not for contraception or medical use**: All menstrual, ovulation, and fertile-window outputs are informational only.
- **Past ovulation dates are not confirmations**: `algo_curse` carries no "confirmed vs. predicted" flag; an ovulation date earlier than `as_of` only means the date is in the past.
- **No APK required by default**: Almost all users (every band and watch without a skin-temperature sensor) get all 41 metrics, official sleep scores, daily temperature trends, and calendar cycle predictions out of the box without any APK.

<details>
<summary><strong>Expand only if your bound wearable has a skin-temperature sensor and you want 1:1 native ovulation replay</strong></summary>

Only when `mi-health-link devices` reports `"supports_skin_temperature": true` (for example, Xiaomi Watch S4) **and** you want ovulation dates to match Xiaomi Fitness's on-device skin-temperature model 1:1 will the CLI suggest configuring an optional offline replay:

- **Docker deployments**: The container image already pre-installs the Python replay dependencies (`unicorn`, `pyelftools`) by default while **never bundling any APK or `.so` binaries**. Simply set `MI_HEALTH_MENSTRUAL_APK` and read-only mount your own legally obtained compatible APK via `docker-compose.override.yml` — no image rebuild required;
- **Local Python venv deployments**: Install optional extras `pip install -e ".[menstrual-replay]"` and point `MI_HEALTH_MENSTRUAL_APK` to your own compatible APK;
- This repository **never distributes any APK or `.so` binaries** and defines no default APK path;
- Replay runs inside an offline, syscall-disabled Unicorn ARM64 sandbox and falls back cleanly to calendar baseline estimates whenever unconfigured or unverified. See [docs/DOCKER.md](docs/DOCKER.md#八进阶可选皮温手表原生排卵回放默认不需要) for details.

</details>

### Optional Integrations: Nightscout CGM & Morning Briefings

- **Nightscout CGM**: If your CGM already uploads to your own Nightscout instance, `mi-health-link` can pull readings every 5 minutes into `glucose_samples` for MCP analysis and optionally mirror aligned minute readings back to Xiaomi Cloud's `blood_sugar` channel with read-back verification.
- **Automated Morning Briefings**: Configure only after interactive MCP queries work end-to-end. See [docs/AUTOMATE_FLOW.md](docs/AUTOMATE_FLOW.md), [docs/SLACK_SETUP.md](docs/SLACK_SETUP.md), and [docs/WAKE_MONITOR.md](docs/WAKE_MONITOR.md).

---

## Local Development, Testing & Secret Hygiene

The core package installs cleanly with `pip install -e .` (no `unicorn`, `pyelftools`, or Node.js needed):

```bash
python3 -m venv .venv
.venv/bin/pip install -e ".[dev]"

# Run the synthetic test suite (offline, no real credentials, no APK required)
PYTHON_DOTENV_DISABLED=1 .venv/bin/pytest -q

# Inspect redacted runtime configuration (never prints secrets or DSN passwords)
.venv/bin/mi-health-link show-config
```

- Node.js 22 is only needed if you modify the legacy Supabase OAuth consent UI source (`web/oauth-consent.js`): run `npm ci && npm run build:oauth` and commit both `package-lock.json` and `src/mi_health_link/static/oauth-consent.js`.
- Public GitHub Actions workflows contain only secret-free test CI (`.github/workflows/ci.yml`) and a multi-arch GHCR container build workflow using built-in `GITHUB_TOKEN` (`.github/workflows/docker.yml`).
- Run `gitleaks dir . --redact` before opening pull requests. See [CONTRIBUTING.md](CONTRIBUTING.md) for full contributor guidelines.

---

## Privacy, Security & Raw Health JSON

- **Single-user boundary**: There is no multi-tenant isolation. Every user must run their own database, credentials, and MCP instance.
- **Raw health JSON**: While routine sync writes directly to normalized tables, `raw_records.payload` and the `raw` column on selected tables (such as diet and workouts) may retain unparsed Xiaomi JSON for diagnostics and backward compatibility. There is currently no single toggle to disable all raw JSON persistence and no one-click wipe command; to decommission, stop services, revoke tokens, delete `.env` and `xiaomi-credentials.json`, and destroy the database and backups.
- **Location coarsening**: When weather/geocoding is enabled, coordinates are rounded to 3 decimal places (~100 m) before database storage or calls to Nominatim / Open-Meteo; `get_morning_context` returns only city/district/country names, never coordinates, and Uvicorn disables client IP access logging.

See [PRIVACY.md](PRIVACY.md), [SECURITY.md](SECURITY.md), and [docs/BACKUP_AND_RESTORE.md](docs/BACKUP_AND_RESTORE.md) for full details.

---

## Documentation Index

| Area | Document | Description |
| --- | --- | --- |
| **Recommended Deployment** | [Docker Guide](docs/DOCKER.md) | Docker Compose stack, local PG vs. remote PG vs. Supabase, `stdio`, Keycloak, and container hardening |
| **Self-Hosted Deep Dive** | [Self-Hosted PostgreSQL & OAuth](docs/SELF_HOSTED_POSTGRES_OAUTH.md) | PostgreSQL role separation, `stdio`, Keycloak OAuth 2.1, read-only Supabase migration & rollback |
| **Operations** | [Backup & Restore Guide](docs/BACKUP_AND_RESTORE.md) | Encrypted backups for PostgreSQL / credentials / Keycloak, stop-write restore, and verification |
| **Legacy Managed Path** | [Supabase Deployment Guide](DEPLOYMENT.md) | End-to-end Supabase + VPS + systemd guide and optional integrations |
| **Data & MCP Tools** | [Daily Reports](docs/daily_reports.md) / [Sleep Summary](docs/sleep_summary.md) | On-demand `get_daily_reports` (8 keys / 9 categories) and cloud-first `get_sleep_summary` |
| **Morning Briefings** | [Automate Flow](docs/AUTOMATE_FLOW.md) / [Slack Setup](docs/SLACK_SETUP.md) / [Wake Monitor](docs/WAKE_MONITOR.md) | Unlock webhook, coarsened location updates, and Slack triggers |
| **Privacy & Security** | [Privacy & Security](PRIVACY.md) / [Security Policy](SECURITY.md) | Data flows, location coarsening, private vulnerability reporting, and incident rotation checklist |
| **Project & Community** | [Project Status](PROJECT_STATUS.md) / [Roadmap](ROADMAP.md) / [Contributing](CONTRIBUTING.md) / [Changelog](CHANGELOG.md) | Implemented features, known limitations, planned `v0.7.0` release roadmap, and contribution rules |

---

## License

Released under the [MIT License](LICENSE).
