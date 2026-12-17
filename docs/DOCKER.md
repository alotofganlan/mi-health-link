# Docker 部署指南（自托管 PostgreSQL 优先）

`mi-health-link` 提供多架构容器镜像构建与生产化编排（`linux/amd64`、`linux/arm64`），遵循**自托管 PostgreSQL 优先**原则，开箱包含：

- **非 root 最小化镜像**：固定 UID/GID `10001`、多阶段构建、只读根文件系统、无编译工具链、内置 `/health` 健康检查；
- **终端二维码扫码登录**：默认二维码扫码登录小米账号，减少密码风控拦截，同时保留 `--password` 方式；
- **云端动态设备能力门控**：依据绑定手环/手表的云端能力自动跳过硬件不支持的指标，无需手工维护型号表，默认**无需任何 APK**；
- **一体化自托管编排**：默认内置 PostgreSQL 16（自动初始化 20 张表与最小权限角色 `mi_health_app`）+ `mcp` 服务 + 15 分钟自动增量同步守护进程 `sync`，可选 `--profile keycloak` 启用自托管 OAuth 2.1。

> **先选模式再动手**：
> - **模式 1（默认推荐）**：Docker Compose 内置本地自托管 PostgreSQL 16（支持本机 `stdio` 或远程 Keycloak OAuth）；
> - **模式 2**：连接你已有的**远程 / 外部自托管 PostgreSQL**（14+/16+）；
> - **模式 3**：兼容既有 **Supabase** 托管后端（可选兼容路径）。
>
> 版本升级与容器更新策略由单独维护的 `docs/UPDATES.md` 覆盖；数据备份与灾难恢复请见 [备份与恢复指南](BACKUP_AND_RESTORE.md)。

---

## 一、模式 1：Docker Compose 内置本地自托管 PostgreSQL（默认推荐）

### 1. 准备配置

```bash
git clone https://github.com/alotofganlan/mi-health-link.git
cd mi-health-link
cp .env.example .env
chmod 600 .env
```

编辑 `.env`，至少填入 PostgreSQL 强密码与小米账号区域（完全无需填写任何 `SUPABASE_*` 变量）：

```dotenv
STORAGE_BACKEND=postgres
POSTGRES_ADMIN_PASSWORD=<请替换为高强度管理员密码>
POSTGRES_APP_PASSWORD=<请替换为高强度应用角色密码>
XIAOMI_REGION=cn
```

如需通过公网 HTTPS 接入 ChatGPT 或远程 MCP 客户端，再补充远程 OAuth 配置（详见 [免 Supabase 自托管指南](SELF_HOSTED_POSTGRES_OAUTH.md)）：

```dotenv
MCP_PUBLIC_URL=https://health.example.com/mcp
MCP_OAUTH_ISSUER_URL=https://auth.example.com/realms/mi-health-link
MCP_OAUTH_JWKS_URL=https://auth.example.com/realms/mi-health-link/protocol/openid-connect/certs
MCP_OAUTH_AUDIENCE=https://health.example.com/mcp
MCP_ALLOWED_SUBJECT=<你的单用户主体-UUID>
MCP_REQUIRED_SCOPES=openid
```

> **镜像版本与首发前验证说明**：`docker-compose.yml` 默认将应用镜像固定到稳定发布标签 **`ghcr.io/alotofganlan/mi-health-link:0.7.0`**（绝不使用浮动 `:latest` 或 `:main`，避免上游变动意外覆盖生产环境）。**在 `v0.7.0` 正式发布推送至 GHCR 之前，远端尚无 `0.7.0` 镜像**；请先执行 `docker compose build` 从源码构建本地镜像，并在后续 `docker compose up` / `run` 中显式加上 `--pull never` 完成本地验证。
>
> **默认镜像不含任何 APK**：容器镜像默认已预装离线回放所需的 Python 依赖（`unicorn`、`pyelftools`），但**绝不内置任何小米 APK 或 `.so` 二进制**（未配置 `MI_HEALTH_MENSTRUAL_APK` 时完全休眠）。如需构建不含回放依赖的精简本地镜像，可在构建时指定 `INSTALL_EXTRAS=none`。

### 2. 启动 PostgreSQL（自动建表与最小权限角色）

若在 `v0.7.0` 正式发布前从源码验证，先构建本地镜像（正式发布后可直接拉取远端固定标签，无需执行 `build` 与 `--pull never`）：

```bash
docker compose build
```

启动内置 PostgreSQL 16：

```bash
docker compose up -d postgres
```

首次启动会自动执行：
1. `migrations/00000000_postgres_bootstrap.sql`（创建 20 张核心表、触发器与统计函数）；
2. `deploy/self-hosted/postgres-init/02_app_role.sh`（创建非超级用户最小权限角色 `mi_health_app`，避免应用持有 `postgres` 超级管理员凭据）。

### 3. 终端扫码登录小米账号并核对设备能力

```bash
# 正式发布后可直接运行：docker compose run --rm mcp login
# 首发前本地源码构建验证请加 --pull never：
docker compose run --rm --pull never mcp login
```

终端会直接打印二维码（并附带备用确认链接）：
- 用手机上的**小米账号 / 米家 App 扫一扫**确认即可完成登录；
- 会话凭据以 `0600` 权限自动保存到持久化卷 `/data/xiaomi-credentials.json`，后续由 `passToken` 自动续期；
- 登录后会自动探测绑定设备硬件能力；如需改用账号密码登录，执行 `docker compose run --rm --pull never mcp login --password`。

随时可核对云端识别到的绑定设备与自动门控策略（返回内容不含账号密码或设备私密凭据）：

```bash
docker compose run --rm --pull never mcp devices
```

### 4. 首次发现历史并启动 MCP 与定时同步

```bash
# 首次发现可用健康指标并回填初始历史（睡眠 365 天、经期全历史、其余 30 天）
docker compose run --rm --pull never mcp discover

# 启动 MCP 服务（仅监听 127.0.0.1:8765）与每 15 分钟自动增量同步
docker compose up -d --pull never mcp sync
```

验证服务健康与运行配置（`show-config` 仅输出脱敏状态，不泄露密码）：

```bash
curl -fsS http://127.0.0.1:8765/health
docker compose run --rm --pull never mcp show-config
docker compose ps
```

> **反向代理**：`mcp` 默认只映射 `127.0.0.1:8765`，不会把明文 HTTP 端口直接暴露到公网。远程接入请通过 Caddy、Nginx 或 Traefik 终结 TLS（参考 [deploy/self-hosted/Caddyfile.example](../deploy/self-hosted/Caddyfile.example)）。

### 5. 可选：一键启用自托管 Keycloak OAuth 2.1

如需给 ChatGPT 或远程 MCP 客户端提供完整自托管 OAuth 2.1 / OIDC 授权，先按 [免 Supabase 自托管指南 — Keycloak 配置](SELF_HOSTED_POSTGRES_OAUTH.md#41-导入并调整-keycloak-realm) 核对 `deploy/self-hosted/keycloak/mi-health-link-realm.json` 中的域名与回调地址，在 `.env` 中补充 `KEYCLOAK_DB_PASSWORD`、`KEYCLOAK_ADMIN_PASSWORD`、`KEYCLOAK_PUBLIC_URL` 后执行：

```bash
docker compose --profile keycloak up -d
```

---

## 二、模式 2：连接远程或外部自托管 PostgreSQL

如果你已经拥有独立维护的 PostgreSQL 14+/16+（例如同机已有实例、内网数据库服务器或独立托管 PostgreSQL），无需启用 Compose 内置的 `postgres` 容器：

1. **使用建表 / 管理账号幂等初始化表结构**（通过 `MIGRATION_DATABASE_URL` 传入，**不要**把管理账号写入常驻运行环境；首发前使用本地构建镜像时请附加 `--pull=never`）：
   ```bash
   docker run --rm --pull=never \
     --read-only --cap-drop=ALL --security-opt=no-new-privileges:true \
     -e STORAGE_BACKEND=postgres \
     -e MIGRATION_DATABASE_URL="postgresql://<ADMIN_OR_OWNER_USER>:<PASSWORD>@<PG_HOST>:5432/mi_health_link?sslmode=require" \
     ghcr.io/alotofganlan/mi-health-link:0.7.0 init-db
   ```
2. **创建最小权限运行角色 `mi_health_app`**：按 [deploy/self-hosted/postgres-init/02_app_role.sh](../deploy/self-hosted/postgres-init/02_app_role.sh) 在目标库中创建非超级用户应用角色并授予 20 张表的最小业务权限（`morning_context_snapshots` 仅授 `SELECT, INSERT`）。
3. **在 `.env` 中配置外部 `DATABASE_URL` 并仅启动应用服务（推荐方式）**：
   在 `.env` 中设置 `STORAGE_BACKEND=postgres` 与最小权限 `DATABASE_URL=postgresql://mi_health_app:<PASSWORD>@<PG_HOST>:5432/mi_health_link?sslmode=require`（若连接宿主机本地 PostgreSQL，可用 `host.docker.internal`，`docker-compose.yml` 已配置 `host-gateway`），然后使用 `--no-deps` 跳过内置 `postgres` 容器：
   ```bash
   # 若首发前从源码验证，先执行：docker compose build
   docker compose run --rm --no-deps --pull never mcp login
   docker compose run --rm --no-deps --pull never mcp discover
   docker compose up -d --no-deps --pull never mcp sync
   ```
   （`v0.7.0` 正式发布后可省略 `--pull never`；如需脱离 Compose 编排，也可以使用标准 `docker run` 挂载 `mi_health_data:/data` 启动 `ghcr.io/alotofganlan/mi-health-link:0.7.0`。）

> **远程库传输安全**：连接非本机 PostgreSQL 时，建议在 `DATABASE_URL` 中显式启用 `sslmode=require`（或 `verify-full`），并在数据库防火墙/安全组仅放行应用主机 IP。

---

## 三、本机 MCP 客户端直连（`stdio` 模式，无需公网域名与 OAuth）

在 Claude Desktop、Cursor、Kettu 等支持本地 `stdio` MCP 的客户端中，无需配置公网域名、HTTPS 或 Keycloak，直接以 `stdio` 启动容器即可（前提：PostgreSQL 已运行且已完成扫码登录）。

先通过 `chmod 600` 的 `.env.stdio` 文件存放 `STORAGE_BACKEND=postgres` 与最小权限 `DATABASE_URL`（避免在客户端明文命令行参数中暴露数据库密码；首发前本地构建镜像可加上 `--pull=never`）：

```bash
docker run -i --rm --pull=never \
  --read-only \
  --cap-drop=ALL \
  --security-opt=no-new-privileges:true \
  --tmpfs /tmp:size=64m,noexec,nosuid \
  --network mi-health-link_default \
  --env-file /path/to/.env.stdio \
  -e XIAOMI_CREDENTIALS_FILE=/data/xiaomi-credentials.json \
  -v mi-health-link_mi_health_data:/data \
  ghcr.io/alotofganlan/mi-health-link:0.7.0 stdio
```

如果连接外部/远程 PostgreSQL，去掉 `--network mi-health-link_default` 并将 `.env.stdio` 中的 `DATABASE_URL` 指向对应地址即可。`stdio` 模式下全部日志均写往 `stderr`，`stdout` 仅承载 JSON-RPC 帧。

---

## 四、模式 3：兼容既有 Supabase 后端（可选托管）

如果你已经按照 [Supabase 从零部署指南](../DEPLOYMENT.md) 运行 Supabase 项目，或偏好继续使用 Supabase 托管 PostgreSQL 与 Supabase Auth OAuth 2.1，也可以直接使用本镜像并通过 `--no-deps` 跳过内置 `postgres`：

1. 在 `.env` 中显式设置 `STORAGE_BACKEND=supabase`，填写 `SUPABASE_URL`、`SUPABASE_SERVICE_ROLE_KEY`、`SUPABASE_AUTH_*`、`SUPABASE_PROJECT_URL`、`SUPABASE_PUBLISHABLE_KEY` 与 `MCP_ALLOWED_SUBJECT`（切勿提交 `.env`）；
2. 使用 `docker compose run --rm --no-deps --pull never mcp login` / `discover` 与 `docker compose up -d --no-deps --pull never mcp sync` 启动容器（`v0.7.0` 正式发布后可省略 `--pull never`）；
3. 未来若希望完全脱离 Supabase，可直接通过 `mi-health-link migrate-postgres` 执行只读迁移与一致性核验，详见 [免 Supabase 自托管指南](SELF_HOSTED_POSTGRES_OAUTH.md#5-从只读-supabase-迁移到-postgresql核验与回退)。

---

## 五、镜像命令与环境变量一览

| 命令 | 说明 |
| --- | --- |
| `mcp` | 启动 Streamable HTTP MCP 服务（默认命令，监听 `MCP_HOST:MCP_PORT`） |
| `stdio` | 启动本地 `stdio` MCP 服务（配合 `docker run -i`） |
| `login` | 扫码登录小米账号（支持 `--password` 切回密码登录） |
| `devices` | 查看绑定穿戴设备、动态硬件能力与自动跳过的指标 |
| `discover` | 首次发现健康指标并回填初始历史 |
| `auto-sync` | 手动执行一次增量同步 |
| `sync-loop` | 容器内周期同步守护进程（默认每 `900` 秒同步最近 `24` 小时，优雅响应 `SIGTERM`） |
| `init-db` | 幂等初始化外部 PostgreSQL 表结构 |
| `migrate-postgres` | 从 Supabase 只读迁移到 PostgreSQL 并核验 |
| `show-config` | 打印脱敏后的运行配置 |

| 环境变量 | 默认值 | 说明 |
| --- | --- | --- |
| `STORAGE_BACKEND` | `auto` | 存储后端：`postgres`（推荐）、`supabase` 或 `auto` |
| `MI_HEALTH_IMAGE` | `ghcr.io/alotofganlan/mi-health-link:0.7.0` | 固定版本容器镜像地址（绝不默认 `:latest`；首发前搭配 `docker compose build` + `--pull never`） |
| `INSTALL_EXTRAS` | `menstrual-replay`（Dockerfile 构建默认） | 构建时可选依赖；镜像默认已含回放 Python 依赖但不带任何 APK，传 `none` 可构建不含回放依赖的精简本地镜像 |
| `SYNC_INTERVAL_SECONDS` | `900` | `sync-loop` 同步间隔秒数（最低 `60`） |
| `SYNC_RECENT_WINDOW_HOURS` | `24` | 每次增量同步回看小时数 |
| `MCP_PORT` | `8765` | 宿主机 `127.0.0.1` 映射端口 |
| `TZ` | `Asia/Shanghai` | 容器时区 |

---

## 六、容器安全设计

默认 `docker-compose.yml` 与 `Dockerfile` 遵循生产最小权限原则：

- **固定发布标签**：默认镜像固定为稳定版本标签（`0.7.0`，可进一步钉死 `@sha256:<digest>`），绝不使用浮动 `:latest` 或 `:main`；
- **非 root 运行**：固定 `mihealth`（`10001:10001`），`/data` 与 `/data/state` 权限 `0700`；
- **只读根文件系统**：`read_only: true` + 仅挂载受限 `noexec,nosuid` `/tmp` 内存盘；
- **零额外内核权限与零 Docker Socket**：`cap_drop: [ALL]` + `no-new-privileges:true` + `init: true`，应用容器（`mcp`、`sync`）**绝不挂载** `/var/run/docker.sock`；
- **白名单环境变量隔离**：应用容器不通过 `env_file` 整包加载 `.env`，仅传入明确白名单内的运行时变量，因此 `POSTGRES_ADMIN_PASSWORD`、`KEYCLOAK_*`、`MIGRATION_DATABASE_URL` 等高权限或宿主机变量不会进入 `mcp` / `sync` 容器；
- **最小权限数据库账号**：应用容器仅使用 `mi_health_app` 角色，不持有 `postgres` 超级管理员凭据；
- **仅回环监听与结构化健康检查**：`mcp` 与可选 `keycloak` 仅绑定 `127.0.0.1`，公网必须经由 TLS 反向代理；`mcp` 校验 `/health` JSON 状态，`sync` 通过内置 `sync-health` 执行结构化健康检查；
- **供应链透明**：`.github/workflows/docker.yml` 发布多架构镜像时配置了 OCI 标签、SBOM 与构建来源证明（Attestation）。

---

## 七、备份、恢复与运维

- **定期备份**：升级前和日常运行中务必备份 `postgres_data`（推荐使用 `pg_dump -Fc`）、`mi_health_data` 卷中的 `/data/xiaomi-credentials.json`、`.env` 以及可选的 `keycloak_db_data`。完整脚本与停写恢复流程见 [备份与恢复指南](BACKUP_AND_RESTORE.md)。
- **版本更新**：升级流程与镜像标签切换说明见单独维护的更新机制文档 `docs/UPDATES.md`。

---

## 八、进阶可选：皮温手表原生排卵回放（默认不需要）

绝大多数用户（包括所有手环和无皮肤温度传感器的手表）**完全不需要任何 APK**——全部 41 项健康指标、官方云端每日睡眠评分、每日皮温趋势曲线与日历经期/排卵预测均在默认镜像中开箱可用。

<details>
<summary><strong>仅当绑定设备支持皮肤温度传感器且需要 1:1 复现小米 App 原生皮温排卵模型时展开</strong></summary>

只有当你运行 `docker compose run --rm --pull never mcp devices`（正式发布后可省略 `--pull never`）确认返回 `"supports_skin_temperature": true`（例如 Xiaomi Watch S4），**且**希望排卵日与小米运动健康 App 的本地神经网络结果逐日一致时，才需要挂载你合法获取的兼容版本 APK。

**镜像已默认预装回放 Python 依赖（`unicorn`、`pyelftools`），但绝不内置任何 APK 或 `.so` 二进制**，因此 Docker 用户无需重新安装依赖或重编译镜像，只需两步：

1. 在 `.env` 中指定容器内只读挂载路径：
   ```dotenv
   MI_HEALTH_MENSTRUAL_APK=/apk/xiaomi-fitness.apk
   ```
2. 通过本地 `docker-compose.override.yml` 将自备兼容 APK 只读挂载给 `mcp` 和 `sync` 容器，然后重启服务（切勿将 APK 或覆盖文件提交至 Git）：
   ```yaml
   services:
     mcp:
       volumes:
         - /path/to/your/xiaomi-fitness.apk:/apk/xiaomi-fitness.apk:ro
     sync:
       volumes:
         - /path/to/your/xiaomi-fitness.apk:/apk/xiaomi-fitness.apk:ro
   ```

> **安全与合规边界**：原生回放运行在无外网、禁系统调用的离线 ARM64 Unicorn 沙箱中；所有经期与排卵预测仅供健康记录参考，不用于避孕或医疗诊断。如你在本地自行构建镜像且明确不需要预装回放依赖，可设置 `INSTALL_EXTRAS=none` 后执行 `docker compose build`。

</details>
