# 南航航前协作算法（Preflight AI）

南航“客舱智慧航前协作系统”算法单仓，提供 **SOP 阶段审查**、**协作会议纪要生成**、**AI 智能问答** 三个已交付模块（以及规划中的 **风险解读**）。业务后端提供规则快照、已确认转写和知识推送，并负责录音、ASR、权限、原件预览与正式入库。

日常开发在 `dev` 分支，发布按 `dev → test → prod → main` 单向晋级（最新标签 `release-20261203-2`）。

## 仓库目录

| 目录 / 文件 | 职责 |
|---|---|
| `src/preflight_ai/` | 核心源码：`app/`（FastAPI & Worker & Sender）、`contracts/`、`modules/`（`sop_review`、`meeting_minutes`、`qa`）、`platform/`（YAML 配置、HiAgent/OpenAI/Dify 网关、PG 存储、本地无 OCR 文档解析） |
| `deploy/` | Docker Compose 分层编排文件与 `ingress.nginx.conf`（见 [deploy/README.md](deploy/README.md)） |
| `tools/` | 离线统一测试控制台（`tools/test_console/`，18118 端口）、独立解耦 HiAgent 2.6 模拟代理（`tools/hiagent_mock_proxy.py`，18095 端口）及 QA 迁移/对账 CLI |
| `migrations/` | 显式首版与增量数据库 DDL（PostgreSQL） |
| `tests/`、`evals/` | 自动化单元/集成/契约测试与合成/脱敏评测脚本 |
| `config.example.yaml`、`.env.example` | 结构化非敏感业务配置模板与密钥环境变量模板 |
| `docs/` | 架构文档、模块正式契约、需求原件、原型、生产 HiAgent 工作流 DSL 与 AI 开发工作记录 |

## 文档导航

- **架构与接手**：[仓库与数据边界](docs/architecture/README.md) · [AI 接手约定](AGENTS.md) · [工作索引](docs/ai-work/README.md)
- **SOP 审查与协作纪要（V0.8.0）**：[设计方案](docs/modules/sop_review/design.md) · [接口契约](docs/modules/sop_review/api.md) · [OpenAPI](docs/modules/sop_review/openapi.json) · [后端结果接收](docs/modules/sop_review/backend-result-receiver.md) · [验收表](docs/modules/sop_review/acceptance.md) · [联调与运维手册](docs/modules/sop_review/demo-runbook.md)
- **AI 智能问答（0.8.0）**：[架构与实现](docs/modules/qa/design.md) · [接口契约](docs/modules/qa/api.md) · [OpenAPI](docs/modules/qa/openapi.json) · [运行说明](docs/modules/qa/runbook.md) · [003 迁移指南](docs/modules/qa/migration-003.md)
- **部署与生产工作流**：[Docker 编排说明](deploy/README.md) · [HiAgent 生产工作流导入与测试指南](docs/生产HiAgentDSL/生产导入与测试用例指南.md)

## 本地开发与回归

```bash
uv sync --locked
uv run --locked pytest -q
```

配置 PostgreSQL 连接环境变量后（`SOP_V07_TEST_POSTGRES` / `QA_TEST_INDEX_DATABASE_URL`），可运行完整 PG 事务、并发租约与迁移回归。本地联调与全流程可视化测试见 [deploy/README.md](deploy/README.md)。
