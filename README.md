# 南航航前协作算法（Preflight AI · v2.0.0）

南航“客舱智慧航前协作系统”算法单仓，提供 **SOP 阶段审查**、**协作会议纪要生成**、**AI 智能问答** 与 **AI 风险解读** 四个已交付模块。业务后端提供规则快照、已确认转写、知识推送与风险事实数据，并负责录音、ASR、权限、原件预览与正式业务入库。

日常开发在 `dev` 分支，发布按 `dev → test → prod → main` 单向晋级。

## 仓库目录

| 目录 / 文件 | 职责 |
|---|---|
| `src/preflight_ai/` | 核心源码：`app/`（统一 FastAPI 入口 `v07_api`、SOP Worker、V0.8 Sender、QA Worker 与一体化 `allinone`）、`contracts/`、`modules/`（`sop_review`、`meeting_minutes`、`qa`、`risk_interpretation`）、`platform/`（YAML 配置、HiAgent 2.6 Workflow / OpenAI 兼容网关、MySQL 8.0 / OceanBase / SQLite 存储、本地无 OCR 文档解析与 600 字切片） |
| `deploy/` | Docker Compose 分层编排与 `deploy/intranet/` 内网生产离线部署包（默认内嵌 MySQL 8.0.39，一键切换外接 OceanBase/MySQL，见 [deploy/README.md](deploy/README.md)） |
| `tools/` | 离线统一测试控制台（`tools/test_console/`，18118 端口，覆盖 SOP/纪要、智能问答与 AI 风险解读）与独立解耦 HiAgent 2.6 模拟代理（`tools/hiagent_mock_proxy.py`，18095 端口） |
| `tests/`、`evals/` | 自动化单元/集成/契约测试与合成/脱敏评测脚本 |
| `config.example.yaml`、`.env.example` | 结构化非敏感业务配置模板与开发密钥环境变量模板 |
| `docs/` | 架构文档、模块正式契约、内网生产部署手册、需求原件、原型、生产 HiAgent 工作流 DSL 与 AI 开发工作记录 |

## 文档导航

- **架构与接手**：[仓库与数据边界](docs/architecture/README.md) · [AI 接手约定](AGENTS.md) · [工作索引](docs/ai-work/README.md)
- **SOP 审查与协作纪要（V0.8.0）**：[设计方案](docs/modules/sop_review/design.md) · [接口契约](docs/modules/sop_review/api.md) · [OpenAPI](docs/modules/sop_review/openapi.json) · [后端结果接收](docs/modules/sop_review/backend-result-receiver.md) · [验收表](docs/modules/sop_review/acceptance.md) · [联调与运维手册](docs/modules/sop_review/demo-runbook.md)
- **AI 智能问答（0.8.0）**：[架构与实现](docs/modules/qa/design.md) · [接口契约](docs/modules/qa/api.md) · [OpenAPI](docs/modules/qa/openapi.json) · [运行说明](docs/modules/qa/runbook.md)
- **AI 风险解读**：[设计方案](docs/modules/risk_interpretation/design.md) · [接口契约](docs/modules/risk_interpretation/api.md) · [OpenAPI](docs/modules/risk_interpretation/openapi.json)
- **内网生产部署与工作流**：[内网生产部署与运维手册（v2.0.0）](docs/deployment/intranet-production-deploy.md) · [Docker 编排说明](deploy/README.md) · [HiAgent 生产工作流导入与测试指南](docs/生产HiAgentDSL/生产导入与测试用例指南.md)

## 本地开发与回归

```bash
uv sync --locked
uv run --locked pytest -q
```

本地测试控制台与联调编排见 [deploy/README.md](deploy/README.md)；内网离线打包与生产运维（含默认内嵌 MySQL、外接 OceanBase、平滑升级与旧 PG 清理）见 [docs/deployment/intranet-production-deploy.md](docs/deployment/intranet-production-deploy.md)。
