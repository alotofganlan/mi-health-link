# 变更说明（Changelog）

本文件记录 `mi-health-link` 公开仓库的重要版本更新。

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
