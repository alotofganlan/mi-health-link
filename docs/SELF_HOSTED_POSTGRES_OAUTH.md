# 免 Supabase 自托管指南：PostgreSQL + 本地 stdio / Keycloak 远程 OAuth

本指南说明如何在**不依赖 Supabase** 的情况下部署 `mi-health-link`，涵盖：

1. 使用标准 **PostgreSQL 16+**（独立建表，不依赖 Supabase 角色或 RLS）替代 Supabase 数据存储；
2. 通过 **本地 `stdio`** 直接在本地 MCP 客户端运行；
3. 通过自托管 **Keycloak** 提供远程 OAuth 2.1 / OIDC 授权（复用 RS256/ES256 JWT + JWKS 校验与单用户 `MCP_ALLOWED_SUBJECT` 限制，**远程 HTTP 模式始终强制鉴权，无法关闭**）；
4. 从已有 Supabase 实例**只读迁移**到自托管 PostgreSQL、执行自动化一致性核验，以及停写、备份与受控回退步骤。

> 兼容性说明：现有仅配置 `SUPABASE_URL` / `SUPABASE_SERVICE_ROLE_KEY` 与 `SUPABASE_AUTH_*` 的老部署无需修改任何环境变量，默认继续走原 Supabase 模式。

---

## 1. 存储后端选择规则（`STORAGE_BACKEND`）

| `STORAGE_BACKEND` | 行为 |
| --- | --- |
| `auto`（默认，未设置时） | 若已配置 `SUPABASE_URL` + `SUPABASE_SERVICE_ROLE_KEY`，保持兼容优先使用 **Supabase**；否则若已配置 `DATABASE_URL`，自动使用 **PostgreSQL**。 |
| `postgres` | 强制使用 **PostgreSQL**；若缺少 `DATABASE_URL`，**立即报错失败，绝不静默回退到 Supabase**。 |
| `supabase` | 强制使用 **Supabase**（回退/兼容模式）；即使同时存在 `DATABASE_URL` 也不会访问 PostgreSQL。 |

---

## 2. 准备自托管 PostgreSQL（区分迁移账号与最小权限运行账号）

### 2.1 权限分离原则（禁止应用运行时使用 `postgres` 超级用户）

仓库提供了开箱即用的自托管编排模板：

- [deploy/self-hosted/docker-compose.yml](../deploy/self-hosted/docker-compose.yml)
- [deploy/self-hosted/postgres-init/02_app_role.sh](../deploy/self-hosted/postgres-init/02_app_role.sh)
- [deploy/self-hosted/keycloak/mi-health-link-realm.json](../deploy/self-hosted/keycloak/mi-health-link-realm.json)
- [deploy/self-hosted/Caddyfile.example](../deploy/self-hosted/Caddyfile.example)

数据库角色应严格分为两类：

1. **建表 / 迁移账号（仅在初始化与一次性迁移时使用）**：
   - 必须为目标库 20 张表的 **表/Schema 所有者（table owner，例如执行 `00000000_postgres_bootstrap.sql` / `init-db` 的建表角色，或其成员/管理角色）**，并具备建表权限（若运行 `init-db`）及全部 20 张表的读写与 `UPDATE` 权限（含 `morning_context_snapshots` 幂等重导）；
   - 原因：迁移工具为保证**事务原子性**（中途失败回滚时不推进自增序列），使用 `LOCK TABLE ... IN ACCESS EXCLUSIVE MODE` 与 `ALTER TABLE ... ALTER COLUMN id RESTART WITH ...`（而非非事务的 `setval()`），PostgreSQL 要求执行该语句的角色拥有对应表/自增序列的所有权（仅授予序列 `USAGE, SELECT, UPDATE` 权限不足以执行 `RESTART`）；
   - 若不想使用 `postgres` 超级用户执行迁移，可创建一个普通非超级用户作为建表/迁移角色（`NOSUPERUSER`），由该角色执行建表并持有表所有权，再授予最小权限运行账号 `mi_health_app` 业务读写权限；
   - 迁移结束后应撤销临时迁移凭据或仅保存在离线维护凭据中，**不要**写入常驻服务的 `.env`。
2. **运行时最小权限应用账号（`mi_health_app`，写入常驻 `.env` 的 `DATABASE_URL`）**：
   - `02_app_role.sh` 创建的非超级用户、非表所有者角色（`NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT`）；
   - 无 `CREATE TABLE` 权限、无表/序列所有权（不能执行 `ALTER TABLE ... RESTART` / `ALTER SEQUENCE ... RESTART` 或序列 `UPDATE`）、对 `morning_context_snapshots` 仅有只追加 `SELECT, INSERT`（无 `UPDATE`/`DELETE`）权限，仅授予业务表所需读写及 `get_morning_heart_rate_daily` 执行权限。

另外，`migrations/00000000_postgres_bootstrap.sql` 复用原有 20 张表、触发器（`keep_latest_device_unlock`）与 SQL 函数（`get_morning_heart_rate_daily`），不包含 `anon`/`authenticated`/`service_role` 等 Supabase 专属角色语句；PostgreSQL（`127.0.0.1:5432`）、Keycloak（`127.0.0.1:8080`）和 MCP（`127.0.0.1:8765`）均仅绑定本机回环地址。

### 2.2 已有自建 PostgreSQL 手工建表

如果使用已有的 PostgreSQL 14+ 实例，请先使用管理/迁移账号创建独立数据库并初始化表结构（通过环境变量传递连接串，**避免在命令行参数直接明文传密钥**）：

```bash
# 方式一：psql 直接执行独立建表 SQL
PGPASSWORD="$POSTGRES_ADMIN_PASSWORD" psql -h 127.0.0.1 -U postgres -d mi_health_link \
  -f migrations/00000000_postgres_bootstrap.sql

# 方式二：通过环境变量运行 CLI 幂等初始化表结构（优先读取 MIGRATION_DATABASE_URL，否则回退 DATABASE_URL）
MIGRATION_DATABASE_URL="$MIGRATION_DATABASE_URL" .venv/bin/mi-health-link init-db
```

建表完成后，再按 `deploy/self-hosted/postgres-init/02_app_role.sh` 创建并授权最小权限应用账号 `mi_health_app`，在运行环境的 `.env`（权限 `600`）中仅配置该最小权限账号：

```dotenv
STORAGE_BACKEND=postgres
DATABASE_URL=postgresql://mi_health_app:<STRONG_APP_PASSWORD>@127.0.0.1:5432/mi_health_link
XIAOMI_REGION=cn
XIAOMI_CREDENTIALS_FILE=./xiaomi-credentials.json
```

验证脱敏配置状态（不会输出 DSN 或密钥）：

```bash
.venv/bin/mi-health-link show-config
```

---

## 3. 模式 A：本地 `stdio` MCP（无需公网 HTTPS 或 OAuth）

当你只在本机客户端（例如桌面 MCP Host / 本地 CLI Agent）使用且不暴露 HTTP 端口时，可以直接通过标准输入输出启动（使用 `chmod 600` 的 `.env` 或受保护环境注入 `DATABASE_URL`）：

```bash
.venv/bin/mi-health-link-mcp --transport stdio
```

也可在 `.env` 中设置 `MCP_TRANSPORT=stdio`。`stdio` 模式仅通过本地进程管道通信，不监听网络端口，也不要求配置 `MCP_PUBLIC_URL`、`MCP_OAUTH_*` 或任何 `SUPABASE_*` 变量；所有日志均写往 `stderr`，保持 `stdout` 纯净用于 JSON-RPC。

---

## 4. 模式 B：远程自托管 OAuth（推荐 Keycloak）

远程 HTTP 模式（默认 `--transport http` / `MCP_TRANSPORT=http`）**始终强制 OAuth JWT 鉴权**，不提供关闭远程鉴权的开关。服务端会自动暴露：

- `GET /.well-known/oauth-protected-resource/mcp`（RFC 9728 资源发现，指向 `MCP_OAUTH_ISSUER_URL`）；
- `POST /mcp`（强制校验 `Authorization: Bearer <JWT>`，任一校验失败直接拒绝且不访问数据库）。

### 4.1 导入并调整 Keycloak Realm

1. 复制 `deploy/self-hosted/keycloak/mi-health-link-realm.json`，将：
   - `included.custom.audience` 中的 `https://health.example.com/mcp` 改为你真实的 `MCP_PUBLIC_URL`；
   - `clients[].redirectUris` 核对为你实际使用的显式 HTTPS 回调地址（模板默认仅包含 ChatGPT 官方 HTTPS 回调，**不要在生产保留通配 `localhost` 回调**）。
2. 启动 PostgreSQL 与 Keycloak（或使用已有 Keycloak 实例导入该 Realm）：
   - Realm 默认禁用自助注册（`registrationAllowed: false`）、启用暴力破解保护、客户端关闭 `fullScopeAllowed`、强制 PKCE `S256`、使用 `RS256` 签名；
   - `mcp-health-audience` Client Scope 会自动在 Access Token 中写入 `aud = <MCP_PUBLIC_URL>`；`openid` 为 OIDC 协议内置 scope，确保授权请求包含 `openid`（如需要额外细粒度 scope，可在 Keycloak 中新增对应 Client Scope 并同步填写到 `MCP_REQUIRED_SCOPES`）。
3. 如果需要让 ChatGPT 通过 **Dynamic Client Registration (DCR)** 自动注册客户端，请在 Keycloak Realm Settings → Client Registration 中按官方文档配置受控 DCR 策略，并确认 `mcp-health-audience` 位于 `defaultDefaultClientScopes` 中，使动态注册的客户端同样签发正确的 `aud`。
4. 在 Keycloak `mi-health-link` Realm 中创建**仅你本人使用的单个用户**，复制该用户的 **User ID（UUID）** 作为 `MCP_ALLOWED_SUBJECT`。

### 4.2 配置 `.env` 并启动远程 MCP

```dotenv
STORAGE_BACKEND=postgres
DATABASE_URL=postgresql://mi_health_app:<STRONG_APP_PASSWORD>@127.0.0.1:5432/mi_health_link

MCP_TRANSPORT=http
MCP_PUBLIC_URL=https://health.example.com/mcp
MCP_HOST=127.0.0.1
MCP_PORT=8765

MCP_OAUTH_ISSUER_URL=https://auth.example.com/realms/mi-health-link
MCP_OAUTH_JWKS_URL=https://auth.example.com/realms/mi-health-link/protocol/openid-connect/certs
MCP_OAUTH_AUDIENCE=https://health.example.com/mcp
MCP_ALLOWED_SUBJECT=<KEYCLOAK_USER_UUID>
MCP_REQUIRED_SCOPES=openid
```

说明：

- 无需设置任何 `SUPABASE_*` 环境变量；
- 使用外部自托管授权服务时，本地 `/oauth/consent` 会返回 `404`（登录与授权确认由 Keycloak 自身页面完成）；
- `JWTTokenVerifier` 会自动忽略 Keycloak JWKS 中的 `use="enc"` 加密密钥，仅接受 `use="sig"` 的 `RS256` / `ES256` 签名密钥（拒绝 `HS256` 与 `none`），并校验签名、`iss`、`aud`（支持字符串或数组）、`exp`、`sub == MCP_ALLOWED_SUBJECT` 与全部 `MCP_REQUIRED_SCOPES`。

### 4.3 反向代理与冒烟检查

参考 `deploy/self-hosted/Caddyfile.example` 为 `health.example.com` 和 `auth.example.com` 配置 HTTPS 后验证：

```bash
curl --fail https://health.example.com/health
curl --fail https://health.example.com/.well-known/oauth-protected-resource/mcp
curl -i -X POST https://health.example.com/mcp -H 'Content-Type: application/json' -d '{}'
# 预期：/mcp 未携带合法 JWT 时返回 401 且包含 WWW-Authenticate resource_metadata
```

---

## 5. 从只读 Supabase 迁移到 PostgreSQL、核验与回退

### 5.1 迁移前提、停写与备份

- **源库只读**：迁移工具**严格只对源 Supabase 发起 HTTP `GET` 请求**，不会修改或删除源库记录；
- **必须使用表所有者迁移账号**：最小权限运行时账号 `mi_health_app` 不是表/序列所有者，没有 `CREATE TABLE`、`LOCK TABLE ... ACCESS EXCLUSIVE`、`ALTER TABLE ... ALTER COLUMN id RESTART WITH ...` 以及 `morning_context_snapshots` 的 `UPDATE` 权限，因此迁移必须使用拥有这些表的独立建表/迁移账号（通过环境变量 `MIGRATION_DATABASE_URL` 提供；普通非超级用户只要是表所有者即可），切勿为图省事把运行时 `mi_health_app` 提权或改成表所有者；
- **避免命令行带密钥**：不要在命令行参数中直接传入 `--source-key` 或 `--target-dsn`（会出现在进程列表 `ps` 和 shell 历史中）。请统一写入 `chmod 600` 的临时迁移环境文件，通过环境变量 `SUPABASE_URL`、`SUPABASE_SERVICE_ROLE_KEY`、`MIGRATION_DATABASE_URL` 注入；
- **停写与备份**：正式切换前请先停止所有写入入口并留存备份：
  1. 停止定时同步与 MCP 服务，防止迁移期间源库继续产生新数据：
     ```bash
     systemctl --user stop mi-health-link-auto-sync.timer mi-health-link-auto-sync.service
     systemctl --user stop mi-health-link-nightscout-sync.timer mi-health-link-nightscout-sync.service
     systemctl --user stop mi-health-link-mcp.service
     ```
  2. 对已有目标 PostgreSQL（如非空）与源 Supabase 先做备份（例如 `pg_dump -Fc` 保存至受保护目录并设置权限 `600`；Supabase 侧可在 Dashboard 确认快照/备份可用）。
- **事务原子性与幂等性**：迁移写入与自增列重置（`ALTER TABLE ... ALTER COLUMN id RESTART WITH ...`）均在单个 PostgreSQL 事务中执行，中途出现网络失败、分页提前截断或约束冲突时会自动完整回滚（行数据与序列均恢复原状）；重复执行按主键幂等覆盖并重置自增列。

### 5.2 先执行只读 Dry-Run

将迁移凭据放入受保护文件 `.env.migrate`（`chmod 600 .env.migrate`，包含 `SUPABASE_URL`、`SUPABASE_SERVICE_ROLE_KEY`、`MIGRATION_DATABASE_URL`），在子 shell 中加载后执行：

```bash
(
  set -a
  . ./.env.migrate
  set +a
  .venv/bin/mi-health-link migrate-postgres --dry-run
)
```

### 5.3 执行迁移并自动核验

```bash
(
  set -a
  . ./.env.migrate
  set +a
  .venv/bin/mi-health-link migrate-postgres --page-size 500
)
```

也可以随时单独运行只读一致性核验（校验行数、时间上下界与首尾抽样逐字段及 JSONB 类型保真；不一致时仅报告表名、行号和列名，**不输出原始敏感字段值**）：

```bash
(
  set -a
  . ./.env.migrate
  set +a
  .venv/bin/mi-health-link migrate-postgres --verify-only
)
```

退出码为 `0` 且 JSON 输出中 `"ok": true` 表示全部表核验通过。迁移完成后请及时删除或离线归档 `.env.migrate`。

### 5.4 正式切换与回退（含新增数据未回传风险说明）

#### 切换到 PostgreSQL

1. 确认所有写入服务仍处于停止状态，且最后一次 `migrate-postgres --verify-only` 返回 `"ok": true`；
2. 在常驻 `.env` 中设置 `STORAGE_BACKEND=postgres` 与最小权限应用账号 `DATABASE_URL=postgresql://mi_health_app:...@127.0.0.1:5432/mi_health_link`（确认不是 `postgres` 超级用户也不是迁移账号）；
3. 启动 MCP 与定时同步服务并执行检查：
   ```bash
   .venv/bin/mi-health-link show-config
   systemctl --user start mi-health-link-mcp.service
   systemctl --user start mi-health-link-auto-sync.timer
   curl --fail http://127.0.0.1:8765/health
   ```
4. 完成实测查询、同步与晨报验证后再评估停用 Supabase。

#### 回退到原 Supabase 模式与数据风险提示

> **重要风险提示**：迁移工具对源 Supabase 严格只读，**但切换至 PostgreSQL 并恢复写入后，所有写入 PostgreSQL 的新增记录（新的同步数据、手机位置/解锁记录、晨报投递与不可变快照、Nightscout 血糖等）都不会自动回传到 Supabase**。直接切回 Supabase 会导致切回后看不到切换窗口期间新产生的记录，必须按以下受控步骤处理：

1. 先停止所有写入服务（`mi-health-link-auto-sync.timer`、`mi-health-link-nightscout-sync.timer`、`mi-health-link-mcp.service`）；
2. 对当前 PostgreSQL 执行备份（`pg_dump -Fc`），保留切换期间新增数据以便审计或人工补录；
3. 评估切回窗口内的新增数据处置方式：
   - 常规小米健康指标可在切回 Supabase 后通过 `mi-health-link-auto-sync` / `backfill_health_data` 重新拉取该时间窗补齐；
   - 仅存于本地数据库的记录（如 `device_presence`、`wake_report_deliveries`、`morning_context_snapshots`、同步任务历史）不会由小米云重放，如需保留须在切回前从 PostgreSQL 备份手工导出对账；
4. 在 `.env` 中将 `STORAGE_BACKEND=supabase`（确认保留原有 `SUPABASE_URL` / `SUPABASE_SERVICE_ROLE_KEY` 与 `SUPABASE_AUTH_*`）；
5. 通过 `.venv/bin/mi-health-link show-config` 确认 `"storage_backend": "supabase"`，然后重新启动 `mi-health-link-mcp.service` 与定时同步服务，并验证读取与同步正常。
