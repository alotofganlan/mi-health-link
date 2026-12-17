# 变更说明（Changelog）

本文件记录 `mi-health-link` 公开仓库的重要版本更新。

## v0.7.0 — 2026-12-15

<!-- auto-update: manual -->

### 容器部署、发布治理与供应链安全

- **多阶段生产容器镜像与一体化编排（`Dockerfile` / `docker-compose.yml` / `deploy/docker-entrypoint.sh`）**：
  - 提供 `linux/amd64` 与 `linux/arm64` 双架构非 root（UID/GID `10001`）最小化镜像，支持只读根文件系统、`sync-loop` 周期增量同步守护进程、`/health` 健康检查与一键自托管 PostgreSQL 16 / Keycloak OAuth 2.1 编排。
  - 修复 `Dockerfile` 构建阶段 `|| true` 掩盖依赖安装错误的问题，统一在 `set -eu` 下严格校验安装与清理步骤。
  - **默认发布镜像预装开源 APK 回放依赖**：默认安装 `.[menstrual-replay]` 开源依赖（`unicorn`、`pyelftools`，双架构 manylinux wheel），**不包含任何 APK 或专有 `.so` 二进制**；用户仅需按需只读挂载自备合法 APK 并配置 `MI_HEALTH_MENSTRUAL_APK` 即可直接使用离线回放（核心 Python 包安装仍保持 `menstrual-replay` 为可选依赖，本地构建亦可通过 `INSTALL_EXTRAS=none` 跳过）。
- **分通道发布策略与失败隔离（`.github/workflows/docker.yml` / `scripts/release_tools.py`）**：
  - `main` 分支仅发布 `main` 与不可变 `sha-<short>` 镜像标签，不再更新 `latest` 或数字版本标签。
  - 仅正式稳定版本标签（`vX.Y.Z`）在通过版本一致性校验、完整测试集、安全扫描、本地镜像冒烟测试、双架构清单校验、按 digest 回拉验证及构建来源证明（Attestation）后，才原子提升固定数字标签（`0.7.0`、`0.7`）并最后更新 `latest`，确保任意阶段失败都不会提前污染 `latest`。
  - 正式发布自动生成 GitHub Release 说明，并附带可供升级器校验的清单资产 `mi-health-link-update.json`（及 `.sha256` 校验文件）；`auto_update` 默认严格关闭（`false`，需人工确认升级），仅在显式标记兼容且相对上一稳定版本无数据库迁移变更时才允许开启。
- **CI 与镜像安全扫描（`.github/workflows/ci.yml` / `.github/workflows/docker.yml`）**：
  - 新增 Trivy 文件系统/配置/凭据扫描与本地构建镜像漏洞扫描、`pip-audit` 依赖漏洞审计及 `bandit` Python 静态安全分析，全流程保持公共 Fork 安全（不依赖自定义 Secrets）。

### 核心功能与数据质量改进

- **小米账号终端扫码登录与设备诊断 CLI（`auth.py` / `cli.py`）**：默认提供终端二维码扫码登录（支持 `--password` 回退），并新增 `devices` 子命令查看绑定穿戴设备与皮肤温度能力。
- **云端动态设备能力门控与睡眠节律前置门控（`device_capabilities.py` / `sleep_rhythm_gate.py`）**：根据绑定设备硬件能力自动跳过不支持的专属指标，避免无效拉取与噪音。
- **完整免 Supabase 自托管 PostgreSQL 与本地 `stdio` MCP（`migrate_postgres.py` / `self_hosted_oauth.py`）**：支持 PostgreSQL 无损精度迁移、旧 Schema 兼容、唤醒触发器保留、自托管 OAuth 2.1 与内置 MCP 服务图标。
- **只读个人资料与活力三环查询（`user_profile.py` / `mcp_server.py`）**：新增只读 MCP 工具 `get_user_profile`，按需查询小米云个人资料、每日目标与当前活力三环（不写入数据库，默认隐藏生日，仅在显式传入 `include_birth=true` 时返回）。
- **运动与健康数据清洗（`workout_records.py` / `health_records.py` / `metric_mapping.py`）**：解析扩展运动指标（VO2 max、心率区间等），过滤非法零值/负值哨兵与 2010 年前时钟异常（同时保留合法海拔），默认将高密度睡眠计划传感器改为显式 opt-in。

## 2026-12-14 — 按需每日汇总报告（`get_daily_reports`）与 `get_sleep_summary` 云端日报优先接入

- **新增按需云端每日汇总报告模块与 MCP 工具 `get_daily_reports`（`daily_reports.py` / `mcp_server.py`）**：
  - 支持小米云 **8 个键、9 类**已验证每日汇总报告（`sleep`、`heart_rate` 含心率区间、`spo2`、`stress`、`steps`、`calories`、`valid_stand`、`intensity`），单次查询支持最多 **31 天**（含首尾）。
  - 采用按需只读云端拉取模型（默认短时脱敏内存缓存与可控超时 `MI_HEALTH_DAILY_REPORT_TIMEOUT_SECONDS`），**不写入 Supabase**、不修改原有原始查询与同步结构，保留原始字段名与数值且**不猜测单位**，多天查询自动压缩明细数组并严格剥离账号/设备标识与敏感凭据。
- **升级 `get_sleep_summary` 为云端日报优先（`sleep_summary.py` / `mcp_server.py`）**：
  - 默认优先按需拉取小米云端每日睡眠报告获取官方评分、总时长、分期、生命体征与评估代码，**无需 APK 即可获取官方睡眠评分**，并严格区分全天总时长与主睡效率口径（`today_deep_ratio` 独立展示，不改写主睡分期占比）；本地缺失主睡时可由云端有效 `segment_details` 补齐。
  - 仅在云端评分缺失、无效或拉取失败时，才按需回退可选离线原生睡眠评分回放（`sleep_replay`）或已存评分，且保留完整 `daily_report` 来源、差异与忽略字段审计信息。
- **合成测试与文档**：新增 `test_daily_reports.py`、`test_daily_reports_mcp.py` 与 `test_sleep_summary.py` 云端日报覆盖测试（全部使用虚构合成数据，无联网、无真实账号、无 APK 可完整运行），新增 `docs/daily_reports.md`，并更新 `docs/sleep_summary.md`、`README.md`、`DEPLOYMENT.md`、`PRIVACY.md`、`PROJECT_STATUS.md` 与 `.env.example`。

## 2026-12-14 — 每日睡眠汇总（`get_sleep_summary`）、可选原生睡眠评分回放与同龄对比

- **新增 MCP 工具 `get_sleep_summary`（`sleep_summary.py`）**：基于归一化 `sleep_sessions` 计算兼容小米运动健康规则的每日睡眠汇总，包括按醒来日跨日归组、重叠记录优先级去重、十分位最大余数分期占比、清醒次数、睡眠效率、7 天 IQR 入睡规律性及分项评估标签，并剥离设备 `sid` 与 `source_record_id`。
- **可选离线原生睡眠评分回放（`sleep_replay.py`）**：复用公开版已有的 `MI_HEALTH_MENSTRUAL_APK` 配置与 `.[menstrual-replay]` 可选依赖，只读校验用户自备合法 APK（3.62.0）内 `lib/arm64-v8a/libsleepquality.so` 的固定 SHA-256，并在无外网、禁系统调用且限步数/限时的 Unicorn ARM64 沙箱中计算睡眠评分；不分发 APK/原生库且无默认 APK 路径，未配置或缺少依赖时自动安全降级。
- **可选小米云同龄用户对比（`sleep_peer.py`）**：仅在存在有效睡眠评分（`1..100`）时按需发起只读同龄分布查询（支持可选 `MI_HEALTH_USER_AGE` / `MI_HEALTH_USER_BIRTHDAY` 与 `MI_HEALTH_SLEEP_PEER_TIMEOUT_SECONDS`），具备内存缓存、跨日失效与失败冷却；无凭据、无真实年龄或网络不可用时安全降级且不泄露个人资料或凭据信息。
- **合成测试与文档**：新增 `test_sleep_summary.py`、`test_sleep_replay.py`、`test_sleep_peer.py` 三套无联网、无真实账号、无 APK 亦可完整通过的纯合成测试，并新增 `docs/sleep_summary.md` 及同步更新 README、部署、隐私与项目现状说明。

## 2026-12-13 — 41 项健康指标扩展、可选原生周期回放与安全公开 CI

### 健康指标扩展（共 41 项，新增 17 项）

- **12 项扩展普通指标**：新增 `high_heart_rate`、`low_heart_rate`、`max_heart_rate`、`min_heart_rate`、`single_heart_rate`、`single_spo2`、`single_stress`、`watch_night_sleep`、`watch_daytime_sleep`、`dynamic`、`body_momentum`、`light_sensitivity_value` 的同步、字段映射与 MCP 查询/汇总支持；对高密度指标（`body_momentum`、`light_sensitivity_value`）启用 2 天窗口分页保护。
- **5 项独立端点指标**：新增 `special_health` 模块，支持 `sleep_animal`、`sleep_diary`、`sleep_wake_circle`、`mc_ecg`、`mc_blood_pressure` 的只读分页同步、稳定去重 ID 与 MCP 按需查询/回填。入库前自动剥离账号/设备标识与原始医疗文件下载链接。
- **晨报隔离策略**：17 项新增指标均默认不注入每日晨报快照，避免与核心睡眠/心率汇总重复统计、引入高密度噪音或泄露睡眠日记与医疗记录详情。

### 经期/排卵周期汇总与可选原生皮温回放

- **新增 MCP 工具 `get_cycle_summary`**：整合历史经期统计、近 60 天皮温覆盖诊断、小米日历基线估计与 `algo_curse` 校验状态。
- **云端 `curse` 设置只读回退**：支持只读读取云端 `curse` 周期长度/经期长度与预测开关（去除 `userId` 等 PII），按兼容 APK 3.62.0 的优先级在历史不足 4 次时回退云端配置。
- **可选离线原生皮温回放（`menstrual_replay` / `temperature_files` / `cycle_refresh`）**：
  - 仅保留自主实现的 ARM64 Unicorn 离线沙箱封装、FDS 加密皮温特征拉取与原子缓存逻辑；**不分发小米 APK 或任何 `.so` 原生二进制**，且**移除硬编码默认 APK 路径**，完全保持可选。
  - 可选依赖独立声明在 `pyproject.toml` 的 `[project.optional-dependencies].menstrual-replay`（`unicorn>=2.1,<3`、`pyelftools>=0.31,<1`），默认核心安装无需这些依赖。
  - 用户需自行提供合法获取的兼容版本 APK 并显式配置 `MI_HEALTH_MENSTRUAL_APK`；未配置或校验失败/过期时自动安全回退日历基线估计。
- **周期估计限制声明**：所有日历估计与原生回放输出仅供健康记录参考，不用于避孕、诊断或治疗；`algo_curse` 表不含已确认标志，排卵日早于查询日期不代表已确认排卵。

### 公开仓库清理、安全 CI 与文档更新

- **仅保留无 Secrets 测试 CI**：移除 `deploy-vps.yml` 及所有旧 APK 分析/探测/诊断工作流，`.github/workflows/` 仅保留 `.github/workflows/ci.yml`（仅在 `push`/`pull_request` 上安装开发依赖并运行 `pytest`，不读取任何 Secrets）。
- **私有配置与路径清理**：移除原公开仓库残留的 `presets.json`，在 `.gitignore` 中补充忽略 `presets.json`、`*.apk`、`*.so`；统一状态/配置默认路径至 `mi-health-link` 命名空间，并修复 Nightscout runner 脚本的相对目录解析。
- **文档补齐**：更新 `README.md`（保留可复制晨报 Prompt 与 MIT 许可证说明）、`DEPLOYMENT.md`、`PRIVACY.md`、`PROJECT_STATUS.md` 和 `.env.example`，覆盖 41 项指标、可选依赖、周期估计限制与隐私边界。
