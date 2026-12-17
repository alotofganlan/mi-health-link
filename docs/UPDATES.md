# Docker Compose 宿主机自动更新与运维指南

本文档说明 `mi-health-link` 的宿主机安全更新机制、首次安装版本固定策略、可靠健康检查、自有外部 PostgreSQL 适配、与数据库迁移脚本的接口约定，以及每日定时器部署方式。

---

## 一、核心安全与可靠性设计

1. **宿主机纯 Python 标准库实现，零容器提权**：
   - 更新逻辑位于 [deploy/mi-health-link-update.py](../deploy/mi-health-link-update.py)，仅使用宿主机 Python 3.11+ 标准库，无第三方依赖。
   - `mcp` 与 `sync` 容器**绝不挂载 `/var/run/docker.sock`**，不具备控制宿主机 Docker Daemon 的权限。
2. **最小环境变量隔离（防止管理密码进入应用容器）**：
   - [docker-compose.yml](../docker-compose.yml) **不使用 `env_file: .env`** 全量注入，而是对 `mcp` 和 `sync` 采用显式环境变量白名单（`x-app-env`）。
   - `POSTGRES_ADMIN_PASSWORD`、`KEYCLOAK_DB_PASSWORD`、`KEYCLOAK_ADMIN_PASSWORD`、`MIGRATION_DATABASE_URL`、`MI_HEALTH_BACKUP_DATABASE_URL` 以及全部 `MI_HEALTH_UPDATE_*` 配置**绝不会进入 `mcp` 或 `sync` 容器**。
3. **首次安装固定版本，防止 `main` 分支覆盖**：
   - 默认在 [.env.example](../.env.example) 与 [docker-compose.yml](../docker-compose.yml) 中将镜像固定为稳定版本 `ghcr.io/alotofganlan/mi-health-link:0.7.0`，**不使用 `:latest` 或 `:main`**。
   - 若 `.env` 中误配浮动标签（如 `:latest`、`:main`）或非官方仓库镜像，更新脚本将直接**失败关闭（fail-closed）**并拒绝自动更新。
4. **仅替换应用容器，绝不触碰数据库或 Keycloak**：
   - 更新与回滚始终仅针对 `mcp` 和 `sync` 执行 `docker compose up -d --no-deps --no-build --pull never mcp sync`，**绝不更新、重建或重启 `postgres`、`keycloak-db`、`keycloak`**。

---

## 二、首发前本地构建启动（在 `v0.7.0` 镜像发布到 GHCR 之前）

在首个 `v0.7.0` 官方镜像尚未发布到 GHCR 前，请先从当前源码构建本地 `0.7.0` 镜像，再配合 `--pull never` 启动，避免 Docker 尝试拉取远端未发布镜像：

```bash
cp .env.example .env
chmod 600 .env
# 按需填写 .env（内置 PostgreSQL 填写 POSTGRES_ADMIN_PASSWORD / POSTGRES_APP_PASSWORD；
# 外部 PostgreSQL 填写 DATABASE_URL）

# 1. 本地构建并打标为 ghcr.io/alotofganlan/mi-health-link:0.7.0
docker compose build mcp sync

# 2. 内置 PostgreSQL 场景：先启动数据库，再以 --pull never 启动应用
docker compose up -d postgres
docker compose run --rm --pull never mcp login
docker compose up -d --pull never mcp sync

# 若使用自有外部 PostgreSQL（不启动内置 postgres 容器）：
docker compose run --rm --no-deps --pull never mcp login
docker compose up -d --no-deps --pull never mcp sync
```

> **注意 `.env.example` 与 OIDC / PostgreSQL 兼容性**：
> - `.env.example` 中旧版 Supabase 占位项（`SUPABASE_URL`、`SUPABASE_SERVICE_ROLE_KEY`、`SUPABASE_AUTH_*`、`SUPABASE_PROJECT_URL`、`SUPABASE_PUBLISHABLE_KEY`）默认保持注释状态，避免在 `STORAGE_BACKEND=auto` 下误走 Supabase，或用 `SUPABASE_AUTH_AUDIENCE=authenticated` 覆盖 Keycloak/OIDC 默认 `audience`。
> - 使用内置 Compose PostgreSQL 时请保持 `DATABASE_URL` 注释/留空，Compose 会自动拼接最小权限账号 `postgresql://${POSTGRES_APP_USER}:${POSTGRES_APP_PASSWORD}@postgres:5432/mi_health_link`；使用外部 PostgreSQL 时取消注释并填写外部 `DATABASE_URL`（若数据库在宿主机本机，容器内请使用 `host.docker.internal:5432`，不要写 `127.0.0.1`）。

---

## 三、三种更新模式（`MI_HEALTH_UPDATE_MODE`）

在 `.env` 中通过 `MI_HEALTH_UPDATE_MODE` 控制（也可通过 `--mode` 命令行临时覆盖）：

| 模式 | 定时任务（`run --scheduled`）行为 | 手动执行行为 |
| --- | --- | --- |
| `manual` | 不访问 GitHub，直接记录 `outcome=skipped_manual` 并安全退出 | 可运行 `check` 查看可用版本，或由维护人员手工运行 `apply` |
| `notify`（**默认**） | 每天检查官方稳定 Release，校验清单并写入可读状态与日志（可选发 ntfy），**绝不重启或替换容器** | 同左；确认后可手工运行 `apply` |
| `auto` | 每天检查官方稳定 Release；仅当**全部自动更新安全门控全部满足**时，自动备份验证、按摘要拉取、替换 `mcp`/`sync`、健康检查并在失败时自动回滚；不满足条件时降级为通知并拒绝自动更新 | 同左 |

常用宿主机查看与执行命令：

```bash
# 查看最近一次检查/更新的可读状态
python3 deploy/mi-health-link-update.py --compose-dir . status
python3 deploy/mi-health-link-update.py --compose-dir . --json status

# 查看可读通知与更新日志
cat .mi-health-link-updater/update.log

# 手动检查一次官方稳定 Release（不修改任何容器或配置）
python3 deploy/mi-health-link-update.py --compose-dir . check

# 仅执行一次配置 + 数据库 + /data 备份并验证（不更新容器）
python3 deploy/mi-health-link-update.py --compose-dir . backup

# 从已验证备份恢复（可恢复到当前栈或空白目标目录 / 指定数据卷）
python3 deploy/mi-health-link-update.py --compose-dir . restore --backup-dir /path/to/backup
python3 deploy/mi-health-link-update.py --compose-dir . restore --backup-dir /path/to/backup \
  --target-compose-dir /tmp/restore-stack --target-data-dir /tmp/restore-data

# 手动应用已验证的兼容补丁更新（可按需指定 --target-version）
python3 deploy/mi-health-link-update.py --compose-dir . apply
python3 deploy/mi-health-link-update.py --compose-dir . apply --target-version 0.7.1

# 完成人工迁移后，手动应用次版本/主版本升级
python3 deploy/mi-health-link-update.py --compose-dir . apply --allow-non-patch
```

---

## 四、官方 Release 清单与严格信任校验

更新脚本**只接受**官方仓库 `alotofganlan/mi-health-link` 的稳定 GitHub Release（`draft == false` 且 `prerelease == false`，`tag_name` 严格匹配 `vX.Y.Z`），且必须包含唯一同名 release asset：`mi-health-link-update.json`。

### 清单 JSON 契约

```json
{
  "version": "0.7.1",
  "image": "ghcr.io/alotofganlan/mi-health-link",
  "digest": "sha256:0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef",
  "auto_update": true,
  "schema_version": 1
}
```

| 字段 | 类型与校验要求 |
| --- | --- |
| `version` | 必填 `string`，严格 semver `X.Y.Z`，必须与 Release 的 `tag_name == "v" + version` 精确一致 |
| `image` | 必填 `string`，必须精确等于 `ghcr.io/alotofganlan/mi-health-link`（拒绝第三方镜像源） |
| `digest` | 必填 `string`，必须严格匹配 `^sha256:[0-9a-f]{64}$`；拉取后还会核对 `docker image inspect` 的 `RepoDigests` 必须包含 `ghcr.io/alotofganlan/mi-health-link@sha256:...` |
| `auto_update` | 必填 `boolean`；仅显式 `true` 才允许 `auto` 模式自动执行 |
| `schema_version` | 必填正整数 `int >= 1`；必须与当前数据库/部署的 `schema_version` 完全一致（若声明 `min_schema_version` 亦须满足） |
| `requires_migration` / `migrations_required` | 可选 `boolean`；若存在且为 `true`（或非布尔类型），立即阻断更新 |
| `backward_compatible` / `migration_plan` | 若声明 `backward_compatible: false` 或在迁移计划中检测到破坏性/不向后兼容操作（如 `DROP COLUMN`、`DROP TABLE`、`RENAME COLUMN`、`ALTER COLUMN ... TYPE` 等），**同时阻断 `auto` 与手动 `apply`**（不可通过手工参数绕过） |

### 自动更新（`auto` 模式）门控清单（全部满足才执行）

1. 当前 `.env` 的 `MI_HEALTH_IMAGE` 固定在官方稳定 semver 版本（非 `:latest`/`:main`），且 `state.json` 未处于 `manual_intervention_required=true` 暂停门闩状态。
2. **多候选先过滤后按数值 SemVer 选最高兼容版**：优先读取官方 `/releases` 列表（单源回退 `/releases/latest`），过滤草稿、预发布（即使来源将 `prerelease` 错标为 `false`，只要标签或版本含 SemVer 预发布后缀如 `-beta.1`/`-rc.1` 也会显式识别并拒绝）、非严格 SemVer 标签（`main`/`latest`/`sha-*`）、不兼容 Schema 或含破坏性迁移的候选，再按数值 SemVer 选择最高的兼容补丁版本（如在 `0.6.9` 与 `0.6.10` 中直达 `0.6.10`，仅升级一次）。
3. **升级前运行态一致性与恢复前提校验（fail-closed）**：
   - `mcp` 与 `sync` 两个容器当前必须均处于 `running` 状态，且**真实运行完全相同的本地镜像 ID 与当前 `.env` 固定版本**；不一致时记录 `outcome=blocked_runtime_mismatch` 并阻止升级。
   - **数据库与 `/data` 恢复前提必须明确且可验证**：内置 Compose `postgres` 必须运行；外部 PostgreSQL 必须显式配置恢复策略（见第七节，未知或 `shared` 均阻止升级）；`/data` 必须解析为一致的 Compose named volume（如 `mi_health_data:/data`）或位于项目目录之外的隔离宿主机目录（`MI_HEALTH_DATA_DIR`）。任一恢复条件未知、不一致或缺失即在拉取/切换前阻止升级。
4. 目标版本为严格同主次版本的**补丁升级**（`target.major == current.major`、`target.minor == current.minor`、`target.patch > current.patch`）；绝不自动降级，绝不自动跨次版本或主版本。
5. 清单显式声明 `"auto_update": true`、无迁移标记且无破坏性/不向后兼容迁移计划。
6. 当前数据库 `schema_version == manifest.schema_version` 且待执行迁移列表为空。
7. 若镜像包含 `org.opencontainers.image.version` 或 `io.mi-health-link.schema-version` OCI 标签，必须分别匹配清单中的 `version` 与 `schema_version`。

### 本地源码镜像（如 `mi-health-link:prod-local`）的 Opt-in Notify 检测

若当前宿主机运行的是本地自定义标签镜像（如 `MI_HEALTH_IMAGE=mi-health-link:prod-local`），默认情况下更新器仍会以 `PinnedVersionError` 失败关闭。如需在**仅通知/检查**场景下启用新版本提醒，可显式开启 opt-in 开关（默认 `false`）：

- 环境变量：`.env` 中设置 `MI_HEALTH_UPDATE_ALLOW_LOCAL_BUILD_NOTIFY=true`（仅宿主机更新脚本读取，绝不注入应用容器）；
- 或命令行参数：`python3 deploy/mi-health-link-update.py --compose-dir . --allow-local-build-notify check`。

**安全与契约约束**：
- **仅限只读 `notify` / `check`**：读取运行中的 `mcp` 与 `sync` 容器，要求两者均处于 `running`、共享**完全相同的镜像 ID**，且镜像 OCI 标签 `org.opencontainers.image.version` 为严格 semver（`X.Y.Z`）；任一不满足立即失败关闭。
- **不伪装官方仓库**：状态与日志明确输出 `"local_build": true`、`current_image_repo`（保持本地镜像名，绝不伪装成 `ghcr.io/alotofganlan/mi-health-link`）、`current_image_id` 与 `current_version_source: "running_container_oci_version"`；`ineligible_reasons` 包含 `"local_build"` 且 `auto_eligible` 恒为 `false`。
- **禁止绕过官方约束**：拒绝将官方仓库的浮动标签（如 `ghcr.io/alotofganlan/mi-health-link:latest` / `:main`）当作本地构建回退；在 `auto` 模式或 `apply` 命令下即使开启该开关也**依然强制拒绝**，必须先将 `MI_HEALTH_IMAGE` 切换为官方固定版本后才允许自动或手动应用升级。

### 首次发布前的明确状态（官方仓库尚无正式 Release）

在官方仓库尚未发布首个稳定 GitHub Release 前，GitHub `releases/latest` API 会返回 `HTTP 404`。更新脚本会将该场景明确识别为：
- `outcome="no_stable_release"`（`update_available=false`、`ineligible_reasons=["no_stable_release"]`）；
- `check` 与定时 `run` 返回退出码 `0`（不触发误报失败）；`apply` 返回非零退出码 `1`；
- 与其他错误（HTTP `403`/`429`/`5xx`、网络超时、清单 asset `404` 或校验失败）严格区分，后者记录 `outcome="error"` 并返回非零退出码。

任一项校验失败或无法确定时，系统严格**失败关闭**，不会改动 `.env` 或容器。

---

## 五、与迁移脚本的协调接口约定

自动更新器**绝不自动执行数据库迁移**。为了与迁移脚本及后续版本演进无缝衔接，更新器提供三层自上而下、失败关闭的 Schema 与迁移状态接口：

### 接口 1（推荐）：外部迁移检查命令 `MI_HEALTH_MIGRATION_CHECK_CMD`

在 `.env` 中配置迁移脚本或 CLI 的只读状态检查命令（例如指向迁移模块提供的只读状态命令）：

```dotenv
MI_HEALTH_MIGRATION_CHECK_CMD=/path/to/check-migrations --json
```

**调用契约**：
- **入参**：通过环境变量传递 `DATABASE_URL`、`MI_HEALTH_BACKUP_DATABASE_URL`、`MI_HEALTH_SCHEMA_VERSION`（**绝不通过命令行参数传递密码或 DSN**）。
- **退出码**：`0` 表示检查本身成功；非 `0` 一律视为检查失败并阻断更新。
- **标准输出 JSON**（UTF-8 对象）：

```json
{
  "schema_version": 1,
  "pending_migrations": [],
  "migration_required": false
}
```

字段约束：
- `schema_version`（兼容别名 `current_schema_version`）：必填正整数（`int >= 1`）。
- `pending_migrations`：可选，字符串列表（待执行迁移名称）或非负整数计数，默认 `[]`。
- `migration_required`：可选布尔值；若为 `true` 或 `pending_migrations` 非空，则判定存在待执行迁移并阻断更新。

### 接口 2（可选，切换前新镜像探针）：`MI_HEALTH_IMAGE_MIGRATION_CHECK_CMD`

在按摘要拉取并校验新镜像后、修改 `.env` 与替换 `mcp`/`sync` **之前**，更新器可在新镜像内以最小权限只读运行该子命令（使用 `docker compose run --rm --no-deps -T` 并在子进程环境中临时指定新镜像）：

```dotenv
MI_HEALTH_IMAGE_MIGRATION_CHECK_CMD=db-status --json
```

该命令同样遵循上述 JSON 输出契约；若退出码非 `0`、报告待执行迁移，或 `schema_version` 与清单不一致，更新器将在**触碰任何线上容器之前**立即中止。

### 接口 3（内建 PostgreSQL 只读探测，无需额外脚本）

未配置 `MI_HEALTH_MIGRATION_CHECK_CMD` 时，更新器自动通过只读 `psql`（内置 Compose PG 走 `docker compose exec -T postgres psql`，外部 PG 走宿主机 `psql` + `PG*` 环境变量）探测数据库：

1. 优先读取 `public.mi_health_schema_meta` 表中的 `MAX(schema_version)`；
2. 其次读取 `public.schema_migrations` 表的 `schema_version`（或整数 `version`）列，并在存在 `applied` 布尔列时检查未应用迁移数量；
3. 若数据库处于尚未建立迁移元数据表的初始 bootstrap 状态（检测到 `public.health_records`），则要求 `.env` 或 `state.json` 中显式固定正整数 `MI_HEALTH_SCHEMA_VERSION`（默认 `1`）；
4. 若数据库不可达、尚未初始化或元数据非法，一律**失败关闭**。

### 需要迁移版本的人工升级流程

当 `status` 或日志提示 `non_patch_release`、`schema_version_mismatch` 或 `pending_migrations` 时：

1. 先运行 `python3 deploy/mi-health-link-update.py --compose-dir . backup` 创建并验证备份（完整离线加密备份与恢复演练见 [备份与恢复指南](BACKUP_AND_RESTORE.md)）；
2. 停止写入服务：`docker compose stop mcp sync`；
3. 使用独立的表所有者凭据 `MIGRATION_DATABASE_URL`（勿写入常驻 `.env`）运行迁移脚本并核验；
4. 若 `schema_version` 升级（例如 `1 -> 2`），同步更新 `.env` 中的 `MI_HEALTH_SCHEMA_VERSION=2`（或由迁移表自动反映）；
5. 运行 `python3 deploy/mi-health-link-update.py --compose-dir . apply --allow-non-patch` 完成镜像切换与健康校验。

---

## 六、备份验证、并发锁、健康检查与自动回滚

### 1. 并发锁
- 所有检查与更新均通过 `<state_dir>/update.lock` 使用非阻塞排他锁 `fcntl.flock(LOCK_EX | LOCK_NB)` 防止并发执行；锁被占用时返回退出码 `75` 且不覆盖运行中的状态文件。

### 2. 切换前顺序：镜像按摘要校验 → 完整备份与验证 → 服务切换

升级严格执行以下顺序，确保未验证镜像不会触发备份或切换，且未完成完整可恢复备份前绝不修改 `.env` 或容器：

1. **按摘要拉取并校验新镜像**：拉取 `ghcr.io/alotofganlan/mi-health-link:<version>@sha256:<digest>`，核对 `RepoDigests` 与 OCI 版本/Schema 标签（及可选只读 `MI_HEALTH_IMAGE_MIGRATION_CHECK_CMD` 探针）。
2. **创建并验证完整备份**：在 `<state_dir>/backups/<UTC时间戳>-<旧版本>-to-<新版本>-<随机后缀>/`（目录权限 `0700`，文件权限 `0600`；生产环境建议通过 `MI_HEALTH_UPDATE_STATE_DIR` 将状态与备份目录置于 Git 仓库之外）中依次完成：
   - **配置备份与校验**：备份 `.env`、`docker-compose.yml`、可选 `docker-compose.override.yml` 与 `state.json`，逐文件核对字节数 > 0 且 SHA-256 一致。
   - **数据库备份与校验**：
     - 内置 Compose PostgreSQL：在 `postgres` 容器内执行 `pg_dump -Fc` 流式写入宿主机 `db.dump`（保留原始表所有者与 `GRANT`/`REVOKE` ACL，宿主机命令行不含密码）。
     - 自有外部 PostgreSQL：解析 `MI_HEALTH_BACKUP_DATABASE_URL`（或回退 `DATABASE_URL`）为 `PG*` 环境变量传给宿主机 `pg_dump -Fc`（**绝不出现在 `ps` 命令行中**）。
     - 备份验证：强制检查 `db.dump` 非空、包含 `PGDMP` 魔数，并运行 `pg_restore --list` 确认归档 TOC 非空且可读。
   - **`/data` 备份与校验（支持默认 Compose 卷且绝不混入项目目录）**：
     - **默认 Compose named volume（`mi_health_data:/data`）**：自动从运行中 `mcp`/`sync` 的 `Mounts`（或 `docker compose config --format json` / `MI_HEALTH_DATA_VOLUME`）识别实际卷名，使用已验证的本地固定应用镜像启动临时加固容器（`--pull never --network none --read-only --cap-drop ALL --security-opt no-new-privileges:true --user 10001:10001`），以只读方式挂载卷并经 stdout 流式写入 `data.tar.gz`（**不拉取额外 helper 镜像，不挂载也不向项目目录写入任何凭据文件**），随后在宿主机校验压缩包结构、拒绝路径穿越/符号链接并记录逐文件 SHA-256。
     - **显式宿主机 bind 目录（`MI_HEALTH_DATA_DIR`）**：强制校验该目录位于项目 `compose_dir` 与 `state_dir` 之外（拒绝等于、包含或位于 `compose_dir` 内部以及含 `.git`/`docker-compose.yml`/`.env` 的路径），打包并逐文件校验 SHA-256。
   - 仅当配置、数据库与 `/data` 全部校验通过后，才原子写入带 `"complete": true, "recoverable": true` 的 `backup-manifest.json`；任一步失败（含导出失败、零字节产物或写入 `/data` 备份时 `ENOSPC`）立即清理残缺产物、不写入可恢复清单并中止升级。

### 3. 可靠的 `mcp` 与 `sync` 健康检查
- **`mcp`**：检查容器处于 `running` 且 Docker healthcheck 为 `healthy`（探测 `http://127.0.0.1:${MCP_PORT}/health` 返回 HTTP `200` 且 JSON `status == "ok"`），同时由宿主机再次直接 HTTP 探活验证。
- **`sync`**（[deploy/docker-entrypoint.sh](../deploy/docker-entrypoint.sh)）：
  - 启动前先执行 `mi-health-link show-config` 预检，预检失败立即写 `status=failed` 并以非零码退出。
  - 每轮同步通过结构化原子状态文件 `/tmp/sync-health.json` 记录 `pid`、`status`、`in_progress`、`last_exit_code`、`consecutive_failures`、`last_success_at`、`updated_at`，并对单次同步施加 `SYNC_RUN_TIMEOUT_SECONDS` 超时保护。
  - `docker-entrypoint.sh sync-health` 严格校验：进程存活、`status == "ok"`（默认缺少凭据 `waiting_credentials` 也判不健康，除非显式设置 `SYNC_HEALTH_ALLOW_WAITING_CREDENTIALS=true`）、连续失败数未达阈值（默认 `SYNC_HEALTH_MAX_CONSECUTIVE_FAILURES=1`，首次失败即判 `unhealthy`）、未超时卡死、且心跳未过期。

### 4. 健康检查失败自动回滚（停写 → 原子事务还原含 ACL → `/data` 还原 → 恢复原服务）
当部署阶段发生错误（含部分切换失败），或 `mcp` / `sync` 任一服务在 `MI_HEALTH_UPDATE_HEALTH_TIMEOUT_SECONDS`（默认 `120` 秒）内报告 `unhealthy`、退出或超时未就绪时：
1. **先停止目标写入容器**：执行 `docker compose stop mcp sync`（绝不触碰 `postgres`、`keycloak-db`、`keycloak`），彻底消除恢复期间的并发写入与表锁。若停写失败，立即中止回滚并标记需人工干预，**绝不对仍有应用写入的运行中数据库执行 `pg_restore --clean`**；
2. **原子恢复 `.env`**：校验备份 `.env` 的 SHA-256 后原子写回更新前内容；
3. **单事务原子恢复数据库并保留原属主与最小权限 ACL**：
   - 使用 `pg_restore --clean --if-exists --single-transaction --exit-on-error`（**绝不使用 `--no-privileges` 或 `--no-owner`**），在单事务内原子回滚数据库状态，同时完整还原原表属主与 `02_app_role.sh` 授予 `mi_health_app` 的最小权限 `GRANT`/`REVOKE`（含 `morning_context_snapshots` 只追加权限）；若恢复中任一语句失败，PostgreSQL 自动回滚整个事务，避免留下半残库。
   - 外部 PostgreSQL 仅在显式配置 `MI_HEALTH_EXTERNAL_DB_RESTORE_MODE=dedicated` 与表所有者/管理员专用 `MI_HEALTH_RESTORE_DATABASE_URL` 时才允许自动恢复，严禁覆盖外部共享库。
4. **恢复 `/data` 并核对逐文件 SHA-256**：
   - Compose named volume 通过 `--pull never --network none --read-only --cap-drop ALL --security-opt no-new-privileges:true --user 10001:10001` 容器经 stdin 流式恢复并清理新版本写入的残余文件，保留 `10001:10001` 属主与 `0700`/`0600` 权限；
   - 隔离的宿主机目录原子写回并逐文件核对 SHA-256。
5. **重建原镜像 `mcp`/`sync` 并等待双健康通过**：执行 `docker compose up -d --no-deps --no-build --pull never --force-recreate mcp sync` 并校验 `/health` 与 `sync-health`。
6. **回滚失败门闩（Manual Intervention Latch）**：若停写、数据库恢复、`/data` 恢复或原镜像健康检查任一步失败，更新器会**分别记录升级失败原因与恢复失败原因**，在 `status.json` 与 `state.json` 持久化 `manual_intervention_required: true`，保留完整备份目录与原镜像摘要引用，并**自动阻断后续定时任务再次尝试该失败版本**，直至运维完成人工核查/恢复（完整手工恢复步骤见 [docs/BACKUP_AND_RESTORE.md](BACKUP_AND_RESTORE.md)）。

---

## 七、自有外部 PostgreSQL（现有部署）配置说明

如果你已经运行了独立的 PostgreSQL（宿主机本机、独立容器或托管实例），为了**防止自动回滚误覆盖外部共享数据库**，更新器对外部库实施显式恢复策略门控（`MI_HEALTH_EXTERNAL_DB_RESTORE_MODE`）：

- **未设置（默认）**：`auto` 与 `apply` 升级前均**失败关闭并阻止升级**（无法判断该外部库是本实例独占库还是与其他应用共享的库）。
- **`MI_HEALTH_EXTERNAL_DB_RESTORE_MODE=shared`**：显式声明为外部共享数据库。更新器**永不对其执行 `pg_restore --clean`**，并阻止自动/托管覆盖式升级；运维需按 [docs/BACKUP_AND_RESTORE.md](BACKUP_AND_RESTORE.md) 手工备份、评估并升级。
- **`MI_HEALTH_EXTERNAL_DB_RESTORE_MODE=dedicated`**：显式声明为 `mi-health-link` 独占的外部数据库，同时**必须**额外配置表所有者/管理员恢复连接串 `MI_HEALTH_RESTORE_DATABASE_URL`（与运行时最小权限 `DATABASE_URL` 及只读 `MI_HEALTH_BACKUP_DATABASE_URL` 分离；其库名必须与 `DATABASE_URL` 一致且拒绝 `postgres`/`template0`/`template1` 系统库；凭据仅经 `PG*` 环境变量传递并自动脱敏）：

1. 在 `.env` 中配置（独占外部库示例）：
   ```dotenv
   STORAGE_BACKEND=postgres
   # 宿主机本机 PostgreSQL 在容器内请用 host.docker.internal（Compose 已内置 host-gateway 映射）
   DATABASE_URL=postgresql://mi_health_app:<APP_PASSWORD>@host.docker.internal:5432/mi_health_link
   MI_HEALTH_DB_MODE=external
   # 如宿主机上 pg_dump/psql 连接地址与容器内不同（例如宿主机直连 127.0.0.1），单独设置备份连接串：
   MI_HEALTH_BACKUP_DATABASE_URL=postgresql://mi_health_app:<APP_PASSWORD>@127.0.0.1:5432/mi_health_link
   # 明确声明为独占外部库并提供表所有者/管理员恢复连接串（仅宿主机更新器读取，绝不注入应用容器）：
   MI_HEALTH_EXTERNAL_DB_RESTORE_MODE=dedicated
   MI_HEALTH_RESTORE_DATABASE_URL=postgresql://<OWNER_OR_ADMIN>:<OWNER_PASSWORD>@127.0.0.1:5432/mi_health_link
   MI_HEALTH_SCHEMA_VERSION=1
   ```
2. 宿主机安装 PostgreSQL 客户端工具（`pg_dump`、`pg_restore`、`psql`，例如 `apt-get install -y postgresql-client`）。
3. 首次启动仅启动应用容器，不拉起内置 `postgres`：
   ```bash
   docker compose up -d --no-deps --pull never mcp sync
   ```
4. 更新脚本检测到 `MI_HEALTH_DB_MODE=external`（或 `DATABASE_URL` 主机名非 `postgres`）后，自动使用宿主机 `pg_dump`/`pg_restore`/`psql`，并在更新与回滚时始终携带 `--no-deps`，绝不启动或触碰内置 `postgres`。

### 已知限制与运维边界

1. **外部第三方写者不在 Compose 控制范围内**：自动回滚会在恢复前执行 `docker compose stop mcp sync` 停掉本栈写入容器，但无法自动停止宿主机或其他机器上直连同一外部数据库的独立进程（如外部 `systemd` 定时器或手工 SQL 会话）。若外部专用库存在栈外并发写者，仍可能触发锁冲突或造成回滚窗口内栈外写入丢失（此时 `--single-transaction --exit-on-error` 会原子回滚恢复事务并标记 `manual_intervention_required=true`）。
2. **托管 PostgreSQL（RDS / Cloud SQL 等非超级用户管理员）ACL 恢复边界**：由于恢复严格不传 `--no-owner`/`--no-privileges`，若托管实例不允许非超级用户执行 `public` schema 的 `COMMENT`/`OWNER`/`REVOKE` 语句，`pg_restore --single-transaction --exit-on-error` 会安全失败回滚并进入 `manual_intervention_required=true`，此时需按 [docs/BACKUP_AND_RESTORE.md](BACKUP_AND_RESTORE.md) 人工恢复并复核 `02_app_role.sh` 权限，或改用自定义 `MI_HEALTH_DB_BACKUP_CMD` + `MI_HEALTH_DB_RESTORE_CMD`。
3. **升级失败回滚会丢弃“备份完成至回滚触发”短窗口内的新增写入**：为保证新版本异常写坏库或 `/data`（如部分写入/状态损坏）后能完整复原，回滚会将数据库与 `/data` 精确恢复到升级前已验证快照；该短窗口内若已有新同步写入将被回退（小米云数据会在恢复后下一次 `sync` 重新拉取）。
4. **默认状态目录位置**：未设置 `MI_HEALTH_UPDATE_STATE_DIR` 时默认使用 `<compose_dir>/.mi-health-link-updater/`（权限 `0700`）。虽然 `/data` 与项目目录严格隔离且不会将凭据散落到项目根目录，但备份目录内仍包含敏感的 `.env`、`db.dump` 与 `data.tar.gz`，**生产环境强烈建议显式配置 `MI_HEALTH_UPDATE_STATE_DIR` 到 Git 仓库目录之外**（如 `/var/lib/mi-health-link-updater`）。
5. **Supabase 后端不支持内置自动覆盖恢复**：未配置成对的自定义 `MI_HEALTH_DB_BACKUP_CMD` 与 `MI_HEALTH_DB_RESTORE_CMD` 时，更新器会阻断自动升级以防缺乏可验证恢复路径。

---

## 八、部署每日定时检查（systemd Timer / Cron）

### 方式 A：systemd 用户级定时器（推荐，适用于加入 `docker` 组或 Rootless Docker 的运维用户）

```bash
mkdir -p ~/.config/systemd/user
cp deploy/mi-health-link-update.service ~/.config/systemd/user/
cp deploy/mi-health-link-update.timer ~/.config/systemd/user/
# 若部署目录不在 ~/mi-health-link，请编辑 service 文件中的 WorkingDirectory 与 ExecStart 路径

systemctl --user daemon-reload
systemctl --user enable --now mi-health-link-update.timer
systemctl --user list-timers mi-health-link-update.timer
```

若希望运维用户未登录时定时器依然触发，请执行一次：

```bash
sudo loginctl enable-linger "$USER"
```

### 方式 B：系统级 systemd 定时器

将 `deploy/mi-health-link-update.service` 与 `deploy/mi-health-link-update.timer` 复制到 `/etc/systemd/system/`，把 `%h/mi-health-link` 替换为实际绝对路径（如 `/opt/mi-health-link`），并设置 `User=<部署运维用户>`，随后执行：

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now mi-health-link-update.timer
sudo systemctl status mi-health-link-update.timer
```

### 方式 C：无 systemd 宿主机的 Cron 备选

```cron
# 每天 UTC 03:15 检查一次（日志写入 .mi-health-link-updater/update.log）
15 3 * * * /usr/bin/python3 /opt/mi-health-link/deploy/mi-health-link-update.py --compose-dir /opt/mi-health-link run --scheduled >/dev/null 2>&1
```

---

## 九、状态文件与排障参考

默认状态目录为 `<compose_dir>/.mi-health-link-updater/`（权限 `0700`）：

| 文件/目录 | 用途 |
| --- | --- |
| `status.json` | 最近一次检查/更新/回滚的结构化只读状态（不含任何敏感值） |
| `update.log` | 追加式可读事件与通知日志（不含任何敏感值） |
| `state.json` | 记录已安装版本、摘要、Schema 版本、通知去重标记与 `manual_intervention_required` 门闩 |
| `update.lock` | `fcntl.flock` 并发排他锁文件 |
| `backups/<ts>-.../` | 更新前已验证的配置、`db.dump`、`data.tar.gz` 备份及 `backup-manifest.json` |
