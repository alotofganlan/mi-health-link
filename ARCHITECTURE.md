# 系统架构（Architecture）

> **说明**：本文档基于当前仓库实际代码编写，明确区分**已实现架构**与**当前开发树待发布能力 / 拟议演进方向**。本项目为单用户自托管设计，非小米官方项目，不构成医疗诊断、临床告警或避孕依据。

---

## 1. 总体数据流与系统分层

```mermaid
flowchart TD
    Xiaomi["小米运动健康云 / Passport"] -->|"扫码/passToken 鉴权<br/>auth.py + crypto.py + xiaomi.py"| Sync["同步与归一化层<br/>auto_sync.py / recent_sync.py / cli.py"]
    Sync -->|"动态设备能力门控<br/>device_capabilities.py + sleep_rhythm_gate.py"| Norm["清洗与归一化<br/>parsers.py / metric_mapping.py / health_records.py<br/>workout_records.py / diet.py / special_health.py"]
    Norm -->|"STORAGE_BACKEND 路由<br/>storage.py"| DB["存储层<br/>PostgreSQL 16+ (优先) / Supabase (兼容)"]
    DB -->|"读库抽象<br/>postgres_reader.py / mcp_health_data.py"| MCP["MCP 服务层<br/>mcp_server.py (HTTP / stdio)"]
    Xiaomi -.->|"按需只读云端查询（不写库）<br/>daily_reports.py / user_profile.py / sleep_peer.py"| MCP
    APK["可选用户自备合法 APK<br/>（仓库与镜像均不分发）"] -.->|"Unicorn ARM64 离线沙箱<br/>menstrual_replay.py / sleep_replay.py"| MCP
    MCP -->|"本地 stdio 或 OAuth 2.1 Streamable HTTP"| Client["MCP 客户端 / ChatGPT"]
    Wake["外部唤醒 / 位置 Webhook"] -->|"Bearer/密钥校验<br/>wake_endpoints.py"| DB
```

---

## 2. 关键模块清单（按当前代码库划分）

### 2.1 接入、认证与配置
- **配置与脱敏**：[src/mi_health_link/config.py](src/mi_health_link/config.py)（环境变量与凭据路径解析）、[src/mi_health_link/presets.py](src/mi_health_link/presets.py)（查询预设）、[src/mi_health_link/notifications.py](src/mi_health_link/notifications.py)（认证过期等通知）。
- **小米云认证与加密**：[src/mi_health_link/auth.py](src/mi_health_link/auth.py)（默认终端二维码扫码登录、`--password` 回退、`passToken` 续期与 `0600` 原子写入）、[src/mi_health_link/crypto.py](src/mi_health_link/crypto.py)（请求签名与加解密）、[src/mi_health_link/xiaomi.py](src/mi_health_link/xiaomi.py)（小米健康云 HTTP 客户端）。

### 2.2 设备发现、动态门控与同步归一化
- **动态硬件能力门控**：[src/mi_health_link/device_capabilities.py](src/mi_health_link/device_capabilities.py)（云端动态探测绑定设备能力，零硬编码型号表，自动跳过不支持的专属指标）、[src/mi_health_link/sleep_rhythm_gate.py](src/mi_health_link/sleep_rhythm_gate.py)（高密度体动/光感传感器三重前置门控）。
- **发现与增量同步**：[src/mi_health_link/cli.py](src/mi_health_link/cli.py)（主 CLI：`login`/`devices`/`discover`/`init-db`/`migrate-postgres`/`show-config` 等）、[src/mi_health_link/discovery.py](src/mi_health_link/discovery.py)、[src/mi_health_link/auto_discovery.py](src/mi_health_link/auto_discovery.py)、[src/mi_health_link/special_discovery.py](src/mi_health_link/special_discovery.py)、[src/mi_health_link/auto_sync.py](src/mi_health_link/auto_sync.py)、[src/mi_health_link/recent_sync.py](src/mi_health_link/recent_sync.py)、[src/mi_health_link/history_policy.py](src/mi_health_link/history_policy.py)。
- **41 项健康指标与扩展域解析**：[src/mi_health_link/parsers.py](src/mi_health_link/parsers.py)、[src/mi_health_link/metric_mapping.py](src/mi_health_link/metric_mapping.py)、[src/mi_health_link/health_records.py](src/mi_health_link/health_records.py)（过滤非法 0/负值哨兵与 2010 年前时钟异常）、[src/mi_health_link/workout_records.py](src/mi_health_link/workout_records.py) / [src/mi_health_link/workout_sync.py](src/mi_health_link/workout_sync.py)、[src/mi_health_link/diet.py](src/mi_health_link/diet.py) / [src/mi_health_link/diet_sync.py](src/mi_health_link/diet_sync.py)、[src/mi_health_link/special_health.py](src/mi_health_link/special_health.py)（5 项独立端点指标，落库前剥离设备标识与敏感下载链接）。
- **血糖与外部集成（可选）**：[src/mi_health_link/blood_glucose.py](src/mi_health_link/blood_glucose.py)、[src/mi_health_link/blood_glucose_cli.py](src/mi_health_link/blood_glucose_cli.py)、[src/mi_health_link/cgm_mirror.py](src/mi_health_link/cgm_mirror.py)、[src/mi_health_link/nightscout_sync.py](src/mi_health_link/nightscout_sync.py)。

### 2.3 存储抽象与数据库迁移
- **双后端路由**：[src/mi_health_link/storage.py](src/mi_health_link/storage.py) 按 `STORAGE_BACKEND`（`auto` / `postgres` / `supabase`）统一构建写入器、读取器与唤醒存储。
- **自托管 PostgreSQL 16+（优先路径）**：[src/mi_health_link/postgres_store.py](src/mi_health_link/postgres_store.py)、[src/mi_health_link/postgres_reader.py](src/mi_health_link/postgres_reader.py)、[src/mi_health_link/postgres_wake_store.py](src/mi_health_link/postgres_wake_store.py)、[src/mi_health_link/postgres_schema.py](src/mi_health_link/postgres_schema.py)、[src/mi_health_link/migrate_postgres.py](src/mi_health_link/migrate_postgres.py)（从 Supabase 到 PG 的只读迁移核验工具）；建表与角色脚本见 [migrations/00000000_postgres_bootstrap.sql](migrations/00000000_postgres_bootstrap.sql)、[src/mi_health_link/static/postgres_bootstrap.sql](src/mi_health_link/static/postgres_bootstrap.sql) 及 [deploy/self-hosted/postgres-init/02_app_role.sh](deploy/self-hosted/postgres-init/02_app_role.sh)。
- **Supabase 兼容路径**：[src/mi_health_link/supabase_store.py](src/mi_health_link/supabase_store.py)、[src/mi_health_link/sync_store.py](src/mi_health_link/sync_store.py)、[src/mi_health_link/temperature_store.py](src/mi_health_link/temperature_store.py)、[src/mi_health_link/wake_store.py](src/mi_health_link/wake_store.py)、[src/mi_health_link/mcp_health_data.py](src/mi_health_link/mcp_health_data.py) 与 [migrations/00000000_bootstrap.sql](migrations/00000000_bootstrap.sql)。

### 2.4 领域汇总、按需云端查询与可选离线回放
- **按需只读云端报告与资料**：[src/mi_health_link/daily_reports.py](src/mi_health_link/daily_reports.py)（8 键 9 类、最多 31 天每日汇总）、[src/mi_health_link/user_profile.py](src/mi_health_link/user_profile.py)（资料、每日目标与活力三环，默认隐藏生日）、[src/mi_health_link/sleep_peer.py](src/mi_health_link/sleep_peer.py)（可选同龄睡眠分布对比）。
- **睡眠与周期汇总**：[src/mi_health_link/sleep_summary.py](src/mi_health_link/sleep_summary.py)（云端官方日报优先，无需 APK 即可获得官方评分，缺失时按需回退）、[src/mi_health_link/cycle_prediction.py](src/mi_health_link/cycle_prediction.py)、[src/mi_health_link/algo_curse.py](src/mi_health_link/algo_curse.py)、[src/mi_health_link/cycle_refresh.py](src/mi_health_link/cycle_refresh.py)、[src/mi_health_link/temperature_files.py](src/mi_health_link/temperature_files.py)。
- **可选离线原生回放沙箱**：[src/mi_health_link/menstrual_replay.py](src/mi_health_link/menstrual_replay.py) 与 [src/mi_health_link/sleep_replay.py](src/mi_health_link/sleep_replay.py)。仅在安装可选依赖 `.[menstrual-replay]` 且用户显式提供自备合法 APK 时，在无网、禁系统调用的 Unicorn ARM64 沙箱运行；默认零 APK 即可正常使用全部核心能力。
- **晨报、唤醒与显式补记**：[src/mi_health_link/morning_health.py](src/mi_health_link/morning_health.py)、[src/mi_health_link/wake_context.py](src/mi_health_link/wake_context.py)、[src/mi_health_link/wake_endpoints.py](src/mi_health_link/wake_endpoints.py)、[src/mi_health_link/wake_report.py](src/mi_health_link/wake_report.py)、[src/mi_health_link/intensity_write.py](src/mi_health_link/intensity_write.py)（默认预览模式，需显式确认才写回云端）。

### 2.5 MCP 服务、传输与鉴权
- **服务核心**：[src/mi_health_link/mcp_server.py](src/mi_health_link/mcp_server.py)、[src/mi_health_link/mcp_config.py](src/mi_health_link/mcp_config.py)、[src/mi_health_link/mcp_bundle.py](src/mi_health_link/mcp_bundle.py)、[src/mi_health_link/mcp_coverage.py](src/mi_health_link/mcp_coverage.py)、[src/mi_health_link/mcp_sync.py](src/mi_health_link/mcp_sync.py)。
- **两种传输模式**：
  - `stdio`（`create_stdio_mcp_server`）：本机进程管道，无 HTTP 监听，适合本地 MCP 客户端直连；
  - `http`（`create_mcp_server` / `create_mcp_app`，Streamable HTTP `/mcp`，无状态模式）：附带 `/health`、`/icon.png`、`/api/location-update`、`/api/wake-probe` 及遗留 `/oauth/consent` 路由。
- **鉴权模块**：
  - [src/mi_health_link/mcp_auth.py](src/mi_health_link/mcp_auth.py)：`JWTTokenVerifier` 通过 OIDC/OAuth 2.1 JWKS（5 分钟缓存）校验 `RS256`/`ES256` JWT 签名、`iss`/`aud`/`sub` 与所需 scopes；`CompositeTokenVerifier` 支持迁移期主/旧双校验器过渡；
  - 自托管 Keycloak OAuth 2.1：配置模板见 [deploy/self-hosted/keycloak/mi-health-link-realm.json](deploy/self-hosted/keycloak/mi-health-link-realm.json) 与 [docker-compose.yml](docker-compose.yml)（`--profile keycloak`）；
  - 进程内自托管 OAuth 2.1（PKCE S256）：[src/mi_health_link/self_hosted_oauth.py](src/mi_health_link/self_hosted_oauth.py)；
  - 遗留 Supabase 授权页：[src/mi_health_link/oauth_consent.py](src/mi_health_link/oauth_consent.py) 与 [web/oauth-consent.js](web/oauth-consent.js)。

### 2.6 当前工作树待发布的基础设施与运维增强（尚未正式发布）
- **容器运行时健康检查增强**：[deploy/docker-entrypoint.sh](deploy/docker-entrypoint.sh) 新增结构化 `sync-health` 与 `mcp-health` 探针，使 `sync-loop` 心跳与健康检查状态可观测。
- **宿主机受控更新器**：[deploy/mi-health-link-update.py](deploy/mi-health-link-update.py) 及配套 systemd 单元（[deploy/mi-health-link-update.service](deploy/mi-health-link-update.service) / [.timer](deploy/mi-health-link-update.timer)）在不向应用容器挂载 Docker Socket 的前提下实现官方清单校验、备份验证与失败自动回滚（详见 [docs/UPDATES.md](docs/UPDATES.md)）。
- **分通道发布与校验工具**：[scripts/release_tools.py](scripts/release_tools.py) 配合 [.github/workflows/ci.yml](.github/workflows/ci.yml) 与 [.github/workflows/docker.yml](.github/workflows/docker.yml) 实现版本一致性、Dockerfile 加固、双架构清单与更新清单校验（详见 [RELEASE.md](RELEASE.md)）。

---

## 3. 安全边界与双层鉴权总结

| 层级 | 机制 | 安全边界 |
| --- | --- | --- |
| 小米云上游 | 扫码登录 + `passToken` 续期 + `0600` 原子凭据文件 | 凭据仅存于自托管宿主/数据卷，绝不返回给 MCP 客户端 |
| MCP 远程访问 | OAuth 2.1 / OIDC JWKS（Keycloak / 自托管 PKCE / Supabase） | 仅放行受信任签发者、受控 `sub` 与必需 scopes；本机 `stdio` 零网络监听 |
| 数据库访问 | `02_app_role.sh` 拆分迁移角色与运行角色 `mi_health_app` | 运行期应用仅持最小读写权限，不持 DDL/表属主权限 |
| 容器隔离 | `USER 10001:10001`、`read_only: true`、`cap_drop: [ALL]`、白名单环境变量 | `mcp`/`sync` 不加载全量 `.env`、绝不挂载 `/var/run/docker.sock`、镜像不含 APK/`.so` |

---

## 4. 开发、测试与生产部署关系

- **本地开发与测试环境**：使用独立 Python 虚拟环境与本机临时 PostgreSQL 16 实例（`initdb`/`pg_ctl`）运行 `PYTHON_DOTENV_DISABLED=1 pytest -q`，全部测试使用合成数据，不访问真实小米账号或生产数据库。
- **标准生产部署形态**（见 [docs/DOCKER.md](docs/DOCKER.md)、[docs/SELF_HOSTED_POSTGRES_OAUTH.md](docs/SELF_HOSTED_POSTGRES_OAUTH.md)、[DEPLOYMENT.md](DEPLOYMENT.md)）：
  1. **Docker Compose 一体化（推荐）**：通过 [docker-compose.yml](docker-compose.yml) 编排 `postgres`、`mcp`（默认仅绑定 `127.0.0.1:8765`）、`sync`（`sync-loop` 周期增量同步）及可选 `--profile keycloak`；公网访问前须经反向代理（参考 [deploy/self-hosted/Caddyfile.example](deploy/self-hosted/Caddyfile.example)）终结 TLS。
  2. **外部自托管 PostgreSQL**：使用 `docker compose up -d --no-deps mcp sync` 仅托管应用容器，复用已有数据库与备份体系。
  3. **宿主机 systemd / 兼容 Supabase**：提供 [deploy/mi-health-link-mcp.service](deploy/mi-health-link-mcp.service) 与 [deploy/mi-health-link-auto-sync.timer](deploy/mi-health-link-auto-sync.timer) 等单元模板；**同一时间仅保留一套定时同步写者**（systemd timer 或 Docker `sync` 二选一），避免双写与凭据刷新竞争。
- **配置与生产隔离原则**：私有 `.env`、凭据文件、备份与生产编排覆盖文件应保存在代码仓库之外并设 `0700`/`0600` 权限；代码仓库只保留示例模板与可复现基础设施定义。

---

## 5. 现有与拟议演进区分

| 分类 | 内容 |
| --- | --- |
| **当前已实现（核心基线）** | 自托管 PG 16+ / Supabase 双存储、41 项健康指标同步、云端动态设备能力门控、扫码登录、按需日报与云端优先睡眠汇总、可选无网回放沙箱、HTTP（OAuth 2.1）与 `stdio` MCP、多架构容器编排 |
| **当前工作树已实现（待合入与首发）** | `v0.7.0` 分通道门控发布与安全扫描、白名单容器环境变量、结构化 `sync-health` 与 `mcp-health`、宿主机更新器 `mi-health-link-update.py` |
| **拟议规划（详见 [ROADMAP.md](ROADMAP.md)）** | 晨报紧凑渲染与覆盖度解释增强、锻炼恢复时间字段标准化、数据保留期清理与脱敏导出工具、自动化 `gitleaks` 公开 CI 门禁、轻量化只读趋势看板与日历上下文集成评估 |
