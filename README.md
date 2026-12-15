# mi-health-link

[![CI](https://github.com/alotofganlan/mi-health-link/actions/workflows/ci.yml/badge.svg)](https://github.com/alotofganlan/mi-health-link/actions/workflows/ci.yml)
[![Docker Image](https://github.com/alotofganlan/mi-health-link/actions/workflows/docker.yml/badge.svg)](https://github.com/alotofganlan/mi-health-link/pkgs/container/mi-health-link)
![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-3776AB)
![License: MIT](https://img.shields.io/badge/license-MIT-green)

`mi-health-link`（显示名：**Mi Health Link**）是一个自托管的小米运动健康同步与 MCP 服务项目。它会把你的小米健康数据定期保存到自己的数据库（支持独立自托管 PostgreSQL 16+，也兼容原有 Supabase），并在 MCP 客户端或 ChatGPT 中添加一个名为 `Mi Health Link` 的自定义 MCP 应用（支持本地 `stdio` 或 Keycloak / Supabase OAuth 2.1 远程连接）。连接完成后，你可以直接让助手查询睡眠、活动、心率、锻炼和经期记录，也可以比较最近 7 天或 30 天的变化。

项目支持 **Docker 一键部署**与 **终端二维码扫码登录**，按单用户方式设计且**不强依赖 Supabase**：本机使用只需自己的小米账号与自托管 PostgreSQL（通过 `stdio` 直连）；远程接入 ChatGPT 则需准备自己的小米账号、VPS、公网 HTTPS 域名，以及自托管 PostgreSQL + Keycloak（或传统 Supabase 项目）与 ChatGPT 授权。它不是小米官方项目，也不能代替医疗诊断或避孕建议。

## Docker 快速开始（推荐）

官方镜像发布于 GHCR（`ghcr.io/alotofganlan/mi-health-link`，支持 `linux/amd64` 与 `linux/arm64`，非 root 只读运行）：

```bash
git clone https://github.com/alotofganlan/mi-health-link.git
cd mi-health-link
cp .env.example .env && chmod 600 .env
# 在 .env 中填入 POSTGRES_ADMIN_PASSWORD 和 POSTGRES_APP_PASSWORD

docker compose up -d postgres
docker compose run --rm mcp login        # 终端扫码登录小米账号（默认二维码，--password 切回密码）
docker compose run --rm mcp discover     # 首次发现并同步初始历史数据
docker compose up -d mcp sync            # 启动 MCP 服务（127.0.0.1:8765）与 15 分钟增量同步
```

完整容器编排、本机 `stdio` 直连、可选 Keycloak OAuth 与安全加固细节见 [Docker 部署指南](docs/DOCKER.md)。

## 我应该看哪份文档

| Purpose | Document |
| --- | --- |
| 先了解项目能做什么 | 继续阅读本 README |
| **Docker / Docker Compose 一键部署与扫码登录（推荐）** | [Docker 部署指南](docs/DOCKER.md) |
| 免 Supabase 自托管（PostgreSQL + stdio / Keycloak OAuth + 迁移核验与回退） | [免 Supabase 自托管指南](docs/SELF_HOSTED_POSTGRES_OAUTH.md) |
| 从全新的 Supabase 和 VPS 开始部署 | [从零部署指南](DEPLOYMENT.md) |
| 配置手机解锁和位置更新 | [Automate 完整流程](docs/AUTOMATE_FLOW.md) |
| 让 Slack 自动触发 ChatGPT 晨报 | [Slack 自动触发晨报](docs/SLACK_SETUP.md) |
| 查看按需每日汇总报告（8 键 9 类、31 天）规则 | [每日汇总报告说明](docs/daily_reports.md) |
| 查看每日睡眠汇总、云端日报优先与可选回退规则 | [每日睡眠汇总说明](docs/sleep_summary.md) |
| 查看已经完成和仍在设计的功能 | [项目现状](PROJECT_STATUS.md) |
| 查看各版本公开更新内容 | [变更说明](CHANGELOG.md) |
| 了解健康数据、位置和第三方服务的隐私边界 | [隐私与安全说明](PRIVACY.md) |

第一次部署建议先按部署指南完成主动查询，确认 ChatGPT 能读取健康数据后，再配置 Automate 和 Slack。

## 它是怎样工作的

部署后，数据会按下面的顺序流动：

```text
小米运动健康账号
        ↓
VPS / 本机定期从小米云同步数据
        ↓
自己的数据库（自托管 PostgreSQL 或 Supabase）
        ↓
Mi Health Link MCP 服务（远程 OAuth HTTP 或本地 stdio）
        ↓
ChatGPT 或本地客户端中的 Mi Health Link 应用
```

这里的 MCP 是 ChatGPT 及本地客户端调用外部工具的一种协议。这个项目提供 `Mi Health Link` MCP 服务，由自托管 PostgreSQL + Keycloak（或本地 `stdio`、或兼容的 Supabase）负责数据保存与登录授权；小米凭据、数据库密码或 Supabase Secret key 等敏感信息只保存在你自己的服务器或本机，不会交给 ChatGPT。

## 目前可以做什么

已经完成的主要功能包括：

- 支持**终端二维码扫码登录**（默认）与 `--password` 密码登录小米账号，并在会话过期后由 `passToken` 自动刷新；
- **云端动态设备能力门控**：通过小米云端设备列表与产品配置（24 小时缓存、零硬编码型号表）自动识别绑定手环/手表的硬件能力，自动跳过设备不支持的硬件专属指标（如 `mc_ecg`、`mc_blood_pressure`、`temperature_*`、`running_ability_index`、`grade_prediction`、`pai` 及睡眠节律指标），同时仍支持显式 `--key` 覆盖；
- **异常占位值与时钟异常拦截**：归一化层自动拦截 2010 年前手表未校时记录、丢弃无数据全 0 / 越界记录（如全 0 成绩预测/跑力指数、`bpm=0`、全 0 体动/光感），并将未测出的生理子字段 `<= 0`（如穿袜称重的体脂/骨量/代谢、睡眠血氧 `0`/`-1`、皮温 `baseline_c=0`、锻炼 `min_hr=0`/`avg_pace=0` 及负哨兵值）置空，同时完整保留相对皮温温差、减脂目标等合法 0/负数；
- 把小米返回的数据整理成便于查询和比较的健康指标，并在部分同步与诊断流程中保留原始记录；
- 定期同步并归一化 **41 项健康指标**（本次新增 **17 项**）：覆盖睡眠、步数、心率、静息心率、血氧、压力、体温、锻炼、体重、饮食、经期、血糖，以及 12 项扩展心率/单点/睡眠与动态指标（`high_heart_rate`、`low_heart_rate`、`max_heart_rate`、`min_heart_rate`、`single_heart_rate`、`single_spo2`、`single_stress`、`watch_night_sleep`、`watch_daytime_sleep`、`dynamic`，以及默认不自动拉取、可按需显式指定同步的 `body_momentum`、`light_sensitivity_value`）和 5 项独立端点指标（`sleep_animal`、`sleep_diary`、`sleep_wake_circle`、`mc_ecg`、`mc_blood_pressure`）；
- 在 ChatGPT 中查询某一天的数据，或比较 7 天、30 天和更长时间的趋势；17 项新增指标均支持 MCP 按需查询/同步/回填，但默认不注入每日晨报快照，以避免重复统计、高密度数据噪音或暴露睡眠日记与医疗详情；其中 `body_momentum`（体动）与 `light_sensitivity_value`（光感）为每分钟一条的睡眠计划底层传感器数据，默认不自动拉取，仅在同时满足「开启睡眠计划（`sleep_wake_circle`）+ 绑定设备在小米云端动态下发的 `sleep_rhythm` 支持列表内 + 轻量探测到 `> 0` 真实数据」三重前置条件（或手动显式指定）时才拉取，且入库严格过滤 `<= 0`（0 和负数不写入数据库）；运动扩展指标同样只落库 `> 0` 有效值；
- 通过 `get_cycle_summary` 与晨报上下文提供经期/排卵周期汇总，支持日历规则基线估计与可选的离线原生皮温算法回放（`algo_curse`）；
- `get_user_profile` 按需读取小米云资料和目标。默认返回身高（cm）、资料体重和初始体重（kg）、性别、年龄及历史最高心率（bpm）。显式传入 `include_birth=true` 可查询生日。
  - `regular_goal_list` 按云端顺序返回每一环的类型、目标和单位。`third_ring` 单列第三环，支持有效站立（次）或中高强度活动（分钟）。缺失时返回 `null`，未知类型保留字段编号。
  - `daily_goals` 提供步数、热量（千卡）、有效站立（次）和睡眠（分钟）目标。展示三环时以 `regular_goal_list` 为准。
- 通过 `get_daily_reports` 按需向小米云只读拉取 **8 个键、9 类**每日汇总报告（`sleep`、`heart_rate` 含心率区间、`spo2`、`stress`、`steps`、`calories`、`valid_stand`、`intensity`），单次最多查询 **31 天**（含首尾）；不写入数据库、不改变原有原始查询与同步结构，不猜测字段单位，多天查询自动压缩明细数组；
- 通过 `get_sleep_summary` 提供兼容小米运动健康规则的每日睡眠汇总（睡眠时长、分期占比、睡眠效率、7 天入睡规律性与分项评估标签）：默认优先按需读取小米云端每日睡眠报告获取官方评分、分期、生命体征与评估代码（**无需 APK**），仅在云端评分缺失或不可用时按需回退可选离线原生睡眠评分回放（复用 `MI_HEALTH_MENSTRUAL_APK` 与 `.[menstrual-replay]`）或已存评分，并支持可选小米云同龄用户评分对比；未配置或不可用时自动安全降级；
- 生成包含昨晚睡眠、昨日健康、天气和趋势信息的晨报；
- 通过 OAuth 限制只有指定的单用户主体（`MCP_ALLOWED_SUBJECT`）能够连接远程 MCP，支持自托管 PostgreSQL + Keycloak（或兼容 OIDC/OAuth 2.1 授权服务）以及本地 `stdio` 模式，同时保留原 Supabase 存储与鉴权默认兼容；
- 提供只读源库迁移工具（`mi-health-link migrate-postgres`）与一致性核验，支持平滑迁移至自托管 PostgreSQL 及受控回退；
- 可选接入 Nightscout、手机位置、Automate 和 Slack。

小米在不同地区、设备和账号上返回的字段并不完全相同。小米 App 中显示某项数据，也不代表云端接口一定会返回同样的内容。项目会区分“没有数据”和“同步失败”，避免把接口错误当成零值。

### 周期估计与可选原生回放的限制

- **仅供健康记录参考**：所有经期、排卵日与易孕期结果（无论来自日历基线还是原生算法回放）均**不用于避孕、医疗诊断或治疗**。
- **排卵日不代表已确认**：小米 `algo_curse` 数据结构本身不含“已确认 / 回顾 / 预测”区分标志；排卵日早于查询日期（`as_of`）仅表示日期已过去，**不代表已确认排卵**。
- **周期长度规则与回退**：沿用兼容小米运动健康 3.62.0 的优先级——历史记录满 4 次时由历史经期推算周期/经期长度，不足 4 次时回退云端 `curse` 配置；如果 App 预测开关关闭，输出仅作为本地参考估计。
- **默认无需任何 APK**：绝大多数用户（含全部无皮温传感器设备）开箱即可使用全部 41 项健康指标、官方睡眠评分、每日皮温曲线与日历排卵预测，无需提供或配置任何 APK；仅当你通过 `mi-health-link devices` 确认绑定了**支持皮肤温度传感器的手表**（如 Watch S4）且希望排卵预测与小米 App 本地神经网络结果逐日一致时，CLI 才会提示可选配置自备合法 APK 与 `.[menstrual-replay]`（仓库不分发任何 APK 或 `.so` 二进制，详见 [Docker 部署指南](docs/DOCKER.md) 末尾进阶折叠说明）。
- **可选小米云同龄睡眠对比**：`get_sleep_summary` 仅在获得有效睡眠评分（`1..100`）时，才会按需尝试向小米云发起只读查询以计算同龄用户分位（优先使用可选环境变量 `MI_HEALTH_USER_AGE` / `MI_HEALTH_USER_BIRTHDAY`，否则只读查询个人资料获取年龄，不猜测默认值）；若本地未配置小米凭据、缺少真实年龄、请求超时或接口不可用，自动安全降级为 `unavailable` 且不暴露凭据、年龄、生日或原始报错。

仍在设计或尚未完全支持的内容包括小米日历和训练恢复时间标准化。具体进度见[项目现状](PROJECT_STATUS.md)，本次更新摘要见[变更说明](CHANGELOG.md)。

## 部署前需要准备

- 一个已经产生健康记录的小米账号；
- 一个自己的数据库与授权方案（二选一）：
  - **免 Supabase 自托管（推荐）**：PostgreSQL 16+（本地 `stdio` 无需 OAuth，远程接入可搭配 Keycloak），详见[免 Supabase 自托管指南](docs/SELF_HOSTED_POSTGRES_OAUTH.md)；
  - **传统 Supabase 兼容路径**：一个 [Supabase](https://supabase.com/) 账号，详见[从零部署指南](DEPLOYMENT.md)；
- 若需远程接入 ChatGPT：一台 Ubuntu VPS、一个指向 VPS 并支持 HTTPS 的域名，以及支持自定义 MCP 应用或开发者模式的 ChatGPT 账号或工作区；
- 能够通过 SSH 登录 VPS，并执行基本的 Linux 命令。

如果只想在 ChatGPT 或本地客户端中主动查询数据，不需要安装 Automate，也不需要 Slack。它们只用于手机解锁检测、位置更新和自动晨报。

## 从零部署

若采用免 Supabase 自托管（PostgreSQL + `stdio` / Keycloak），请直接查看[免 Supabase 自托管指南](docs/SELF_HOSTED_POSTGRES_OAUTH.md)。下方以传统 Supabase 路径为例概览完整过程（详细步骤见[从零部署指南](DEPLOYMENT.md)），方便你判断每一步在做什么。

### 1. 创建 Supabase 项目

注册 Supabase 后，新建一个项目，并在 SQL Editor 中运行：

```text
migrations/00000000_bootstrap.sql
```

这会建立保存小米原始数据、睡眠记录、健康指标和晨报状态所需的数据库表。之后还需要在 Supabase Auth 中创建一个登录用户；这个用户供你连接 ChatGPT 插件时使用，不是小米账号。

### 2. 在 VPS 安装项目

```bash
git clone https://github.com/alotofganlan/mi-health-link.git
cd mi-health-link
python3 -m venv .venv
.venv/bin/pip install --upgrade pip
.venv/bin/pip install -e .
cp .env.example .env
cp xiaomi-credentials.example.json xiaomi-credentials.json
chmod 600 .env xiaomi-credentials.json
```

然后在 `.env` 中填写 Supabase 项目地址、服务器密钥和小米账号所在区域。不要把 Supabase Secret key、`xiaomi-credentials.json` 或小米登录信息提交到 Git。

### 3. 登录小米并同步数据

```bash
.venv/bin/mi-health-link login
.venv/bin/mi-health-link discover
```

`login` 会引导你完成小米登录；`discover` 会读取小米实际返回的健康项目，并开始同步历史记录。确认数据已经写入 Supabase 后，再启用每 15 分钟运行一次的 systemd timer。

### 4. 启动 MCP 服务

在 `.env` 中补充 MCP 地址、Supabase Auth 地址和允许登录的用户 UUID，然后安装项目提供的 MCP systemd service。服务默认只监听 `127.0.0.1:8765`，再由 Caddy、Nginx 或其他反向代理提供公网 HTTPS。

不要把 `8765` 端口直接暴露到公网。

### 5. 配置 Supabase OAuth

在 Supabase Dashboard 中启用 OAuth 2.1 Server 和 Dynamic Client Registration。授权页面由这个项目提供；当 ChatGPT 连接时，你会先用刚才创建的 Supabase Auth 用户登录，再确认是否允许访问。

这里使用 OAuth 是为了让 ChatGPT 获得访问 MCP 的短期授权。ChatGPT 不需要、也不应该知道 Supabase Secret key。

### 6. 把 Mi Health Link 添加到 ChatGPT

在 ChatGPT 的应用设置中启用开发者模式，然后创建自定义应用：

```text
名称：Mi Health Link
MCP 地址：https://你的域名/mcp
认证方式：OAuth
```

完成登录和工具扫描后，新建一个对话，选择 `Mi Health Link`，先尝试：

```text
列出你现在可以读取的健康指标。
```

再尝试：

```text
读取最近 7 天的睡眠，比较总时长、入睡时间和深睡变化。
```

ChatGPT 能否创建自定义 MCP 应用取决于套餐、工作区角色和管理员设置。当前支持范围以 [OpenAI 的说明](https://help.openai.com/en/articles/12584461-developer-mode-and-mcp-apps-in-chatgpt)为准。

### 7. 按需配置自动晨报

主动查询正常后，再决定是否配置自动晨报。手机上的 Automate 会在解锁时通知 VPS，并在移动超过设定距离后更新位置；VPS 确认小米出现新的主睡眠记录后，再通过 Slack 触发 ChatGPT 生成晨报。

这部分涉及两个 HTTP 请求、状态码判断、失败重试和 Slack 事件任务。手机 Flow 见 [Automate 流程说明](docs/AUTOMATE_FLOW.md)，Slack 应用、用户令牌、频道和 ChatGPT 触发任务见 [Slack 自动触发晨报](docs/SLACK_SETUP.md)，服务端判断规则见 [晨报唤醒说明](docs/WAKE_MONITOR.md)。

#### ChatGPT 晨报任务 Prompt

将下面的内容复制到 ChatGPT 的 Slack 任务中：

```text
监听这个 Slack 频道的新消息。只有消息包含“Xiaomi Health morning report ready”时才继续，否则忽略。

从消息中读取 report_id 和 report_kind，并调用 Mi Health Link MCP 的 get_morning_context(report_id)。逐项检查返回内容和 data_coverage 后生成中文晨报。已有数据正常分析；partial 或 sync_failed 只表示覆盖可能不完整，不代表所有字段都不存在。不要猜测缺失数据、坐标、天气或健康值，也不要重复等待同一个 report_id 更新。

晨报回复在 ChatGPT 中。不要把完整健康内容重新发送到 Slack；Slack 只保留固定触发语、report_id、report_kind 和标题。
```

## 可选：接入 Nightscout 动态血糖

如果欧态动态血糖仪能够把数据发送到你自己的 Nightscout，本项目可以继续转播这些血糖记录。完整链路是：

```text
欧态动态血糖仪
        ↓
Nightscout
        ↓
VPS 每 5 分钟读取一次新数据
        ↓
Supabase 的 glucose_samples 表
        ↓
CGM 镜像程序
        ↓
写回小米云的 blood_sugar 动态血糖通道
```

Nightscout 在这里是动态血糖仪和本项目之间的数据来源，Supabase 保存同步后的血糖记录，方便 ChatGPT 查询和进行趋势分析。随后，独立的 CGM 镜像程序会从数据库读取尚未处理的新记录，把时间对齐到分钟，检查重复值和同一分钟的冲突，再写回小米云并进行回读验证。

这是可选功能：项目不会替你创建 Nightscout，也不要求没有动态血糖仪的用户配置它。Nightscout 地址和访问令牌只应保存在 VPS 的 `.env` 或受保护的 Nightscout 配置文件中。安装方法见[从零部署指南中的 Nightscout 部分](DEPLOYMENT.md#nightscout)。

## 在 ChatGPT 中怎么用

查询新日期或新指标时，在该条消息中选择或提及 `Mi Health Link`。例如：

```text
整理昨天的睡眠、步数、心率、压力和锻炼情况。没有数据的项目不要猜。
```

```text
比较最近 30 天和之前 30 天的静息心率、睡眠时长和运动量。
```

```text
预计还有多久进入经期？同时说明预测依据和数据是否完整。
```

如果只是继续讨论刚刚查到的结果，通常不需要重复调用应用。

## 本地开发、依赖和测试

默认核心安装只需要 `pip install -e .`（不依赖 `unicorn`、`pyelftools` 或 Node.js）：

- **开发与测试依赖**：`.venv/bin/pip install -e ".[dev]"`（`pytest`、`respx`）；
- **进阶可选依赖**（仅限绑定了皮肤温度手表且需要 1:1 复现小米 App 原生皮温排卵模型时使用）：`.venv/bin/pip install -e ".[menstrual-replay]"`（`unicorn`、`pyelftools`）。

```bash
python3 -m venv .venv
.venv/bin/pip install -e ".[dev]"
```

运行测试（未配置 `MI_HEALTH_MENSTRUAL_APK` 时，依赖真实 APK 的回放测试会自动跳过）：

```bash
PYTHON_DOTENV_DISABLED=1 .venv/bin/pytest -q
```

公开仓库的 GitHub Actions 仅包含不读取外部 Secrets 的测试工作流（`.github/workflows/ci.yml`）和多架构 GHCR 镜像构建工作流（`.github/workflows/docker.yml`，仅使用 GitHub 内置 `GITHUB_TOKEN`），不包含 VPS 部署、凭据探测或 APK 分析工作流。

OAuth 授权页的 JavaScript 已经随 Python 包一起发布，普通部署不需要安装 Node.js。只有修改 `web/oauth-consent.js` 时，才需要使用 Node.js 22 重新打包：

```bash
npm ci
npm run build:oauth
```

构建后需要同时提交 `package-lock.json` 和生成的 `src/mi_health_link/static/oauth-consent.js`。

公开仓库前可以使用 gitleaks 检查待发布文件：

```bash
gitleaks dir . --redact
```

仓库中的 `.gitleaks.toml` 只允许四个明确的文档占位符和测试假值。

查看脱敏后的配置状态：

```bash
.venv/bin/mi-health-link show-config
```

`show-config` 不会直接输出 `.env` 中的密钥。排查问题时也不要把完整 `.env`、小米 Cookie、`passToken`、`ssecurity` 或 Supabase Secret key 粘贴到聊天和 issue 中。

## 隐私和安全

健康数据保存在你自己的 PostgreSQL 或 Supabase 数据库中。远程 MCP 服务会检查 OAuth token、scope 和允许登录的用户 UUID；数据库中的健康表不会直接开放给 ChatGPT。

### 什么是“原始健康 JSON”

小米接口返回的是一组 JSON 数据。项目会把其中常用的内容整理成睡眠时长、心率、步数、锻炼时间等独立字段，方便 ChatGPT 查询和比较；在部分同步、接口探索和故障诊断流程中，也会保留一份尚未完全整理的原始记录。数据库里的 `raw_records.payload`，以及部分健康表中的 `raw` 字段，保存的就是这类内容。

原始 JSON 可能包含精确测量时间、睡眠阶段、来源记录编号、设备或数据来源标识，以及当前版本尚未识别的小米字段。保留它有助于以后修正解析规则或找回新指标，但也意味着数据库中保存的信息可能比晨报实际展示的更多。常规晨报和趋势分析主要使用整理后的字段；具体有哪些内容会被 MCP 返回，仍取决于调用的工具，不能把原始表当作可以公开的数据。

目前还不能通过一个开关完全停止保存所有原始 JSON：睡眠自动触发等旧查询仍会读取 `raw` 中的 `sleep_day`、`sleep_source` 等字段，饮食、锻炼和诊断功能也可能使用原始内容。项目当前没有统一的数据保留期限，也没有一键删除全部数据的命令。停止使用时，最直接的完整删除方式是销毁自己的 Supabase 项目；不要把数据库导出、备份或诊断输出上传到 GitHub。每位使用者都应使用独立的 Supabase 项目，不要和朋友共用同一个数据库。

如果启用天气功能，手机坐标会发送到自己的 VPS，VPS 可能再向 Nominatim 和 Open-Meteo 查询地点与天气。项目不会使用公网 IP 推测位置。新增的 5 项独立端点指标在入库前会剥离账号/设备标识与原始医疗文件下载链接，且不进入晨报快照；可选原生皮温回放在无外网、禁用系统调用的离线 Unicorn 沙箱中运行，本地缓存以 `0600` 权限保存。准备公开部署或邀请朋友使用前，请先阅读[隐私与安全说明](PRIVACY.md)。

## 相关文档

- [Docker 部署指南](docs/DOCKER.md)：官方多架构镜像、Docker Compose 一键部署、终端扫码登录、本机 `stdio` 与安全加固；
- [免 Supabase 自托管指南](docs/SELF_HOSTED_POSTGRES_OAUTH.md)：独立 PostgreSQL 建表、本地 `stdio`、Keycloak 自托管远程 OAuth、只读迁移核验与回退步骤；
- [从零部署指南](DEPLOYMENT.md)：Supabase、VPS、OAuth、ChatGPT 和自动晨报的完整步骤；
- [项目现状](PROJECT_STATUS.md)：已经完成、部分完成和尚未实现的功能；
- [变更说明](CHANGELOG.md)：公开版本的重要变更记录（41 项指标、周期回放限制与公开 CI 收敛）；
- [隐私与安全说明](PRIVACY.md)：敏感数据、第三方服务和公开前检查；
- [Automate 完整流程](docs/AUTOMATE_FLOW.md)：手机端所有 Block 的连接和参数；
- [Slack 自动触发晨报](docs/SLACK_SETUP.md)：创建 Slack App、获取用户令牌、连接 ChatGPT、测试触发和排错；
- [晨报唤醒说明](docs/WAKE_MONITOR.md)：解锁检测、位置与晨报生成规则；
- [每日汇总报告说明](docs/daily_reports.md)：`get_daily_reports` 8 键 9 类按需云端查询、31 天窗口、空值语义与多天压缩说明；
- [每日睡眠汇总说明](docs/sleep_summary.md)：`get_sleep_summary` 云端日报优先（无需 APK）、指标规则、缺分可选原生回退与同龄对比降级说明。

## 开源许可证

本项目使用 [MIT License](LICENSE)。你可以自行使用、修改和分发代码，但需要保留许可证和版权声明。
