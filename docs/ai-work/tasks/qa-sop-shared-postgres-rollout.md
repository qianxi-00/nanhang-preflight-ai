# QA、SOP 与纪要集成部署

目标是以 `agent/sop-v07-demo` 交付包含最新问答、SOP 和纪要的工作区，并在 Windows 与服务器各用一个 PostgreSQL 16 实例承载三个模块。pgvector 的验收是扩展已启用，且 `vector` 类型能够存储和查询。本轮沿用首版问答的索引与检索实现。

- [x] 核对三个分支的祖先关系，在当前工作区把 `agent/sop-v07-demo` 快进至包含三者的提交，保留其他分支指针。
- [x] Windows 使用项目专用 pgvector 容器，以同一个开发数据库初始化 SOP、纪要与 QA。运行真实 PostgreSQL 联合回归。
- [x] 服务器盘点现有数据库及挂载，先准备用于逻辑恢复的 PostgreSQL 16 pgvector 镜像和新卷。暂停相关应用写入，保留旧卷，备份并恢复数据库。用扩展语句验证新库后，启动集成 API 和已配置的 Worker。
- [x] 将集成提交发布至服务器的 `agent/sop-v07-demo`。验证 HTTPS、提交一致性、数据库向量写入和现有 SOP 链路，记录真实 QA 配置项及联调范围。

## 2026-11-26 部署与验证

- `91f8fb4`、`e60f8a8` 和 `960d541` 构成线性历史。Windows 集成工作区和服务器克隆都跟踪公司 GitLab `origin/agent/sop-v07-demo`。服务器在 `bbb1b3f822c643737bce3bdc769ecd6c320640b7` 构建应用镜像。
- Windows 用 `nanhang-qa-pgvector` 的 `127.0.0.1:15432/nanhang_preflight_dev`；API、SOP 和 QA 迁移使用同一 `DATABASE_URL`。服务器用 `nanhang-sop-v07-postgres-1` 的 `preflight` 库。两端均为 PostgreSQL 16.14 和 pgvector 0.8.2，临时 `vector(3)` 表写入及距离查询通过。
- 服务器从 PostgreSQL 16.15 Alpine 逻辑备份并恢复至 PostgreSQL 16.14 Debian 的 pgvector 镜像。在切换当时核验 20 张表记录数逐表一致，旧卷 `nanhang-sop-v07_data` 和管理员专用备份保留，运行卷为 `nanhang-sop-v07_pgvector_data`。QA 迁移退出码为 0，创建 8 张 QA 表。
- `uv sync --locked --offline` 和全仓 `uv run --locked --offline pytest -q --tb=short --basetemp=.venv/pytest-shared-rollout` 通过，199 项通过，1 项 PostgreSQL 用例通过专项启用。Windows 共享数据库专项 21 项通过。服务器用新应用镜像在隔离 schema 运行 `tests/test_qa_integration.py` 和 `tests/test_qa_knowledge.py`，20 项通过，业务与模型使用替身。
- 在服务器运行 `evals/sop_review/v07_smoke.py --meeting both`，经校验证书的 HTTPS 和真实模型验证了主会末检、补录、纪要和原文引用。无补录合成用例覆盖率 100% → 100%，含补录合成用例 50% → 100%。QA 路由正常鉴权，空业务快照时联想返回 `503 SERVICE_UNAVAILABLE`。
- QA API 已配置独立 Bearer，QA Worker 待配置业务 FAQ/回调 HTTPS 地址、业务凭证、文件源和可用的 DocReader。服务器现有 DocReader 通过合成 Word，合成 PDF 返回 `文档解析服务未提供有效的物理页码。`。[配置与启动步骤](../../modules/qa/runbook.md)
