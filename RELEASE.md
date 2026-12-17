# 发布规范（Release Guide）

> **状态说明（重要）**：本文档区分**当前工作树已配置的自动化机制**与**建议人工流程/拟议改进**。当前仓库工作树正面向计划中的 **`v0.7.0`** 公开首发进行收尾：文中涉及的 `v0.7.0` 门控发布工作流与 [scripts/release_tools.py](scripts/release_tools.py) 已在本工作树中就绪，但 **`v0.7.0` Git tag、GitHub Release 及 GHCR `0.7.0` 镜像尚未正式发布上线**。在本分支合入主干并实际推送稳定 tag 之前，远端流水线不会自动生效；首发前的本地容器验证请先执行 `docker compose build` 并配合 `--pull never`（见 [docs/DOCKER.md](docs/DOCKER.md) 与 [docs/UPDATES.md](docs/UPDATES.md)）。

---

## 1. 当前工作树已配置的自动化触发与实际影响

本工作树的公开 CI/CD 位于 [.github/workflows/ci.yml](.github/workflows/ci.yml) 与 [.github/workflows/docker.yml](.github/workflows/docker.yml)，全程仅使用 GitHub 内置 `GITHUB_TOKEN`，不依赖任何自定义 Secrets（由 [tests/test_public_workflows.py](tests/test_public_workflows.py) 与 [tests/test_release_tools.py](tests/test_release_tools.py) 强制校验）。

### 1.1 工作流触发条件

| 工作流 | 触发事件 | 核心职责 |
| --- | --- | --- |
| [.github/workflows/ci.yml](.github/workflows/ci.yml) | `push`（`main` 分支、`v*.*.*` tag）、`pull_request` | PostgreSQL 16 隔离单测、`verify-version` 版本与 Dockerfile 校验、Trivy / `pip-audit` / `bandit` 安全扫描 |
| [.github/workflows/docker.yml](.github/workflows/docker.yml) | `push`（`main` 分支、`v*.*.*` tag）、`pull_request`（`main`）、`workflow_dispatch`（可选输入 `auto_update_compatible`，默认 `false`） | 分类与版本校验 → 全量测试/安全扫描/本地构建冒烟 → 推送双架构候选镜像 → 原子提升标签与发布 GitHub Release |

### 1.2 `main`、PR 与 Tag 的实际影响（由 `scripts/release_tools.py classify-ref` 决定）

| 触发来源 | 镜像发布动作 | 是否更新 `:latest` / 浮动数字标签 | 是否创建/更新 GitHub Release |
| --- | --- | --- | --- |
| `pull_request` | 仅本地构建 `linux/amd64` 冒烟与扫描，**不推送** | 否 | 否 |
| `push` 到 `main` | 通过门控后推送 `sha-<short>` 双架构候选，验真后提升 `:main` | **否**（`main` 绝不污染 `:latest` 或 `0.7` 等数字标签） | 否 |
| 预发布 tag（如 `v0.7.0-rc.1`） | 推送 `sha-<short>` 候选，验真后提升 `0.7.0-rc.1` | **否** | 是（标记为 `prerelease`，不附带正式稳定清单） |
| 稳定 tag（`vX.Y.Z`） | 推送 `sha-<short>` 候选（`linux/amd64,linux/arm64` + SBOM + `provenance: mode=max`），验真与签发 Attestation 后按 digest 提升 `X.Y.Z`（若无更高补丁/次版本则同步提升 `X.Y` / `X`） | 仅当 `vX.Y.Z` 为所有稳定 tag 中最高版本时，在 **GitHub Release 发布完成后最后一步**提升 `:latest` | 是（自动生成 Release Notes，上传 `mi-health-link-update.json` 与 `.sha256` 并签发清单 provenance） |

> 不可变标签保护：[.github/workflows/docker.yml](.github/workflows/docker.yml) 在提升固定版本标签（如 `0.7.0`）前会检查远端已存在 digest；若该标签已指向不同 digest，流水线直接报错中止，拒绝静默覆盖已发布版本。

---

## 2. 版本号规范与一致性门控

本项目采用严格语义化版本（SemVer：`X.Y.Z`，预发布为 `X.Y.Z-pre`，Git tag 固定带 `v` 前缀）。

`python scripts/release_tools.py verify-version`（tag 触发时附加 `--expected-tag "${GITHUB_REF}"`）强制校验以下四处完全一致：

1. [pyproject.toml](pyproject.toml) 中的 `[project].version`（当前 `0.7.0`）；
2. [src/mi_health_link/__init__.py](src/mi_health_link/__init__.py) 中的 `__version__`（当前 `0.7.0`）；
3. [Dockerfile](Dockerfile) 中的 `ARG VERSION`（当前 `0.7.0`）；
4. [CHANGELOG.md](CHANGELOG.md) 中顶部最新版本标题（如 `## v0.7.0 — YYYY-MM-DD`）及其非空正文。

此外，发版同步维护 [docker-compose.yml](docker-compose.yml) 中的默认固定镜像标签与 `VERSION` 构建参数，且 `verify-version` 同时强制校验 [Dockerfile](Dockerfile) 加固规则：

- 禁止 `|| true` 掩盖依赖安装失败，构建阶段启用 `set -eu`；
- 默认 `ARG INSTALL_EXTRAS="menstrual-replay"`（仅含开源 `unicorn` 与 `pyelftools`，绝不包含任何 APK 或专有 `.so`）；
- 运行用户固定为非 root `USER 10001:10001`；
- 禁止在 `ENV` 硬编码 `XIAOMI_CREDENTIALS_FILE`；
- runtime 阶段执行 `apt-get upgrade` 修补基础镜像高危 CVE。

---

## 3. 发布前必跑检查与测试要求

在合并、打标或发布前，须在本地（Python 3.11+，推荐 3.12 + PostgreSQL 16 `initdb`/`pg_ctl`）执行以下检查：

```bash
# 1. 版本一致性与 Dockerfile 加固校验
python scripts/release_tools.py verify-version

# 2. 全量合成测试套件（禁止读取本地 .env；无外网、无真实凭据、无 APK 可通过）
PYTHON_DOTENV_DISABLED=1 pytest -q

# 3. 凭据与高熵敏感信息扫描（建议提交前必跑）
gitleaks dir . --redact

# 4. 安全依赖审计与静态分析（与 CI 对齐）
pip-audit --progress-spinner off
bandit -r src scripts -ll -ii --skip B324
```

容器发布前的本地验证（在对应 tag 镜像尚未推送至 GHCR 时）：

```bash
docker compose build mcp sync
docker compose run --rm --pull never mcp --help
```

CI 阶段还会自动执行：
- Trivy 文件系统扫描（`vuln,misconfig,secret`，`HIGH,CRITICAL`，忽略未修复漏洞，跳过 `tests`）；
- 本地 `linux/amd64` 镜像构建、非 root UID/GID `10001`、OCI `version` 标签、只读根文件系统 + `cap_drop=ALL` 下导入与 `unicorn` ARM64 引擎初始化、镜像内零 `.apk`/专有 `.so` 校验、Trivy 镜像漏洞扫描；
- 推送 `sha-<short>` 候选镜像后，调用 `verify-manifest --verify-raw-digest` 验证双架构索引与内嵌 Attestation，并按 `@digest` 回拉容器再次冒烟测试。

---

## 4. 从内部开发分支向公开版选择性同步与脱敏（建议流程）

若存在内部开发分支/工作树与公开仓库分离的维护方式，同步到公开分支时应遵循：

1. **选择性同步**：仅挑选已评审、文档齐全、测试通过的公开变更合入公开分支；未完成或仅限内部验证的实验性模块不得夹带合入。
2. **强制脱敏核查**：
   - 严禁包含 `.env`、`.env.*`（`.env.example` 除外）、`xiaomi-credentials*.json`（示例文件除外）、`presets.json`、私钥/证书、运行日志或数据库导出；
   - 严禁包含真实个人健康记录、真实账号/设备 ID、经纬度、个人主机路径、个人域名或私有生产编排细节；
   - 严禁收录任何小米客户端 APK 或专有 `.so` 二进制，亦不得设置指向私有 APK 的默认路径。
3. **链接与文档同步**：核验 [README.md](README.md)、[CHANGELOG.md](CHANGELOG.md)、[docs/DOCKER.md](docs/DOCKER.md)、[docs/UPDATES.md](docs/UPDATES.md)、[PRIVACY.md](PRIVACY.md) 之间的相对链接、环境变量名与版本号一致。
4. **独立回归测试**：在公开分支工作树上重新运行 `PYTHON_DOTENV_DISABLED=1 pytest -q` 与 `gitleaks dir . --redact` 后再提交/推送。

---

## 5. 标准手动发版步骤（建议流程）

1. **准备发版提交**：
   - 同步更新 `pyproject.toml`、`src/mi_health_link/__init__.py`、`Dockerfile`、`docker-compose.yml` 与 `CHANGELOG.md`；
   - 在 `CHANGELOG.md` 对应版本节中明确声明自动更新策略标记：`<!-- auto-update: manual -->`（默认安全策略）或仅在确认为向后兼容无迁移补丁时标注 `<!-- auto-update: compatible -->`。
2. **合并至 `main` 并等待 CI 绿灯**：确认 `CI` 与 `Docker Image`（`:main` 通道）全部通过，且无未解决的高危安全告警。
3. **打标并推送稳定 tag**：
   ```bash
   git tag -a vX.Y.Z -m "Release vX.Y.Z"
   git push origin vX.Y.Z
   ```
   （如仅需测试发布链路，可推送预发布 tag 如 `vX.Y.Z-rc.1`，不会影响 `:latest` 与稳定数字标签。）
4. **发布后核验**：
   - 检查 `Docker Image` 流水线中 `publish-candidate` 与 `promote-and-release` 全部通过；
   - 检查 GitHub Release 页面已附带 `mi-health-link-update.json` 与 `mi-health-link-update.json.sha256`；
   - 拉取 `ghcr.io/alotofganlan/mi-health-link:X.Y.Z` 核验 digest 与 Release 清单一致。

---

## 6. 自动更新兼容性与回滚策略

### 6.1 `auto_update` 兼容门控（fail-closed）

[scripts/release_tools.py](scripts/release_tools.py) 生成的 `mi-health-link-update.json` 默认严格设置 `"auto_update": false`（需人工确认升级）。仅当以下条件**全部满足**时才允许输出 `"auto_update": true`：

1. 当前为稳定语义化版本（非预发布）；
2. `CHANGELOG.md` 该版本节未标记 `<!-- auto-update: manual -->`；
3. 在 `CHANGELOG.md` 显式标记 `<!-- auto-update: compatible -->`，或通过 `workflow_dispatch` 显式勾选 `auto_update_compatible=true`；
4. 仓库存在上一个稳定 tag 作为基线（首个稳定版本如 `v0.7.0` 强制 `false`）；
5. 相对上一稳定 tag 的 `git diff` 未改动任何数据库迁移路径：`migrations/`、`deploy/self-hosted/postgres-init/`、`src/mi_health_link/static/postgres_bootstrap.sql`、`src/mi_health_link/postgres_schema.py`、`src/mi_health_link/migrate_postgres.py`。

宿主机更新器 [deploy/mi-health-link-update.py](deploy/mi-health-link-update.py)（详见 [docs/UPDATES.md](docs/UPDATES.md)）进一步限制 `auto` 模式仅允许同主次版本的补丁升级（`major`/`minor` 相同且 `patch` 递增），且在拉取前验证运行态一致、Schema 版本匹配与备份可恢复前提。

### 6.2 回滚策略

- **部署侧自动回滚**：使用宿主机更新器升级 `mcp`/`sync` 时，切换前会完成配置、PostgreSQL 与 `/data` 备份验证；若新版本 `/health` 或 `sync-health` 健康检查失败，更新器自动停写、还原数据库与 `/data` 并切回原镜像与配置。手动升级失败时，按 [docs/BACKUP_AND_RESTORE.md](docs/BACKUP_AND_RESTORE.md) 恢复备份并将 `MI_HEALTH_IMAGE` 改回上一稳定版本 tag/digest。
- **发布侧修复原则**：禁止覆盖或重推已发布的不可变 `X.Y.Z` 容器标签；若已发布版本存在严重缺陷，应尽快发布新的补丁版本 `X.Y.(Z+1)`，并在旧版 GitHub Release 说明中标注已知问题与升级指引。

---

## 7. 拟议中的后续发布改进（尚未自动化）

- 在 GitHub 仓库层面配置 `main` 分支与 `v*.*.*` 标签保护规则，防止误删或强推已发布标签；
- 在公开 CI 中评估引入自动化 `gitleaks` 静态扫描检查（见 [ROADMAP.md](ROADMAP.md)）；
- 在多发行版 Linux 与外部托管 PostgreSQL（含 TLS）环境中沉淀标准化发版前全新安装演练清单。
