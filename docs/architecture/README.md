# 仓库与数据边界（v2.0.0）

这是一个算法单仓，完整交付四个业务模块：SOP 审查与协作纪要共用会议任务链，智能问答独立维护知识同步与问答循环，AI 风险解读提供无状态同步接口。每项能力按业务模块划分，不按供应商、模型或页面拆仓。[SOP 与纪要设计](../modules/sop_review/design.md) · [智能问答设计](../modules/qa/design.md) · [AI 风险解读设计](../modules/risk_interpretation/design.md)

| 模块 | 输入 → 输出 | 自己维护的内容 |
|---|---|---|
| `sop_review` | 本场规则、已确认转写 → 分阶段覆盖结果及逐要点证据 | 快照、动态分组、单调实时审查、60 秒主会末检、证据核验与 outbox 回调 |
| `meeting_minutes` | 快照、主会与补录原文、最终 SOP 结果 → 有来源的正文、补录、遗漏 | 独立全量终审、两阶段 Map-Reduce 路由与起草、最多 3 轮 QA 与案例归属 |
| `qa` | 问题、启用 FAQ 及索引就绪的共享文档 → 标准答案、带出处的回答或无依据提示 | 0.8.0 知识推送账本、本地无 OCR 解析与 **600 字切片（80 字重叠）**、MySQL/OceanBase 原生倒排 `jieba` BM25 检索、可选零外部向量库 `MEDIUMBLOB` 混合检索、问答轮次与引文核验 |
| `risk_interpretation` | 已触发规则、本班有效事实与可选关联知识 → 同步返回风险展示内容、建议宣讲要点与出处 | `POST /api/v1/risk/interpret` 无状态同步接口、48k 预算与知识边界裁剪、HiAgent 非思考生成、4 级反幻觉事实核验、TTL 缓存与异步审计留痕（见[设计](../modules/risk_interpretation/design.md) · [接口](../modules/risk_interpretation/api.md) · [OpenAPI](../modules/risk_interpretation/openapi.json)） |

## 目录职责

| 位置 | 职责 |
|---|---|
| `src/preflight_ai/app/` | 统一 FastAPI 入口（`v07_api:create_app`）、独立 SOP Worker、V0.8 Sender、QA Worker 与生产一体化守护进程 `allinone`。业务后端只依赖 HTTP/SSE |
| `src/preflight_ai/platform/` | YAML + `.env` 分层配置中心、统一模型网关（`hiagent_workflow` 主推，兼容 `openai` 直连）、MySQL 8.0 / OceanBase / SQLite SQLAlchemy 事务存储与本地无 OCR 文档解析器 |
| `src/preflight_ai/contracts/` | 稳定的会议标识、静态规则、段标识及事件输入类型 |
| `src/preflight_ai/modules/` | 业务算法主逻辑（`sop_review`、`meeting_minutes`、`qa`、`risk_interpretation`） |
| `deploy/` | Docker Compose 分层编排、Nginx 入口与 `deploy/intranet/` 内网生产离线交付包（默认内嵌 MySQL 8.0.39，支持一键切换外接 OceanBase/MySQL，见 [deploy/README.md](../../deploy/README.md)） |
| `tools/` | 离线统一测试控制台（`test_console`，覆盖 SOP/纪要 + QA + AI 风险解读 + HiAgent 日志抽屉）与独立解耦 `hiagent_mock_proxy.py` |
| `tests/`、`evals/` | 单元/集成/契约测试与合成/脱敏评测脚本 |
| `docs/modules/`、`docs/deployment/`、`docs/ai-work/` | 模块正式契约与运维手册、内网生产部署手册、AI 内部计划与长期决策记忆 |

## 配置与模型中间层

- **配置分层**：非敏感运行参数统一在 `config.yaml`（模板见 [config.example.yaml](../../config.example.yaml)，内网生产见 [deploy/intranet/config.prod.yaml](../../deploy/intranet/config.prod.yaml)）按 `project` / `model` / `sop` / `minutes` / `qa` / `risk_interpretation` 分节管理；密钥、凭证与环境路径放 `.env`（开发模板 [.env.example](../../.env.example)，内网生产模板 [deploy/intranet/.env.example](../../deploy/intranet/.env.example)）。显式指定 `CONFIG_FILE` 缺失或存在未知键/类型错误时立即报错，避免静默回退默认值。
- **模型网关**：通过 `model.backend` 切换，生产主推 **HiAgent 2.6 Workflow**（`hiagent_workflow`，支持同步优先 + 异步轮询、统一指数退避重试与超时/异常抢占停止），本地与测试环境通过独立解耦的 `tools/hiagent_mock_proxy.py`（18095）转发至获准模型并记录脱敏 JSONL 日志；生产可导入工作流见 [docs/生产HiAgentDSL/](../生产HiAgentDSL/生产导入与测试用例指南.md)（LLM 节点已调优为 `Retries: 0` + `MaxTokens: 16384`）。

## 会议任务链与数据边界

一条转写由会议、来源、段序号定位，原始段 ID 可回到业务后端的 ASR 记录。证据引用保留逐字引文和原段时间范围；结果以会议、快照及单调递增版本定位。业务后端持有规则和转写的权威原件，算法库持有本次输入副本、运行状态、尝试记录及输出，正式业务入库由后端完成。

会议行保存规则快照与状态，段、批次、任务、尝试、中间产物及待投递事件分别存表。数据库采用 `READ COMMITTED` 与会议行锁，认领任务后即释放事务，模型请求不占数据库锁；租约保护重复执行、迟到结果不可覆盖后一次认领。

## QA 0.8.0 知识同步与本地无 OCR 解析

QA 0.8.0 由业务主动推送 FAQ 与文件操作，QA Worker 运行问答、入库与进度回调三个循环：

| 链路 | 写入方与事务边界 |
|---|---|
| 业务知识 → 算法 | 业务拥有 FAQ、文档名称、分类、启停及不可覆盖的原件。算法按请求数组顺序在同一资源类型与业务 ID 内校验连续操作版本并去重，同事务落库回执、状态与入库作业 |
| 原件 → 可检索内容 | 新 `file_url` 创建新内容版本，Worker 在事务外下载并使用**本地无 OCR 解析器**解析（PDF 用 `pymupdf`，DOCX 用标准库 XML 含 128 MiB 解压防炸弹校验，TXT/MD 自动保留行号与表格表头），按 **`chunk_max_chars=600`、`chunk_overlap_chars=80`** 切块；扫描件 PDF 与 `.doc` 直接返回中文拒识。无需部署外部文档解析服务 |
| 共享知识 → 在线问答 | 新轮冻结启用 FAQ 与有效文档内容版本，默认走 MySQL/OceanBase 原生倒排表 `jieba` + BM25 关键词检索（`retrieval_top_k=10`），可选按需零外部向量库开启 `MEDIUMBLOB` 向量混合检索与重排；引文严格校验数字与否定词；已完成轮次按持久化事件重放 |

## 分支与文档

`main` 为首页与发布说明同步分支，`dev` 为开发分支，`test`、`prod` 按单向流晋级（`dev → test → prod → main`）。内网生产部署见 [内网生产部署手册](../deployment/intranet-production-deploy.md)，接口与联调见 [SOP 运行手册](../modules/sop_review/demo-runbook.md) 与 [QA 运行说明](../modules/qa/runbook.md)，AI 接手见 [工作索引](../ai-work/README.md)。
