# Security Policy（安全政策）

感谢你关注 `mi-health-link` 的安全性。由于本项目处理个人健康数据、位置记录与账号会话凭据，请务必通过私密渠道负责任地报告潜在安全漏洞。

## Supported Versions / 支持范围

当前仓库正面向计划中的 **`v0.7.0`** 公开首发做准备：

| 分支 / 版本 | 安全修复支持 |
| --- | --- |
| `main`（当前开发主分支，面向计划中的 `v0.7.0`） | 支持 |
| 历史未发布的开发提交 | 不再单独回溯，请更新至最新 `main` 或后续正式发布版本 |

## Reporting a Vulnerability / 漏洞私密报告方式

**请勿**在公开 GitHub Issue、Discussion 或 Pull Request 中披露安全漏洞细节、利用方式、真实令牌、`.env` 内容或个人健康数据。

请通过以下方式私密提交报告：

1. **首选**：在 GitHub 仓库的 **Security → Advisories → Report a vulnerability** 页面发起私密安全报告（Private Vulnerability Reporting）。
2. **报告建议包含**：
   - 受影响的模块、文件或部署模式（如 Docker / 本地 `stdio` / 远程 Keycloak OAuth / Supabase 兼容路径）；
   - 使用**完全虚构的合成数据**编写的最小复现步骤；
   - 潜在安全影响评估（如越权访问、凭据泄露、容器逃逸、日志明文泄露等）；
   - 如有修复思路或补丁建议，欢迎一并附上。

**响应预期**：本项目为社区维护的个人自托管开源项目，维护者会在收到私密报告后尽力及时确认、评估影响并与你协调修复与披露时间，暂不提供商业级 SLA 承诺。

## Security Architecture & Boundaries / 安全边界概览

在评估潜在问题时，可参考项目当前设计边界（详见 [PRIVACY.md](PRIVACY.md)）：

- **单用户信任模型**：项目按单用户自托管设计，不提供多租户行级隔离；共用部署属于明确不支持的高危用法。
- **远程鉴权不可关闭**：远程 Streamable HTTP 模式（`MCP_TRANSPORT=http`）强制校验 OAuth 2.1 RS256/ES256 JWT（签名、`iss`、`aud`、`exp`、`sub == MCP_ALLOWED_SUBJECT`、`scope`）；本机免认证仅限不监听网络端口的 `stdio` 进程管道。
- **数据库权限分离**：自托管 PostgreSQL 区分建表/迁移账号与运行时最小权限角色 `mi_health_app`（`NOSUPERUSER`、`morning_context_snapshots` 只追加）。
- **容器最小权限**：官方容器镜像默认以非 root UID `10001`、只读根文件系统、`cap_drop: [ALL]`、`no-new-privileges:true` 及回环端口 `127.0.0.1` 运行。
- **离线沙箱与零二进制分发**：仓库不分发任何小米 APK 或 `.so`；仅当皮温手表用户主动挂载自备 APK 启用可选原生回放时，才在无外网、禁止系统调用的 Unicorn ARM64 沙箱中执行，并先做只读 SHA-256 校验。
- **公开 CI 无外部 Secrets**：公开仓库 GitHub Actions 不包含任何外部账号 Secrets 或自动部署私钥。

## Incident Response: Credential Rotation / 凭据疑似泄露应急清单

如果你怀疑自己的自托管实例发生配置、日志或令牌泄露，请立即按顺序处置：

1. **暂停对外入口与定时任务**：停止反向代理转发、`mcp` 与 `sync` 容器（或对应 systemd 服务）。
2. **轮换数据库密码**：修改 `POSTGRES_ADMIN_PASSWORD` 与 `POSTGRES_APP_PASSWORD`（及 `KEYCLOAK_DB_PASSWORD` / `KEYCLOAK_ADMIN_PASSWORD`）；如使用 Supabase，立即在 Dashboard 轮换 Secret / `service_role` key。
3. **重置小米会话**：修改小米账号密码或撤销已授权会话，删除旧的 `xiaomi-credentials.json`，确认环境安全后再重新执行 `mi-health-link login`。
4. **轮换全部集成令牌**：重新生成 `WAKE_PROBE_TOKEN`，撤销并重建 Slack User Token / Webhook、Nightscout Token 与 ntfy Token。
5. **检查 OAuth 授权**：在 Keycloak（或 Supabase Auth）中检查用户列表与活跃会话，强制吊销所有旧 Refresh Token，核对 `MCP_ALLOWED_SUBJECT` 未被篡改。
6. **排查历史暴露面**：检查服务器日志、Shell 历史、终端截图、未加密备份与 Git 工作树（运行 `gitleaks dir . --redact`），必要时按 [备份与恢复指南](docs/BACKUP_AND_RESTORE.md) 核查数据完整性。
