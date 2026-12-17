# 备份与恢复指南（Backup & Restore）

健康数据、位置记录、不可变晨报快照与小米会话凭据均属于高度敏感的个人资产。本指南提供**自托管 PostgreSQL（Docker Compose 与外部/远程实例）**及**兼容 Supabase**场景下可落地的备份、加密、停写恢复与核验步骤。

> **安全红线**：所有数据库导出（`.dump` / `.sql`）、凭据备份与 `.env` 备份都包含个人健康记录或访问密钥。必须设置 `chmod 600`、优先离线或端到端加密存放，**严禁**放入 Git 仓库、公开对象存储或聊天记录。

---

## 一、需要备份什么

| 资产 | 位置（Docker Compose） | 位置（本机 venv / systemd） | 重要程度与原因 |
| --- | --- | --- | --- |
| **主数据库 `mi_health_link`** | `postgres_data` 卷 | 自托管 PG 或 Supabase | **最高**：包含 20 张表（归一化健康记录、不可变晨报快照、本地位置/解锁记录等；其中本地表无法从小米云重新拉取） |
| **小米会话与本地状态** | `mi_health_data` 卷（`/data`） | `./xiaomi-credentials.json` 与 `~/.local/state/mi-health-link/` | **高**：保存 `passToken` 自动续期会话与本地状态（丢失后可重新扫码登录，但建议与配置一并妥善保管） |
| **环境与反代配置** | `.env`、Caddyfile / Nginx、自定义 Realm JSON | `.env`、systemd 单元覆盖、反代配置 | **高**：重建实例所需参数（密钥务必加密备份） |
| **Keycloak 数据库**（如启用） | `keycloak_db_data` 卷 | 独立 Keycloak PG | **中（远程 OAuth 必选）**：保存单用户账号、UUID（`MCP_ALLOWED_SUBJECT`）与客户端配置 |

---

## 二、执行备份

建议先创建仅本人可访问的备份目录（置于仓库目录之外）：

```bash
umask 077
BACKUP_DIR="$HOME/mi-health-link-backups/$(date -u +%Y%m%dT%H%M%SZ)"
mkdir -p "$BACKUP_DIR"
chmod 700 "$BACKUP_DIR"
```

### 1. Docker Compose 内置 PostgreSQL（推荐）

使用自定义归档格式（`-Fc`，内置压缩且支持选择性恢复）导出逻辑备份，无需停机：

```bash
# 备份主健康数据库
docker compose exec -T postgres \
  pg_dump -U postgres -d mi_health_link -Fc \
  > "$BACKUP_DIR/mi_health_link.dump"

# 若启用了 --profile keycloak，同时备份 Keycloak 数据库
docker compose exec -T keycloak-db \
  pg_dump -U keycloak -d keycloak -Fc \
  > "$BACKUP_DIR/keycloak.dump"
```

备份持久化数据卷 `/data`（包含 `xiaomi-credentials.json`）与配置文件：

```bash
# 注意替换卷名前缀为实际 Compose 项目名（可通过 `docker volume ls` 确认）
docker run --rm \
  -v mi-health-link_mi_health_data:/data:ro \
  -v "$BACKUP_DIR":/backup \
  alpine:3.21 tar -czf /backup/mi_health_data.tar.gz -C /data .

cp .env "$BACKUP_DIR/.env.backup"
chmod 600 "$BACKUP_DIR"/*
```

### 2. 远程或外部自托管 PostgreSQL

通过环境变量或 `~/.pgpass` 提供凭据（**不要**在命令行参数中直接暴露明文密码）：

```bash
# 示例：使用独立只读/维护账号导出（含 TLS）
PGPASSWORD="$PG_BACKUP_PASSWORD" \
  pg_dump -h <PG_HOST> -p 5432 -U <PG_USER> -d mi_health_link \
  -Fc --no-owner \
  > "$BACKUP_DIR/mi_health_link.dump"
chmod 600 "$BACKUP_DIR/mi_health_link.dump"
```

### 3. Supabase 兼容路径

若仍在使用传统 Supabase 托管后端：

1. 在 Supabase Dashboard 确认平台自动备份 / PITR 状态；
2. 也可使用内置只读迁移工具 `mi-health-link migrate-postgres` 将 20 张表只读同步到一台本地自托管 PostgreSQL，再对其执行 `pg_dump -Fc` 作为离线自有副本（详见 [免 Supabase 自托管指南](SELF_HOSTED_POSTGRES_OAUTH.md#5-从只读-supabase-迁移到-postgresql核验与回退)）。

### 4. 备份加密（强烈建议）

将备份同步到异地或私有云盘前，先使用 `age` 或 `gpg` 加密，并删除未加密中间包：

```bash
tar -C "$(dirname "$BACKUP_DIR")" -cf - "$(basename "$BACKUP_DIR")" \
  | gpg --symmetric --cipher-algo AES256 -o "${BACKUP_DIR}.tar.gpg"
chmod 600 "${BACKUP_DIR}.tar.gpg"
```

---

## 三、执行恢复（停写 → 恢复 → 权限核验）

> **关键原则**：最小权限运行账号 `mi_health_app` 不是表所有者，没有 `CREATE/DROP TABLE` 与 `ALTER SEQUENCE` 权限。因此**数据库恢复必须使用管理员或表所有者账号**（例如 Docker 内置的 `postgres`），恢复后再确认应用仍以 `mi_health_app` 运行。

### 1. 停止所有写入服务

**Docker Compose**：

```bash
docker compose stop sync mcp
```

**本机 systemd**：

```bash
systemctl --user stop mi-health-link-auto-sync.timer mi-health-link-auto-sync.service
systemctl --user stop mi-health-link-nightscout-sync.timer mi-health-link-nightscout-sync.service
systemctl --user stop mi-health-link-mcp.service
```

### 2. 恢复主数据库（Docker Compose 示例）

先确保 `postgres` 容器处于健康运行状态（如果是全新宿主机，先 `docker compose up -d postgres` 等待初始化完成），再清空并恢复目标库：

```bash
# 若需在恢复前对当前库留最后一份快照，先执行一次 pg_dump

# 使用 --clean --if-exists 幂等覆盖并单事务恢复
cat "$BACKUP_DIR/mi_health_link.dump" | docker compose exec -T postgres \
  pg_restore -U postgres -d mi_health_link --clean --if-exists --single-transaction
```

> **重新核验最小权限角色**：如果是全新 PostgreSQL 实例或备份时带了 `--no-owner`，恢复后请重新执行一次最小权限授权脚本，确保 `mi_health_app` 对 19 张业务表有读写权、对 `morning_context_snapshots` 仅有只追加 `SELECT, INSERT` 权、对函数 `get_morning_heart_rate_daily` 有执行权：
>
> ```bash
> docker compose exec -T postgres sh /docker-entrypoint-initdb.d/02_app_role.sh
> ```

若同时使用 Keycloak，停止 `keycloak` 容器后恢复 `keycloak.dump`：

```bash
docker compose --profile keycloak stop keycloak
cat "$BACKUP_DIR/keycloak.dump" | docker compose --profile keycloak exec -T keycloak-db \
  pg_restore -U keycloak -d keycloak --clean --if-exists --single-transaction
docker compose --profile keycloak start keycloak
```

### 3. 恢复小米凭据卷（保留非 root 属主与 `0600` 权限）

```bash
docker run --rm \
  -v mi-health-link_mi_health_data:/data \
  -v "$BACKUP_DIR":/backup:ro \
  alpine:3.21 sh -eu -c '
    tar -xzf /backup/mi_health_data.tar.gz -C /data
    chown -R 10001:10001 /data
    chmod 0700 /data
    [ -f /data/xiaomi-credentials.json ] && chmod 0600 /data/xiaomi-credentials.json || true
  '
```

如果不想恢复旧凭据，也可以直接跳过此步，启动后执行 `docker compose run --rm mcp login` 重新终端扫码登录即可。

### 4. 启动前与启动后核验

> **提示**：在 `v0.7.0` 正式发布前若使用本地源码构建的 `0.7.0` 镜像，请在下方 `docker compose run` / `up` 命令中附加 `--pull never`。

```bash
# 1. 检查关键表行数与最新记录时间
docker compose exec -T postgres psql -U postgres -d mi_health_link -c "
  SELECT 'health_records' AS tbl, count(*) FROM health_records
  UNION ALL SELECT 'sleep_sessions', count(*) FROM sleep_sessions
  UNION ALL SELECT 'morning_context_snapshots', count(*) FROM morning_context_snapshots;
"

# 2. 确认运行时脱敏配置指向最小权限 PostgreSQL 角色
docker compose run --rm mcp show-config

# 3. 确认小米会话与设备能力识别正常
docker compose run --rm mcp devices

# 4. 重新启动 MCP 服务并做健康检查，最后恢复定时同步
docker compose up -d mcp
curl -fsS http://127.0.0.1:8765/health
docker compose up -d sync
docker compose ps
```

---

## 四、定期演练与彻底注销删除

### 定期恢复演练建议

没有验证过的备份等于没有备份。建议每季度在独立临时数据库（例如新建临时 `mi_health_restore_test` 库或临时本地容器）中执行一次 `pg_restore`，确认备份文件可读、表行数完整、无加密口令遗失，测试完毕后立即销毁临时库。

### 停止使用与彻底删除数据

当前项目不提供“一键擦除全部历史数据”命令。如需彻底停止使用：

1. 停止并移除容器与持久化卷（Docker：`docker compose --profile keycloak down -v`）或停止并禁用所有 systemd 服务/定时器；
2. 撤销外部令牌（修改小米密码或登出设备会话、撤销 Slack / Nightscout / ntfy 令牌）；
3. 物理删除宿主机上的 `.env`、`xiaomi-credentials.json`、本地状态目录 `~/.local/state/mi-health-link/` 与任何自备可选 APK/缓存；
4. 若曾使用远程 PostgreSQL 或 Supabase，登录对应主机或控制台彻底删除数据库或销毁项目；
5. 清理所有历史备份归档与导出文件。
