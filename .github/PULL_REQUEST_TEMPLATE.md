## 变更摘要 / Summary

<!-- 请简述本次 PR 解决的问题或新增的能力 -->

- 

## 关联 Issue / Related Issues

<!-- 例如 Closes #123 或 Related to #456 -->

## 变更类型 / Type of Change

- [ ] Bug 修复（Bug fix）
- [ ] 新功能（Feature）
- [ ] 文档或社区规范更新（Documentation / Community）
- [ ] 运维、容器或依赖更新（Ops / Docker / Dependencies）
- [ ] 重构或测试增强（Refactor / Tests）

## 测试与验证 / Verification

<!-- 请列出实际运行过的命令与结果，例如：
- `PYTHON_DOTENV_DISABLED=1 .venv/bin/pytest -q`
- `gitleaks dir . --redact`
-->

- [ ] 已运行合成测试套件（无联网、无真实凭据、无 APK 可通过）
- [ ] 若改动文档，已核验全部相对路径与锚点链接有效

## 架构、隐私与安全自检 / Guardrails Checklist

- [ ] **零敏感信息**：未包含 `.env`、真实凭据、Token、真实个人健康数据、经纬度、设备 `sid`/`uid` 或任何 APK / `.so` 文件
- [ ] **自托管 PostgreSQL 优先**：未破坏独立 PostgreSQL 16+、最小权限角色 `mi_health_app`、本地 `stdio` 或远程 OAuth 2.1 路径
- [ ] **默认零 APK 体验**：未对普通设备增加 APK 依赖或默认门控提示（仅皮温设备需要原生排卵回放时可选）
- [ ] **文档与迁移同步**：若涉及环境变量、数据库表结构、权限或 MCP 接口变更，已同步更新文档与迁移脚本
