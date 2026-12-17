# 贡献指南（Contributing Guide）

欢迎参与 `mi-health-link` 的开发、文档改进与问题反馈！在提交 Issue 或 Pull Request 之前，请先阅读以下安全红线、架构原则与开发流程。

---

## 一、不可逾越的隐私与安全红线

本项目直接处理个人健康记录与账号会话凭据，所有贡献必须严格遵守以下底线：

1. **严禁提交任何敏感文件或凭据**：包括 `.env`、`.env.*`（`.env.example` 除外）、`xiaomi-credentials*.json`（`xiaomi-credentials.example.json` 除外）、`presets.json`、私钥/证书、数据库导出与运行日志；
2. **严禁提交任何真实个人数据**：所有测试用例、文档示例与 Issue 描述必须使用**完全虚构的合成数据**，不得包含真实小米账号 ID（`uid`）、设备 `sid`/`did`、真实经纬度、真实睡眠/医疗记录或包含个人信息的截图；
3. **严禁提交或分发小米 APK / `.so` 原生库**：仓库绝不收录任何小米客户端 APK 或 `.so` 二进制文件，也不应添加指向本地私有 APK 的默认路径；
4. **安全漏洞请走私密渠道**：切勿在公开 Issue 或 PR 中披露未修复的安全漏洞，请按 [SECURITY.md](SECURITY.md) 通过 GitHub Security Advisories 私密报告。

---

## 二、核心架构与设计原则

提交功能或修改文档时，请保持与项目核心原则一致：

- **自托管 PostgreSQL 优先**：新能力默认优先支持独立自托管 PostgreSQL 16+（本地 `stdio` 与远程 OAuth 2.1），保持最小权限角色 `mi_health_app` 可正常运行，同时不破坏既有 Supabase 兼容路径；
- **云端动态设备能力门控**：硬件专属指标必须依赖小米云端设备能力探测动态判断，**不要引入硬编码的手环/手表型号白名单或黑名单**；
- **默认零 APK 体验**：全部核心指标、官方每日睡眠评分、皮温趋势与日历周期估计必须在不安装 `.[menstrual-replay]` 且不配置任何 APK 的环境下正常通过；仅当设备支持皮肤温度且用户显式需要原生皮温排卵回放时才触发可选提示；
- **不猜测上游语义**：遇到小米接口未确认单位或含义的字段时（如锻炼 `recover_time_code`），保留原始字段并注明待验证，不要擅自猜测换算；严格区分“无数据”与“接口错误”；
- **纯合成、可离线测试**：所有新增与修改的单元测试必须在**无外网、无真实小米凭据、无 APK、无真实 Supabase 账号**的情况下稳定通过。

---

## 三、本地开发环境搭建

### 1. Python 核心与测试依赖

需要 Python 3.11+（CI 使用 Python 3.12 与 PostgreSQL 16）：

```bash
git clone https://github.com/alotofganlan/mi-health-link.git
cd mi-health-link
python3 -m venv .venv
.venv/bin/pip install --upgrade pip
.venv/bin/pip install -e ".[dev]"
```

### 2. PostgreSQL 16 本地测试工具（推荐）

隔离 PostgreSQL 集成测试会调用本机 `initdb` / `pg_ctl` 启动临时实例（与 `.github/workflows/ci.yml` 一致）。在 Ubuntu/Debian 上可安装：

```bash
sudo apt-get update && sudo apt-get install -y postgresql-16
```

### 3. 前端构建（仅修改遗留 Supabase 授权页时需要）

普通后端或文档改动无需安装 Node.js。仅当你修改 `web/oauth-consent.js` 时，使用 Node.js 22 重新打包并一并提交 `package-lock.json` 与生成的静态文件：

```bash
npm ci
npm run build:oauth
```

---

## 四、提交前必跑检查

```bash
# 1. 运行完整合成测试套件（屏蔽本地 .env 避免污染测试环境）
PYTHON_DOTENV_DISABLED=1 .venv/bin/pytest -q

# 2. 扫描待提交文件，确认无意外密钥或高熵敏感字符串
gitleaks dir . --redact

# 3. 如涉及配置或 CLI 改动，核对脱敏配置输出正常
.venv/bin/mi-health-link show-config
```

> 公开仓库的 GitHub Actions（`.github/workflows/ci.yml` 与 `.github/workflows/docker.yml`）仅执行无外部 Secrets 的测试与多架构镜像冒烟构建。

---

## 五、Issue 与 Pull Request 流程

1. **先搜后提**：提 Issue 前请先检索现有 Issues、[`PROJECT_STATUS.md`](PROJECT_STATUS.md) 与 [`ROADMAP.md`](ROADMAP.md)，并使用仓库提供的 Bug / Feature 表单填写完整环境与脱敏日志。
2. **保持 PR 聚焦**：每个 PR 尽量围绕单一明确目标；涉及数据库结构变化时，必须同步维护 `migrations/00000000_postgres_bootstrap.sql`、`migrations/00000000_bootstrap.sql`、最小权限角色脚本及对应迁移测试。
3. **同步更新文档**：若改动影响了环境变量、部署步骤、MCP 工具签名、隐私边界或已支持指标，请在同一 PR 中同步更新相关文档（如 `README.md`、`README.en.md`、`docs/DOCKER.md`、`PRIVACY.md` 等）并核验文档内全部相对链接有效。
4. **许可证确认**：向本仓库提交的所有贡献均视为同意按项目现有的 [MIT License](LICENSE) 开源发布。
