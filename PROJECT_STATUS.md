# mi-health-link 项目现状

> 更新日期：2026-12-15
> 当前定位：单用户、**自托管 PostgreSQL 优先**的小米运动健康数据同步与 MCP 后端（支持独立 PostgreSQL 16+ / Docker Compose、本地 `stdio`、远程 Keycloak OAuth 2.1，同时保留对既有 Supabase 的兼容）。它不是小米官方项目，也不是医疗器械。
> 发布计划：当前仓库正面向计划中的 **`v0.7.0`** 公开首发完善文档、容器编排与社区基础设施（首发前远端尚无 `0.7.0` 镜像，本地验证请通过 `docker compose build` 搭配 `--pull never`，详见 [docs/DOCKER.md](docs/DOCKER.md)、[ROADMAP.md](ROADMAP.md) 与 [CHANGELOG.md](CHANGELOG.md)）。

## 这个项目解决什么问题

`mi-health-link` 从小米运动健康云端读取个人健康数据，将已验证的数据归一化保存到你自己的数据库（**首选自托管 PostgreSQL 16+**，兼容已有 Supabase），再通过本地 `stdio` 或受 OAuth 2.1 保护的远程 MCP 接口提供给本机客户端或 ChatGPT。项目同时包含可选的睡醒触发晨报、天气与周期参考估计、Nightscout 动态血糖同步，以及验证小米接口行为的诊断工具。

推荐的使用方式是：每位使用者拥有自己独立的本机或 VPS、数据库、小米账号凭据与可选消息渠道。当前架构不支持多人共用同一套部署。

## 数据流概览

1. 本机或 VPS 使用本地保存的小米会话（`0600` 权限）访问小米健康云。
2. 普通同步把支持的 41 项指标直接归一化写入你的数据库（自托管 PostgreSQL 优先，或兼容 Supabase）；部分诊断与特殊端点仍可能保存原始响应。
3. 本机使用时，MCP 通过 `stdio` 进程管道与本地客户端通信（零网络端口暴露，无需 OAuth）；远程使用时，MCP 通过 HTTPS 反向代理对外暴露，并强制使用 OAuth 2.1 JWT（推荐自托管 Keycloak，兼容 Supabase Auth）限制为唯一允许的主体（`MCP_ALLOWED_SUBJECT`）。
4. 本机 MCP 客户端或 ChatGPT 按需读取健康数据、每日汇总、睡眠汇总、覆盖状态与晨报快照。
5. 可选的手机 Automate 可在解锁后通知 VPS；VPS 确认出现新的主睡眠后，通过 Slack 发送仅含 `report_id` 的触发消息。

---

## 已经完成的能力

### 存储、部署与认证（自托管 PostgreSQL 优先）

- **自托管 PostgreSQL 16+ 一等支持**：提供独立建表 SQL（`migrations/00000000_postgres_bootstrap.sql`，20 张表、触发器与 SQL 函数，不依赖 Supabase 专属角色）、`mi-health-link init-db` 幂等建表命令，以及最小权限运行角色脚本（`deploy/self-hosted/postgres-init/02_app_role.sh`）。
- **三种后端与连接路径清晰解耦**：
  - 本地自托管 PostgreSQL + `stdio`（免公网域名、免 HTTPS、免 OAuth）；
  - 远程 / 外部自托管 PostgreSQL + 自托管 Keycloak OAuth 2.1（RS256/ES256 JWKS、`iss`/`aud`/`exp`/`sub`/`scope` 校验，远程 HTTP 鉴权不可关闭）；
  - 兼容既有 Supabase 托管存储与 Supabase Auth OAuth 2.1，并提供严格只读源库的 `mi-health-link migrate-postgres` 迁移、自动一致性核验与受控回退文档。
- **生产化多架构 Docker 栈**：多阶段构建（`linux/amd64`、`linux/arm64`）、默认固定发布标签（`0.7.0`，不使用浮动 `:latest`）、非 root UID `10001`、只读根文件系统、`cap_drop: [ALL]`、白名单环境变量隔离、零 Docker Socket 挂载、结构化健康检查、`sync-loop` 周期同步守护进程、可选 `--profile keycloak` 与 GHCR 构建工作流（`.github/workflows/docker.yml`）；镜像默认已预装离线回放 Python 依赖但不包含任何 APK 或 `.so`。

### 小米账号、设备门控与数据防污染

- 支持**终端二维码扫码登录**（默认）与 `--password` 密码登录，以及 `serviceToken`、`ssecurity`、`passToken` 的原子本地保存（`0600`）与自动会话续期。
- **云端动态设备能力门控**（`source/get_source_list` + `product/get_config_info`，24 小时缓存、零硬编码型号表）：自动跳过绑定穿戴设备不支持的硬件专属指标；仅在检测到皮肤温度手表时，才在 CLI 中提示可选自备 APK 原生皮温排卵回放。
- **归一化入库防污染**：自动拦截 2010 年前手表未校时记录、丢弃全 0 / 越界哨兵记录，并置空未测出的生理子字段 `<= 0`，同时保留合法的相对皮温温差与减脂目标等 0/负数。
- 支持中国（`cn`）、新加坡（`sg`）、美国（`us`）、德国（`de`）、俄罗斯（`ru`）、印度（`i2`）等小米健康区域。
- 仅将小米实际返回过的健康键纳入发现注册表；支持增量同步、历史回填、分页、检查点、失败状态和数据覆盖区间（初次回填策略：睡眠最多 365 天、经期尽可能读取全历史、其余默认 30 天；手表睡眠优先于手机睡眠）。

### 已归一化或可读取的健康数据（41 项 + 按需日报）

当前代码覆盖 **41 项**可查询归一化指标：

- 睡眠及睡眠阶段；
- 步数、距离、热量、中高强度活动、有效站立；
- 心率、静息心率、血氧、压力、异常心搏事件；
- 体温趋势、单次体温、体温特征；
- 体重和身体成分；
- 锻炼记录、训练负荷、活力值、PAI、跑力与成绩预测；
- 经期边界、经期症状、日历基线周期预测与仅限皮温设备可选的原生皮温回放（`algo_curse`）；
- 12 项扩展心率/单点/睡眠与动态指标（其中 `body_momentum` 与 `light_sensitivity_value` 采用「睡眠计划激活 + 云端 `sleep_rhythm` 支持 + `> 0` 轻量探测」三重前置门控且入库过滤 `<= 0`）；
- 5 项独立端点指标（`sleep_animal`、`sleep_diary`、`sleep_wake_circle`、`mc_ecg`、`mc_blood_pressure`），入库前剥离账号/设备标识与原始医疗下载链接，且默认不注入晨报快照；
- 饮食、餐次与食物明细；
- 单点血糖、可选 Nightscout 血糖与实验性连续血糖镜像。

并非每个小米账号、设备或地区都会返回全部指标。系统明确区分“无数据”与“接口失败”，不会把错误伪装为零值。

### MCP 工具集与访问控制

已提供以下 MCP 能力：

- `get_available_metrics`：列出可用指标；
- `get_health_data` / `get_health_bundle`：查询单指标或批量多项指标及服务端摘要；
- `get_data_coverage`：查询各指标已同步时间覆盖区间；
- `sync_now` / `backfill_health_data` / `get_sync_status`：触发最近同步或历史回填并轮询任务状态；
- `get_morning_context`：通过不可变 `report_id` 读取固定晨报上下文；
- `get_cycle_summary`：读取经期历史统计、日历基线估计与可选原生回放状态；
- `get_user_profile`：按需只读查询小米云个人资料、每日目标与活力三环（不写库，生日默认隐藏，显式 `include_birth=true` 时才返回）；
- `get_daily_reports`：按需向小米云只读拉取 8 键 9 类每日汇总报告（单次最多 31 天，不入库、不猜单位、多天自动压缩明细）；
- `get_sleep_summary`：云端日报优先（**无需 APK**）的每日睡眠汇总，输出时长、分期、效率、7 天入睡规律性、分项评估及可选同龄对比与安全降级；
- `repair_intensity_from_heart_rate`：根据心率阈值预览缺失的中高强度活动分钟，仅在显式 `confirm_write=true` 后写入并回读验证。

### 晨报链路与受保护写入工具

- 手机解锁（`/api/wake-probe`）与降精度位置更新（`/api/location-update`）使用独立 Bearer 鉴权接口；解锁接口立即返回 `202` 并在后台同步；同一条逻辑睡眠永久只触发一次报告，并生成不可变上下文快照。
- Slack 优先使用用户 OAuth 令牌以用户身份发送仅含 `report_id` 的触发消息，旧 Webhook 保留兼容。
- 手工血糖、实验性 CGM 镜像与中高强度活动修复工具均属于可能修改云端数据的受保护写入路径，需谨慎显式触发。

### 测试与公开 CI

- 测试套件覆盖 PostgreSQL 与 Supabase 双存储路径、归一化防污染、41 项指标、OAuth 2.1（Keycloak 与 Supabase）、本地 `stdio` 与远程 HTTP MCP、按需每日汇总、云端优先睡眠汇总、周期回放、晨报、位置隐私、饮食、锻炼、血糖与强度修复。
- 公开仓库 CI（`.github/workflows/ci.yml`）仅运行无外部 Secrets 的自动化测试（含真实 PostgreSQL 16 隔离测试）；`.github/workflows/docker.yml` 负责多架构镜像冒烟测试与使用内置 `GITHUB_TOKEN` 的 GHCR 发布流程。

---

## 部分完成或已知限制

### 晨报渲染与覆盖状态语义

`get_morning_context` 已返回完整结构化数据，但当 `data_coverage` 为 `partial` 或 `sync_failed` 时，部分模型在缺乏更紧凑的 `report_brief` 时仍可能误判为“完全没有数据”。更稳健的 `report_brief` 与覆盖渲染规范仍在规划中。

### 日历来源尚未接入

晨报结构预留了日历字段，但当前固定为 `not_connected`，Structured / 小米日历聚合与任务写入尚未实现。

### 锻炼恢复时间尚未标准化

锻炼记录中的 `recover_time` 原始编码已保留在 `recover_time_code`，但上游单位与换算规则尚未最终确认，因此 `recovery_min` 保持为空，项目不会擅自猜测单位。

### 原始 JSON 尚未完全退出

普通同步已优先直接写入归一化表，但特殊端点、手工 `probe`、旧睡眠自动触发查询及饮食/锻炼表的 `raw` 字段仍可能保留原始小米响应，仓库暂无自动清空旧 `raw_records` 的迁移。

### 全新独立环境的端到端复验

PostgreSQL 建表、Docker 冒烟测试、只读迁移核验与权限脚本均已覆盖自动化测试，但在不同云厂商 VPS、反向代理版本、Keycloak DCR 策略及全新 Supabase 控制台界面上的端到端演练仍需随着首发反馈持续补充。

---

## 已设计但尚未实现（不视为当前能力）

以下内容仅作方向记录，详见 [ROADMAP.md](ROADMAP.md)，**不应**视为当前已交付能力：

- 基于个人基线的完整异常检测与持久化健康告警引擎；
- 交互式健康趋势 Web 看板 / UI；
- 自动化数据保留策略与一键导出/彻底擦除 CLI 工具；
- 不依赖用户自备兼容 APK 的纯算法皮温排卵神经网络模型；
- 真正的日历聚合与提醒写入；
- 多用户、多租户隔离的共享服务模式；
- 经过验证并标准化的锻炼恢复时长字段。

---

## 适合与不适合的使用场景

**适合**：
- 熟悉 Docker、PostgreSQL、Linux 命令行与基础网络/HTTPS 运维的个人用户；
- 重视健康数据主权、希望将小米健康数据保存在自己机器或 VPS 的人；
- 个人健康记录分析、趋势回顾与非医疗自动化探索。

**不适合**：
- 多人共用同一数据库或同一部署实例；
- 医疗诊断、紧急告警或避孕决策；
- 无法接受第三方地理编码/天气服务的用户（若启用天气与城市解析）；
- 期待零运维、开箱即用的商业消费者 App。

---

## 相关文档

- 架构演进与 `v0.7.0` 计划见 [路线图](ROADMAP.md)
- 首选容器部署见 [Docker 部署指南](docs/DOCKER.md) 与 [免 Supabase 自托管指南](docs/SELF_HOSTED_POSTGRES_OAUTH.md)
- 数据备份与恢复见 [备份与恢复指南](docs/BACKUP_AND_RESTORE.md)
- 隐私边界与漏洞披露见 [隐私与安全说明](PRIVACY.md) 与 [安全政策](SECURITY.md)
- 兼容托管部署见 [Supabase 从零部署指南](DEPLOYMENT.md)
- 历史变更记录见 [变更说明](CHANGELOG.md)
