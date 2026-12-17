<div align="center">

<img src="src/mi_health_link/static/icon.png" alt="Mi Health Link Icon" width="88" />

# Mi Health Link (`mi-health-link`)

**自托管小米运动健康数据同步与 MCP 服务 —— PostgreSQL 优先、单用户数据主权、零云端绑定**

简体中文 | [English](README.en.md)

[![CI](https://github.com/alotofganlan/mi-health-link/actions/workflows/ci.yml/badge.svg)](https://github.com/alotofganlan/mi-health-link/actions/workflows/ci.yml)
[![Docker Image](https://github.com/alotofganlan/mi-health-link/actions/workflows/docker.yml/badge.svg)](https://github.com/alotofganlan/mi-health-link/actions/workflows/docker.yml)
![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-3776AB)
[![License: MIT](https://img.shields.io/badge/license-MIT-green)](LICENSE)

</div>

`mi-health-link`（显示名：**Mi Health Link**）是一个面向个人的、**单用户自托管**小米运动健康（Mi Fitness）数据同步后端与 [Model Context Protocol (MCP)](https://modelcontextprotocol.io/) 服务。它定期将你的小米运动健康数据归一化保存到**你自己的 PostgreSQL 数据库**（首选自托管 PostgreSQL 16+，同时兼容已有 Supabase 部署），并通过本地 `stdio` 或受 OAuth 2.1 保护的远程 Streamable HTTP 接入本地 MCP 客户端或 ChatGPT。

> **重要声明**：本项目为社区自托管工具，**不是小米官方项目**，也**不是医疗器械**。所有健康统计、睡眠评估、经期与排卵估计仅供个人健康记录参考，**不能替代医疗诊断、治疗或避孕决策**。当前仓库正面向计划中的 **`v0.7.0`** 公开版本完善首发文档与社区体系（路线图见 [ROADMAP.md](ROADMAP.md)，历史变更见 [CHANGELOG.md](CHANGELOG.md)）。

---

## 核心特性

- **自托管 PostgreSQL 优先，彻底告别强绑定**：默认通过 Docker Compose 一键拉起 PostgreSQL 16（含最小权限运行角色 `mi_health_app`）、MCP 服务与 15 分钟周期同步守护进程；也支持连接已有远程 PostgreSQL 或保留既有 Supabase 兼容部署。
- **终端二维码扫码登录**：默认 `login` 直接在终端输出二维码，使用小米账号 / 米家 App 扫码确认即可（大幅减少密码登录风控，同时保留 `--password` 方式），会话由 `passToken` 自动无感续期。
- **云端动态设备能力门控**：通过小米云端设备列表与产品配置（24 小时缓存、零硬编码型号表）自动识别你绑定的手环/手表能力，自动跳过硬件不支持的指标（如 ECG、血压、皮温、跑力指数、成绩预测、PAI、睡眠节律等），仍支持显式 `--key` 覆盖。
- **异常占位值与时钟异常拦截**：归一化层自动拦截 2010 年前未校时记录、过滤全 0 / 越界哨兵记录，并将未测出的生理子字段 `<= 0` 安全置空，同时完整保留相对皮温温差、减脂目标等合法 0/负数。
- **41 项健康指标 + 按需每日汇总 + 云端优先睡眠汇总**：
  - 定期同步并归一化 **41 项**健康指标（睡眠及分期、步数、心率、静息心率、血氧、压力、体温、锻炼、体重体成分、饮食、经期、血糖，以及扩展心率/单点/动态指标与睡眠画像、睡眠日记、节律、ECG/血压摘要等 5 项独立端点）；
  - `get_user_profile` 按需只读查询小米云资料、每日目标与当前三环。身高单位为 cm，体重为 kg，历史最高心率为 bpm。三环以 `regular_goal_list` 的顺序、目标和单位为准，`third_ring` 单列第三环。生日仅在 `include_birth=true` 时返回。查询不落库。
  - `get_daily_reports` 按需向小米云只读拉取 **8 键 9 类**每日汇总报告（单次最多 31 天，不写入数据库、不猜测单位）；
  - `get_sleep_summary` 优先读取小米云端官方每日睡眠报告（**无需 APK**），结合本地记录提供时长、分期占比、睡眠效率、7 天入睡规律性与可选同龄对比；
- **单用户纵深安全**：非 root（UID `10001`）、只读根文件系统容器；远程 HTTP 强制 OAuth 2.1 RS256/ES256 JWT 校验与单一主体白名单（`MCP_ALLOWED_SUBJECT`）；本地 `stdio` 不监听任何网络端口；数据库与应用分离最小权限角色。
- **按需扩展生态**：可选接入手机 Automate 解锁/降精度位置更新、Slack 自动触发 ChatGPT 晨报、Nightscout 动态血糖同步与 ntfy 会话失效提醒。

---

## 部署模式对比（自托管 PostgreSQL 优先）

请先按你的使用场景选择一种部署路径：

| 对比项 | 模式 A：本地自托管 PG + `stdio`（最简） | 模式 B：远程自托管 PG + Keycloak（推荐远程） | 模式 C：Supabase 兼容路径（可选托管） |
| --- | --- | --- | --- |
| **适用客户端** | 本机 MCP 客户端（Claude Desktop、Cursor、Kettu 等） | ChatGPT 自定义 MCP 应用 / 远程 MCP 客户端 | ChatGPT 自定义 MCP 应用 / 已有 Supabase 老用户 |
| **数据库** | 本机 Docker 内置 PostgreSQL 16 或已有本地 PG | VPS Docker 内置 PG 16 或外部/远程自托管 PG | Supabase 托管 PostgreSQL |
| **认证与网络** | 进程管道直连，**无需公网域名、HTTPS 或 OAuth** | 公网 HTTPS 反向代理 + 自托管 Keycloak OAuth 2.1（或兼容 OIDC） | 公网 HTTPS 反向代理 + Supabase Auth OAuth 2.1 |
| **数据主权** | 数据仅存本机 | 数据与身份完全留在自己可控的服务器 | 依赖第三方托管平台，可随时只读迁移至自托管 PG |
| **推荐文档** | [Docker 部署指南](docs/DOCKER.md) / [自托管指南](docs/SELF_HOSTED_POSTGRES_OAUTH.md) | [Docker 部署指南](docs/DOCKER.md) / [自托管指南](docs/SELF_HOSTED_POSTGRES_OAUTH.md) | [Supabase 从零部署指南](DEPLOYMENT.md) |

> **已有 Supabase 部署如何迁往自托管 PostgreSQL？** 内置 `mi-health-link migrate-postgres` 支持对源 Supabase 严格只读拉取、事务原子写入、自动一致性核验与受控回退，详见 [免 Supabase 自托管指南](docs/SELF_HOSTED_POSTGRES_OAUTH.md#5-从只读-supabase-迁移到-postgresql核验与回退)。

---

## 工作原理与数据流

```mermaid
flowchart TD
    MI["小米运动健康云端<br/>(Xiaomi Health Cloud)"] -->|"定时同步 / 按需只读查询"| SYNC["Mi Health Link 同步进程<br/>(sync-loop / auto-sync)"]
    SYNC -->|"最小权限角色 mi_health_app"| DB["你的数据库<br/>(首选自托管 PostgreSQL 16+<br/>或兼容 Supabase)"]
    DB --> MCP["Mi Health Link MCP 服务<br/>(仅监听 127.0.0.1:8765 或本地 stdio)"]
    MCP -->|"本地进程管道 (stdio)"| LOCAL["本机 MCP 客户端<br/>(Claude Desktop / Cursor / Kettu)"]
    MCP -->|"HTTPS 反代 + OAuth 2.1 JWT<br/>(Keycloak 或 Supabase Auth)"| REMOTE["ChatGPT / 远程 MCP 客户端"]
```

小米凭据（`xiaomi-credentials.json`）、数据库密码与外部服务令牌仅保存在你自己的本机或服务器中，**绝不会**交给 ChatGPT 或 MCP 客户端。

---

## 快速开始（Docker Compose + 自托管 PostgreSQL，推荐）

项目提供多架构容器镜像构建配置（`linux/amd64`、`linux/arm64`，非 root 只读运行，发布工作流见 `.github/workflows/docker.yml`）。`docker-compose.yml` 默认固定到稳定发布标签 **`ghcr.io/alotofganlan/mi-health-link:0.7.0`**（不使用浮动 `:latest` / `:main`）：

```bash
git clone https://github.com/alotofganlan/mi-health-link.git
cd mi-health-link
cp .env.example .env && chmod 600 .env
```

在 `.env` 中设置 PostgreSQL 后端与强密码（无需填写任何 Supabase 变量）：

```dotenv
STORAGE_BACKEND=postgres
POSTGRES_ADMIN_PASSWORD=<请替换为高强度管理员密码>
POSTGRES_APP_PASSWORD=<请替换为高强度应用角色密码>
XIAOMI_REGION=cn
```

**正式发布 `v0.7.0` 后**，可直接拉取固定版本镜像启动：

```bash
docker compose up -d postgres
docker compose run --rm mcp login        # 终端二维码扫码登录（可加 --password 改用密码登录）
docker compose run --rm mcp devices      # 查看动态识别到的绑定设备与自动跳过的指标
docker compose run --rm mcp discover     # 首次发现可用指标并回填初始历史
docker compose up -d mcp sync            # 启动 MCP 服务（127.0.0.1:8765）与 15 分钟增量同步
```

> **首发前 / 源码验证路线**：在 `v0.7.0` 正式发布并推送至 GHCR 之前，远端尚无 `ghcr.io/alotofganlan/mi-health-link:0.7.0` 镜像。请先本地源码构建，并在运行命令中附加 `--pull never`（禁止尝试拉取未发布镜像）：
>
> ```bash
> docker compose build
> docker compose up -d postgres
> docker compose run --rm --pull never mcp login
> docker compose run --rm --pull never mcp devices
> docker compose run --rm --pull never mcp discover
> docker compose up -d --pull never mcp sync
> ```

- **本机客户端免 OAuth 直连**：使用 `stdio` 模式直连容器或本地虚拟环境，无需公网域名与反代，详见 [Docker 部署指南 — 本机 stdio 直连](docs/DOCKER.md#三本机-mcp-客户端直连stdio-模式无需公网域名与-oauth)。
- **连接外部 / 远程自托管 PostgreSQL**：可将 `DATABASE_URL` 指向已有外部 PostgreSQL 并使用 `init-db` 幂等建表，详见 [Docker 部署指南 — 连接远程/外部自托管 PostgreSQL](docs/DOCKER.md#二模式-2连接远程或外部自托管-postgresql)。
- **远程接入 ChatGPT**：补充 Keycloak OAuth 2.1（`docker compose --profile keycloak up -d`）并配置 Caddy / Nginx HTTPS 反向代理，详见 [Docker 部署指南](docs/DOCKER.md) 与 [免 Supabase 自托管指南](docs/SELF_HOSTED_POSTGRES_OAUTH.md)。
- **升级与更新机制**：版本升级流程、镜像标签策略与变更注意事项由单独维护的更新说明文档 `docs/UPDATES.md` 覆盖；日常备份与恢复操作见 [备份与恢复指南](docs/BACKUP_AND_RESTORE.md)。

---

## 合成示例（Synthetic Examples）

> 以下全部输出与对话均为**虚构合成示例**，不含任何真实账号、设备编号或个人健康记录。

### 1. 动态设备能力识别（`mi-health-link devices` 合成输出）

普通手环 / 无皮温传感器设备会自动跳过硬件不支持的指标，**不会**提示也不需要任何 APK：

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

### 2. 在 ChatGPT 或本地 MCP 客户端中提问

查询新日期或新指标时，在消息中选择或提及 `Mi Health Link`：

```text
列出我现在可以读取的健康指标。
```

```text
整理昨天的睡眠、步数、心率、压力和锻炼情况，并调用每日睡眠汇总。没有数据的项目不要猜测。
```

```text
比较最近 30 天和之前 30 天的静息心率、睡眠时长和活动量变化趋势。
```

```text
预计还有多久进入经期？同时说明预测依据和数据覆盖是否完整。
```

**合成返回摘要示例（`get_sleep_summary` 示意）**：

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

### 按需配置自动晨报

如果额外配置了手机 Automate 与 Slack 触发（详见 [Automate 完整流程](docs/AUTOMATE_FLOW.md)、[Slack 自动触发晨报](docs/SLACK_SETUP.md) 与 [晨报唤醒说明](docs/WAKE_MONITOR.md)），可将下方 Prompt 复制到 ChatGPT 的 Slack 任务中：

#### ChatGPT 晨报任务 Prompt

```text
监听这个 Slack 频道的新消息。只有消息包含“Xiaomi Health morning report ready”时才继续，否则忽略。

从消息中读取 report_id 和 report_kind，并调用 Mi Health Link MCP 的 get_morning_context(report_id)。逐项检查返回内容和 data_coverage 后生成中文晨报。已有数据正常分析；partial 或 sync_failed 只表示覆盖可能不完整，不代表所有字段都不存在。不要猜测缺失数据、坐标、天气或健康值，也不要重复等待同一个 report_id 更新。

晨报回复在 ChatGPT 中。不要把完整健康内容重新发送到 Slack；Slack 只保留固定触发语、report_id、report_kind 和标题。
```

---

## 功能与边界说明

### 41 项健康指标与按需报告

- **核心归一化指标**：睡眠及分期、步数、距离、热量、中高强度活动、有效站立、心率、静息心率、血氧、压力、异常心搏、体温趋势/单次/特征、体重与体成分、锻炼与运动负荷、活力值、PAI、跑力与成绩预测、经期边界与症状、饮食餐次与明细、单点与动态血糖。
- **扩展与独立端点指标**：12 项扩展心率/单点/睡眠与动态指标（其中 `body_momentum` 与 `light_sensitivity_value` 采用「睡眠计划激活 + 云端 `sleep_rhythm` 支持 + `> 0` 轻量探测」三重前置门控且入库过滤 `<= 0`）以及 5 项独立端点指标（`sleep_animal`、`sleep_diary`、`sleep_wake_circle`、`mc_ecg`、`mc_blood_pressure`）。这 17 项新增指标均支持 MCP 按需查询/同步/回填，默认**不注入每日晨报快照**，且独立端点入库前剥离账号/设备标识及原始医疗下载链接。
- **按需云端每日汇总（`get_daily_reports`）**：只读拉取小米云 8 键 9 类每日汇总，单次最多 31 天，不入库、不猜单位、多天自动压缩明细，详见 [每日汇总报告说明](docs/daily_reports.md)。
- **云端优先睡眠汇总（`get_sleep_summary`）**：默认直接读取小米云端每日睡眠报告获取官方评分、分期、生命体征与评估代码（**无需 APK**），支持可选同龄用户对比并在缺少凭据/年龄或网络超时时安全降级，详见 [每日睡眠汇总说明](docs/sleep_summary.md)。

> 小米在不同地区、设备和账号上返回的字段并不完全相同。项目严格区分“没有数据”与“同步失败”，不会将接口错误当作零值。

### 周期估计边界与可选原生皮温回放

- **非医疗 / 非避孕声明**：所有经期、排卵日与易孕期估计均**不用于避孕、医疗诊断或治疗**。
- **排卵日不代表已确认**：`algo_curse` 数据结构不含“已确认 / 预测”区分标志；排卵日早于查询日期（`as_of`）仅表示日期已过去，不代表已确认排卵。
- **周期长度回退规则**：历史记录满 4 次时按历史推算，不足 4 次时只读回退云端 `curse` 配置；预测开关关闭时仅输出本地参考估计。
- **默认完全无需任何 APK**：绝大多数用户（包括所有手环与无皮温传感器手表）开箱即可使用全部 41 项指标、官方睡眠评分、每日皮温趋势与日历排卵估计。

<details>
<summary><strong>仅当绑定设备支持皮肤温度传感器且需要原生皮温排卵预测时展开</strong></summary>

仅当你运行 `mi-health-link devices` 确认返回 `"supports_skin_temperature": true`（例如 Xiaomi Watch S4），且希望排卵预测与小米运动健康 App 的本地皮温神经网络结果逐日对齐时，CLI 才会提示可选启用离线原生回放：

- **Docker 部署**：官方镜像默认已预装回放 Python 依赖（`unicorn`、`pyelftools`），但**绝不包含任何 APK 或 `.so` 二进制**；仅需设置 `MI_HEALTH_MENSTRUAL_APK` 并通过本地覆盖文件只读挂载你自备的合法兼容 APK，无需重装依赖或重新编译镜像；
- **本机 Python 虚拟环境部署**：需手动安装可选依赖 `pip install -e ".[menstrual-replay]"` 并显式配置 `MI_HEALTH_MENSTRUAL_APK`；
- 本仓库**不分发任何 APK 或 `.so` 二进制**，也不内置默认 APK 路径；
- 回放运行在无外网、禁止系统调用的离线 Unicorn ARM64 沙箱中，未配置或校验失败时自动回退日历基线估计。详细配置步骤见 [Docker 部署指南](docs/DOCKER.md#八进阶可选皮温手表原生排卵回放默认不需要)。

</details>

### 可选扩展：Nightscout 动态血糖与自动晨报

- **Nightscout 动态血糖**：如果欧态动态血糖仪等 CGM 设备能够把数据发送到你自己的 Nightscout，本项目可每 5 分钟同步到数据库（自托管 PostgreSQL 或兼容 Supabase）的 `glucose_samples` 表供 AI 分析，并可选通过独立 CGM 镜像程序对齐分钟后写回小米云 `blood_sugar` 通道并回读验证。未配置时完全不影响核心功能，安装说明见 [Supabase 从零部署指南 — Nightscout](DEPLOYMENT.md#nightscout)。
- **自动晨报（Automate + Slack）**：先完成主动查询验证后再按需配置，详见 [Automate 完整流程](docs/AUTOMATE_FLOW.md)、[Slack 自动触发晨报](docs/SLACK_SETUP.md) 与 [晨报唤醒说明](docs/WAKE_MONITOR.md)。

---

## 本地开发、测试与安全检查

默认核心安装只需要 `pip install -e .`（无需 `unicorn`、`pyelftools` 或 Node.js）：

```bash
python3 -m venv .venv
.venv/bin/pip install -e ".[dev]"

# 运行纯合成测试套件（无联网、无真实账号、无 APK 可完整运行）
PYTHON_DOTENV_DISABLED=1 .venv/bin/pytest -q

# 查看脱敏后的运行配置（不会打印密钥或 DSN 密码）
.venv/bin/mi-health-link show-config
```

- 仅当修改 Supabase OAuth 授权页源码 `web/oauth-consent.js` 时，才需要 Node.js 22 执行 `npm ci && npm run build:oauth` 并一并提交 `package-lock.json` 与 `src/mi_health_link/static/oauth-consent.js`。
- 公开仓库仅包含不读取外部 Secrets 的测试 CI（`.github/workflows/ci.yml`）与使用内置 `GITHUB_TOKEN` 的多架构镜像工作流（`.github/workflows/docker.yml`）。
- 提交前建议执行密钥扫描：`gitleaks dir . --redact`。更多开发规范见 [贡献指南](CONTRIBUTING.md)。

---

## 隐私、安全与原始健康 JSON

- **单用户隔离**：数据库无多租户隔离，请务必单人独立部署，不要与他人共用同一数据库或 MCP 实例。
- **什么是“原始健康 JSON”**：系统会把常用健康字段归一化入表，但 `raw_records.payload` 及饮食、锻炼等部分表的 `raw` 字段仍可能保留尚未完全拆解的原始小米 JSON（用于诊断、解析修正与兼容旧睡眠查询）。目前不支持通过单一开关彻底禁用全部 `raw` 保存，也不包含一键清除全部历史数据的命令；停止使用时请先停服务、撤销各令牌、删除 `.env` 与 `xiaomi-credentials.json`，再彻底销毁对应数据库及备份。
- **位置与外部服务边界**：若启用天气/城市解析，手机坐标在写入数据库和发往 Nominatim / Open-Meteo 前会先四舍五入至三位小数（约百米级），`get_morning_context` 仅返回省市区级名称；不通过公网 IP 推测位置，Uvicorn 已关闭客户端 IP access log。

完整隐私边界、安全响应流程与备份恢复策略见 [隐私与安全说明](PRIVACY.md)、[安全政策](SECURITY.md) 与 [备份与恢复指南](docs/BACKUP_AND_RESTORE.md)。

---

## 文档导航

| 类别 | 文档 | 说明 |
| --- | --- | --- |
| **首选部署** | [Docker 部署指南](docs/DOCKER.md) | Docker Compose 一键部署、本地 PG / 远程 PG / Supabase 对比、`stdio`、Keycloak 与安全加固 |
| **自托管详解** | [免 Supabase 自托管指南](docs/SELF_HOSTED_POSTGRES_OAUTH.md) | PostgreSQL 权限分离、`stdio`、Keycloak OAuth 2.1、Supabase 只读迁移核验与受控回退 |
| **运维保障** | [备份与恢复指南](docs/BACKUP_AND_RESTORE.md) | PostgreSQL / 凭据 / Keycloak 加密备份、停写恢复、权限复核与演练步骤 |
| **兼容托管** | [Supabase 从零部署指南](DEPLOYMENT.md) | 传统 Supabase + VPS + systemd 完整部署与可选功能配置 |
| **数据与工具** | [每日汇总报告说明](docs/daily_reports.md) / [每日睡眠汇总说明](docs/sleep_summary.md) | `get_daily_reports`（8 键 9 类 31 天）与 `get_sleep_summary`（云端优先）规则 |
| **自动晨报** | [Automate 完整流程](docs/AUTOMATE_FLOW.md) / [Slack 自动触发](docs/SLACK_SETUP.md) / [唤醒说明](docs/WAKE_MONITOR.md) | 手机解锁触发、降精度定位更新与 Slack 唤醒 ChatGPT 晨报 |
| **安全与隐私** | [隐私与安全说明](PRIVACY.md) / [安全政策](SECURITY.md) | 数据流、位置降精度、凭据边界、漏洞私密披露与泄露应急清单 |
| **项目与社区** | [项目现状](PROJECT_STATUS.md) / [路线图](ROADMAP.md) / [贡献指南](CONTRIBUTING.md) / [变更说明](CHANGELOG.md) | 已完成能力、已知限制、`v0.7.0` 首发计划、参与贡献与历史变更 |

---

## 开源许可证

本项目基于 [MIT License](LICENSE) 开源。你可以自由使用、修改和分发代码，但需保留原始版权声明与许可证文本。
