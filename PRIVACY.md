# 隐私与安全说明

> 本文描述当前代码的隐私边界、数据流向与自托管部署注意事项，不构成绝对安全保证。如发现安全漏洞，请按 [SECURITY.md](SECURITY.md) 私密披露，切勿在公开 Issue 中粘贴敏感信息。

## 推荐部署模型（单用户自托管 PostgreSQL 优先）

本项目按**单用户自托管**设计，首选自托管 PostgreSQL 16+（本地 `stdio` 或 VPS 远程 OAuth）：

- 每位使用者运行自己独立的本机或 VPS 实例；
- 每位使用者拥有独立的 PostgreSQL 数据库（或兼容的独立 Supabase 项目）；
- 每位使用者保管自己的小米账号会话凭据；
- 每位使用者单独配置可选的 Keycloak、Slack、Nightscout 或 ntfy。

**不要让多位用户共用同一套部署。** 当前数据库没有 `tenant_id` 多租户行级隔离，远程 MCP 仅允许单一 `MCP_ALLOWED_SUBJECT`，小米凭据与唤醒令牌均为全局单用户配置。共用部署会导致不同用户的健康数据互相覆盖或越权读取。

---

## 项目会处理哪些敏感数据

根据启用的功能，系统可能处理：

- 小米账号 ID、设备 ID、`serviceToken`、`ssecurity` 与 `passToken`；
- 睡眠、心率、血氧、压力、体温、体重体成分、经期、饮食、锻炼、血糖，以及扩展心率/单点/动态指标与 5 项独立端点记录（睡眠画像、睡眠日记、睡眠节律、ECG/血压摘要）；
- （仅皮温手表且用户主动启用时）离线原生皮温回放生成的本地 `algo_curse` 缓存文件；
- 手机解锁时间、睡眠结束时间与同步任务时间；
- 手机降精度坐标、地级市、区县、国家与天气信息；
- OAuth 2.1 用户主体 UUID（Keycloak 或 Supabase Auth）、访问令牌与 MCP 请求；
- Slack 频道 ID、用户 OAuth 令牌或旧 Webhook；
- Nightscout 与 ntfy 的服务地址或访问令牌。

以上任何内容均**不应**进入 Git 仓库、公开 Issue、截图、聊天记录或公开日志。

---

## 第三方数据流与部署模式对比

不同部署模式下的外部接触面差异明显：
- **模式 A（本机自托管 PG + `stdio`）**：数据库与 MCP 均停留在你的本机；除核心必需的小米运动健康云端外，不依赖任何第三方数据库或身份托管商；
- **模式 B（远程自托管 PG + Keycloak）**：数据与 OAuth 身份完全保存在你自己的 VPS/服务器；
- **模式 C（Supabase 兼容路径）**：数据库与 OAuth 身份托管在 Supabase（可选兼容，非必需）。

| 服务 | 可能收到的数据 | 是否必需 |
| --- | --- | --- |
| **小米账号与健康云** | 登录认证、会话 Cookie、设备能力列表、健康读写请求；按需调用 `get_user_profile` / `get_daily_reports` / `get_sleep_summary` 时发起只读资料或每日汇总报告查询（不写入数据库，仅日报保留短时脱敏内存缓存）；存在有效睡眠评分时可选发起只读个人资料（未设置本地年龄/生日时）与同龄睡眠分布查询；仅在主动启用可选皮温原生回放时从官方 `*.fds.api.xiaomi.com` 下载加密皮温特征文件 | 核心同步必需 |
| **自托管 PostgreSQL / Keycloak** | 归一化健康记录、同步状态、晨报快照、降精度位置、单用户 OAuth 身份 | **首选自托管方案（数据留在你自己的主机，无第三方流转）** |
| **Supabase** | 归一化健康记录、同步状态、晨报快照、降精度位置、OAuth 身份 | **可选兼容**（仅在采用传统 Supabase 路径时使用，可随时只读迁移至自托管 PG） |
| **ChatGPT / 远程 MCP 客户端** | 用户主动查询的健康数据与晨报上下文 | 仅远程连接 AI 助手时必需（本地 `stdio` 模式不涉及云端 ChatGPT） |
| **Nominatim** | 降精度后的经纬度（用于反向地理编码） | 可选；仅启用城市解析时使用 |
| **Open-Meteo** | 降精度后的经纬度（用于天气查询） | 可选；仅启用天气功能时使用 |
| **Slack** | 报告编号（`report_id`）、报告类型、标题与固定触发语；正常不发送完整健康数据 | 可选 |
| **Nightscout** | 血糖读取请求与访问令牌 | 可选 |
| **ntfy** | 小米登录过期提醒；配置私有主题时附带鉴权令牌 | 可选 |
| **jsDelivr** | 不再使用；遗留 Supabase 授权页所需的 JS SDK 已锁定版本并本地打包 | 否 |

---

## 位置隐私

位置链路默认采用最小化与降精度设计：

1. 手机仅在相对上次上传移动至少 1 公里后，向你的 VPS 上传经纬度；
2. VPS 在写入数据库前将经纬度四舍五入至三位小数（约百米级）；
3. 降精度坐标才会被写入数据库并发送给 Nominatim 解析地级市/区县；
4. 天气查询使用数据库中的降精度坐标请求 Open-Meteo；
5. `get_morning_context` 只返回地级市、区县与国家名称，**不返回经纬度**；
6. 服务已关闭 Uvicorn 客户端 IP access log，且不根据公网 IP 推断位置。

原始经纬度仅出现在手机至 VPS 的 HTTPS 请求中。若你不接受任何第三方地理位置或天气处理，请关闭定位上传、城市解析与天气功能，或改用自托管 Nominatim / 天气服务。

---

## 凭据与容器安全

- `.env`、`.env.*` 备份变体与 `xiaomi-credentials*.json` 必须保持 Git 未跟踪状态，宿主机权限应为 `0600`；
- 交互式扫码/密码登录生成的凭据文件会原子写入并尝试设置 `0600`；
- Docker 官方编排默认以非 root（`10001:10001`）、只读根文件系统（`read_only: true`）、`cap_drop: [ALL]`、`no-new-privileges:true` 运行，且仅绑定 `127.0.0.1`；
- PostgreSQL 管理员密码、Supabase Secret / `service_role` key、Slack 用户令牌、Nightscout 令牌、ntfy 令牌与 `WAKE_PROBE_TOKEN` 均只能留在受保护的服务端环境中，绝不能暴露给浏览器、ChatGPT 或 Git；
- 排查问题时优先使用 `mi-health-link show-config` 查看脱敏配置，切勿将异常堆栈、完整请求头、Cookie 或原始响应粘贴到公开场合。

---

## 数据库权限边界

### 1. 自托管 PostgreSQL（首选）

- 严格区分**建表/迁移账号**（持有表所有权，仅在 `init-db`、恢复备份或 `migrate-postgres` 时离线使用）与**运行时最小权限应用账号**（`mi_health_app`，写入常驻 `.env` 的 `DATABASE_URL`）；
- `deploy/self-hosted/postgres-init/02_app_role.sh` 创建的 `mi_health_app` 具备 `NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT`，无建表与改序列权限，对 `morning_context_snapshots` 仅有只追加 `SELECT, INSERT` 权限（无 `UPDATE`/`DELETE`）。

### 2. Supabase 兼容路径

- 新建 Supabase 项目使用 `migrations/00000000_bootstrap.sql`，20 张表均启用 RLS 并显式撤销 `anon` 与 `authenticated` 角色权限，由服务端通过 Secret / `service_role` key 访问；
- 旧部署需确认已应用 `migrations/20260917_harden_data_api_privileges.sql`；
- `service_role` / Secret key 会绕过 RLS，一旦泄露须立即轮换。

---

## OAuth 2.1 与远程访问控制

- 远程 HTTP 模式（`MCP_TRANSPORT=http`）**始终强制 OAuth 2.1 JWT 校验**，不提供关闭远程鉴权的开关；
- `JWTTokenVerifier` 仅接受 `use="sig"` 的 `RS256` / `ES256` 非对称签名密钥（拒绝 `HS256` 与 `none`），并严格校验签名、`iss`、`aud`、`exp`、`sub == MCP_ALLOWED_SUBJECT` 与全部 `MCP_REQUIRED_SCOPES`；
- 使用自托管 Keycloak 时，登录与授权确认完全由 Keycloak 自身页面完成，本地 `/oauth/consent` 返回 `404`；
- 使用遗留 Supabase 授权页时，页面强制下发 `Cache-Control: no-store`、CSP、`Referrer-Policy: no-referrer`、禁止 `iframe` 嵌入与 `X-Content-Type-Options: nosniff`，前端 SDK 已本地锁定打包，不请求外部 CDN。

---

## 日志脱敏与可选沙箱边界

- MCP 服务关闭客户端 IP access log；
- 唤醒与位置接口不记录 Bearer 令牌、请求头、坐标、城市、设备别名或睡眠明细；
- 晨报日志仅保留处理状态，不记录醒来时间、睡眠时长、报告编号或原始记录 ID；
- 5 项独立端点指标（`sleep_animal`、`sleep_diary`、`sleep_wake_circle`、`mc_ecg`、`mc_blood_pressure`）在入库前自动剥离账号/设备标识以及原始医疗波形或文件下载链接，且默认不注入每日晨报快照；
- `get_daily_reports` 与 `get_sleep_summary` 按需拉取的小米每日汇总报告仅做只读白名单清洗（不入库），缓存与返回前剥离 `uid`、`sid`、`did`、`dbKey`、`source_sid_list`、`source_record_id` 与令牌字段，并对上游异常与可选 `sleep_peer` 同龄对比返回脱敏错误码；
- `get_user_profile` 按需只读查询小米云，返回资料和目标白名单字段；默认隐藏生日，显式传入 `include_birth=true` 时才返回完整生日；不返回姓名、账号和设备标识，也不会将资料写入数据库（调用方可见返回的个人资料）；
- （仅当皮温手表用户主动配置自备合法 APK 时）可选离线原生回放只读校验固定 SHA-256 的库文件，并在无外网、禁止系统调用且限步数/限时的 Unicorn ARM64 沙箱中执行；下载加密皮温特征仅允许 `https://*.fds.api.xiaomi.com` 主机并临时屏蔽底层 HTTP 调试日志；本地缓存原子写入且权限固定为 `0600`；
- Slack 报错文本尝试屏蔽已配置令牌；正常触发消息只含 `report_id` 等最小元数据。

> 仍应避免在生产环境开启 `httpx` / `httpcore` debug 日志，并将手动运行诊断命令（如 `probe`）的终端视为敏感环境。

---

## 原始健康 JSON、备份与彻底删除

普通同步已优先直接写入归一化表，但以下路径仍可能保留原始 JSON：
- 特殊端点探索与手工 `probe`；
- 旧数据库留存的 `raw_records`；
- 饮食、锻炼及旧睡眠查询依赖的 `raw` 字段。

当前没有统一的数据保留期限自动清理任务，也没有“一键删除全部数据”命令。备份加密与停用后的彻底清除步骤（含停止容器/systemd、撤销令牌、删除本地文件、销毁数据库与清理历史备份）请直接遵循 [备份与恢复指南](docs/BACKUP_AND_RESTORE.md#四定期演练与彻底注销删除)。

---

## 自托管部署前隐私与安全自检表

部署或二次修改前，请逐项核对：

- [ ] 仅单人独立使用，未与他人共享数据库、凭据或 `MCP_ALLOWED_SUBJECT`。
- [ ] `.env`、`xiaomi-credentials.json` 及任何备份归档权限为 `0600`，且未被 Git 跟踪。
- [ ] PostgreSQL 运行时 `DATABASE_URL` 使用最小权限角色 `mi_health_app`，而非 `postgres` 超级用户。
- [ ] MCP（`8765`）、PostgreSQL（`5432`）与 Keycloak（`8080`）仅绑定 `127.0.0.1`，公网入口仅通过有效 TLS 反向代理暴露。
- [ ] 远程接入已验证未携带 JWT 访问 `/mcp` 返回 `401`。
- [ ] 启用位置/天气前已明确了解经纬度降精度规则与 Nominatim / Open-Meteo 第三方流向。
- [ ] 如需提交公开 PR，已运行 `gitleaks dir . --redact` 确认无密钥、无真实健康数据、无 APK/`.so`。
- [ ] 已理解本项目不是医疗器械，所有健康、睡眠与周期估计均不用于医疗诊断、治疗或避孕决策。
