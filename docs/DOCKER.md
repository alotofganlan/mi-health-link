# Docker 部署指南（推荐）

`mi-health-link` 提供官方多架构容器镜像（`linux/amd64`、`linux/arm64`），开箱包含：

- **非 root 最小化镜像**（UID/GID `10001`、多阶段构建、无开发工具链、内置 `/health` 健康检查）；
- **终端扫码登录小米账号**（默认二维码扫码，免输密码、大幅减少风控拦截，同时支持 `--password`）；
- **云端动态设备能力门控**（根据你实际绑定的小米手环/手表自动跳过不支持的硬件专属指标，无需手工维护设备型号表）；
- **一体化自托管编排**（PostgreSQL 16 最小权限应用角色 + `mcp` 服务 + 15 分钟自动增量同步守护进程 `sync`，可选 `--profile keycloak` 一键启用自托管 OAuth 2.1）。

---

## 一、4 步快速部署（Docker Compose + PostgreSQL）

### 1. 准备配置

```bash
git clone https://github.com/alotofganlan/mi-health-link.git
cd mi-health-link
cp .env.example .env
chmod 600 .env
```

编辑 `.env`，至少填入以下 PostgreSQL 密码与 MCP 访问配置（留空 Supabase 相关项即可完全免 Supabase 运行）：

```env
STORAGE_BACKEND=postgres
POSTGRES_ADMIN_PASSWORD=请替换为高强度管理员密码
POSTGRES_APP_PASSWORD=请替换为高强度应用角色密码
XIAOMI_REGION=cn
```

如需通过公网 HTTPS 接入 ChatGPT / 远程 MCP 客户端，再补充 OAuth 配置（详见 [免 Supabase 自托管指南](SELF_HOSTED_POSTGRES_OAUTH.md)）：

```env
MCP_PUBLIC_URL=https://health.example.com/mcp
MCP_OAUTH_ISSUER_URL=https://auth.example.com/realms/mi-health-link
MCP_OAUTH_JWKS_URL=https://auth.example.com/realms/mi-health-link/protocol/openid-connect/certs
MCP_OAUTH_AUDIENCE=https://health.example.com/mcp
MCP_ALLOWED_SUBJECT=你的单用户主体-UUID
```

### 2. 启动 PostgreSQL（自动建表与最小权限角色）

```bash
docker compose up -d postgres
```

首次启动会自动执行 `migrations/00000000_postgres_bootstrap.sql` 和最小权限应用角色初始化脚本。

### 3. 终端扫码登录小米账号

```bash
docker compose run --rm mcp login
```

终端会直接打印二维码（并附带备用登录链接）：
- 用手机上的**小米账号 / 米家 App 扫一扫**确认即可完成登录；
- 凭据会以 `0600` 权限自动保存到持久化卷 `/data/xiaomi-credentials.json`，并在后续由 `passToken` 自动无感续期；
- 登录后会自动识别你绑定的小米穿戴设备及硬件能力；
- 如需账号密码登录，可改用 `docker compose run --rm mcp login --password`。

随时可核对云端识别到的绑定设备与自动门控策略：

```bash
docker compose run --rm mcp devices
```

### 4. 启动初始化同步、定时同步与 MCP 服务

```bash
# 可选：首次拉取历史数据（睡眠 365 天、经期全历史、其余 30 天）
docker compose run --rm mcp discover

# 启动 MCP 服务（仅监听 127.0.0.1:8765）与每 15 分钟自动增量同步
docker compose up -d mcp sync
```

验证服务健康状态：

```bash
curl -fsS http://127.0.0.1:8765/health
docker compose ps
```

> **反向代理**：`mcp` 默认只绑定 `127.0.0.1:8765`，不会直接暴露明文端口到公网。请使用 Caddy、Nginx 或 Traefik 反代并提供 HTTPS（参考 [deploy/self-hosted/Caddyfile.example](../deploy/self-hosted/Caddyfile.example)）。

---

## 二、可选：一键启用自托管 Keycloak OAuth 2.1

如需给 ChatGPT 或远程 MCP 客户端提供完整 OAuth 2.1 授权，在 `.env` 中补充 `KEYCLOAK_DB_PASSWORD`、`KEYCLOAK_ADMIN_PASSWORD`、`KEYCLOAK_PUBLIC_URL` 后执行：

```bash
docker compose --profile keycloak up -d
```

---

## 三、本机 MCP 客户端直连（`stdio` 模式，无需公网域名与 OAuth）

在 Claude Desktop、Cursor、Kettu 等支持本地 `stdio` MCP 的客户端中，可以直接使用容器运行 `stdio` 模式（确保 PostgreSQL 已运行且已完成扫码登录）：

```bash
docker run -i --rm \
  --read-only \
  --cap-drop=ALL \
  --security-opt=no-new-privileges:true \
  --network mi-health-link_default \
  -v mi-health-link_mi_health_data:/data \
  -e STORAGE_BACKEND=postgres \
  -e DATABASE_URL="postgresql://mi_health_app:你的密码@postgres:5432/mi_health_link" \
  ghcr.io/alotofganlan/mi-health-link:latest stdio
```

---

## 四、镜像命令与环境变量一览

| 命令 | 说明 |
| --- | --- |
| `mcp` | 启动 Streamable HTTP MCP 服务（默认命令，监听 `0.0.0.0:8765`） |
| `stdio` | 启动本地 `stdio` MCP 服务 |
| `login` | 扫码登录小米账号（支持 `--password` 切回密码登录） |
| `devices` | 查看绑定穿戴设备、动态硬件能力与自动跳过的指标 |
| `discover` | 首次发现健康指标并回填初始历史 |
| `auto-sync` | 手动执行一次增量同步 |
| `sync-loop` | 容器内周期同步守护进程（默认每 `900` 秒同步最近 `24` 小时，优雅响应 `SIGTERM`） |
| `init-db` | 幂等初始化外部 PostgreSQL 表结构 |
| `show-config` | 打印脱敏后的运行配置 |

| 环境变量 | 默认值 | 说明 |
| --- | --- | --- |
| `MI_HEALTH_IMAGE` | `ghcr.io/alotofganlan/mi-health-link:latest` | 容器镜像地址（本地开发可搭配 `docker compose build`） |
| `SYNC_INTERVAL_SECONDS` | `900` | `sync-loop` 同步间隔秒数（最低 `60`） |
| `SYNC_RECENT_WINDOW_HOURS` | `24` | 每次增量同步回看小时数 |
| `MCP_PORT` | `8765` | 宿主机 `127.0.0.1` 映射端口 |
| `TZ` | `Asia/Shanghai` | 容器时区 |

---

## 五、容器安全设计

默认 `docker-compose.yml` 与镜像遵循生产最小权限原则：
- **非 root 运行**：固定 `mihealth`（`10001:10001`），`/data` 权限 `0700`；
- **只读根文件系统**：`read_only: true` + 仅挂载受限 `noexec,nosuid` `/tmp` 内存盘；
- **零额外内核权限**：`cap_drop: [ALL]` + `no-new-privileges:true` + `init: true`；
- **最小权限数据库账号**：应用容器仅使用 `mi_health_app` 角色，不持有 `postgres` 超级管理员凭据；
- **供应链透明**：CI 发布多架构镜像时自动附带 OCI 元数据、SBOM 与构建来源证明（Attestation）。

---

<details>
<summary><strong>进阶可选（仅限绑定了皮肤温度手表的用户）：1:1 复现小米 App 原生皮温排卵模型</strong></summary>

绝大多数用户（包括所有手环和无皮温传感器的手表）**完全不需要任何 APK**，普通经期日历预测、每日睡眠官方评分、全部 40+ 项指标与皮温趋势曲线在默认镜像里均开箱可用。

只有当你运行 `docker compose run --rm mcp devices` 看到 `"supports_skin_temperature": true`（例如 Xiaomi Watch S4），且希望排卵日与小米运动健康 App 本地神经网络结果逐日一致时，才需要按以下步骤自行构建并只读挂载自备合法 APK：

1. 在 `.env` 中设置：
   ```env
   INSTALL_EXTRAS=menstrual-replay
   MI_HEALTH_MENSTRUAL_APK=/apk/xiaomi-fitness.apk
   ```
2. 在本地构建带可选回放依赖的镜像：
   ```bash
   docker compose build
   ```
3. 在 `docker-compose.override.yml` 中将你自备的兼容版本 APK 只读挂载给 `mcp` 和 `sync` 容器：
   ```yaml
   services:
     mcp:
       volumes:
         - /path/to/your/xiaomi-fitness.apk:/apk/xiaomi-fitness.apk:ro
     sync:
       volumes:
         - /path/to/your/xiaomi-fitness.apk:/apk/xiaomi-fitness.apk:ro
   ```

</details>
