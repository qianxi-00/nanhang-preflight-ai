# 工作索引

2026-12-03 审查修复与文档对齐（分支 `agent/abc-dev-integration-20261202`，全量 PG `1168 passed / 4 skipped / 0 failed` 与 Gate-1 三模块实模 `45/45` 通过）：[审查修复、文档对齐与 Apifox 同步记录](tasks/review-fixes-20261203.md)。涵盖 HiAgent 中止/退避与严格 YAML 校验、`MAIN_FINAL` 60 秒 0 重跑、纪要多窗起草与轮次证据严格化、DOCX `128 MiB` 防炸弹与引文数字/否定词校验、SOP/QA 全套文档及 Apifox 分支 `ai/20261203-from-main-sop-minutes-turns-doc` 同步。

当前发布（`dev`/`test`/`prod`/`main` 同步，标签 `release-20261203`，`192.168.16.69:18117` 已升级运行 `nanhang-sop-primary:ca3b0c0`）：[ABC 三线统一 dev 实施与验收方案](plans/2026-12-02-unified-dev-integration.md) · [执行记录](tasks/unified-dev-integration.md)。2026-12-03 已连续通过 **Gate-1（本地）与 Gate-2（69 实网 `18117`）全链路验收**，SOP 与 QA OpenAPI 均**零变更**：（1）SOP/纪要架构重构（动态 `itemCategory` 分组、累计优先+滑窗回退、单调实时审查、通用轻量终审、两阶段 Map-Reduce 纪要）与 HiAgent 客户端加固（`<think>` 剥离、`raw_output` 解包、4 纯字符串 `InputData` 及统一双分支 `DLVersion: v2` 蓝图）；（2）YAML 配置分层（`config.example.yaml` + 精简 `.env.example`，清理 22 项废弃字段，默认 `context=96000 / output=16384 / timeout=180`）及 HiAgent 2.6 模拟代理（`tools/hiagent_mock_proxy.py` + `compose.hiagent-mock.yaml`）；（3）QA 本地无 OCR 解析（严格 `chunk_max_chars=1000` 硬上限、句边界滑窗与 Markdown 表头重复、可配置 `retrieval_top_k=10`、停用旧 WeKnora）与纯关键词 BM25 检索。验证结果：本地 PG 全量 **1127 passed / 4 skipped / 0 failed**；Stage 4 本地 Docker 全栈健康且启动探活通过；Stage 5（`192.168.16.69:18117` 备份至 `/data/caoke/backups/pre-hiagent-20261203-184829`）Gate-2 三模块实网经 `hiagent-mock` -> `deepseek-flash` **40/40 次成功、0 报错**（`disabled: 29` / `enabled: 11`），`main.final` 3.11 s、0 `原文摘录：` 兜底、双真实手册 PG 实查 `775` 片 `max=998` + `25` 片 `max=620`（`over_1000=0`）+ 扫描件中文拒识 + 3 问 SSE 全部通过 OpenAPI `Done` 校验（脱敏报告 `runtime/gate2-server69-report.json`）。待办：待内网真实 HiAgent 工作流地址与凭证就绪后替换 `hiagent-mock`。

回放可靠性修复（已提交 `e589aea`、`13e0d11`，两后端复跑仍未通过，测试已按用户要求停止）：[真实主会回放可靠性与性能修复方案](plans/2026-12-02-replay-reliability-repair.md) · [进度与续接交接](handoffs/replay-reliability-20261203.md)。有界修复预算、单要点不拆分、请求级 Schema、独立步骤并行、扫描规则拆批与按生产并发回放；不改提示词、金标、评分器或时限。

[SOP 与协作纪要架构图及源码入口](../modules/sop_review/design.md) · [本次文档核查](tasks/sop-design-source-map.md)。

本地 dev 集成与真实调用：[集成验收记录](tasks/local-dev-integration.md) · [SOP 与纪要交接](handoffs/sop-minutes-local-dev.md) · [QA 集成交接](handoffs/qa-local-dev.md)。架构源码核对：[QA 架构文档源码核对](tasks/qa-design-source-refresh.md)。

新会话开发交接：[SOP 审查与协作纪要](handoffs/sop-and-minutes.md)。每份交接附独立的启动提示词。[交接编制与核对记录](tasks/parallel-module-handoffs.md)

2026-11-30 回放：[18117 SOP 审查与协作纪要单场真实回放](tasks/sop-minutes-quality-eval.md#2026-11-30--18117-单场真实回放)。

模型中间层（三个子分支已合入 `agent/dify-model-gateway`；Dify 1.20.0 与三模块合成 HTTP 联调通过；真实主会/补录回放、14 条回调对账及逐调用报告已归档，保留 5 个失败任务、最终纪要未生成，生产未切换）：[分支开发交接](handoffs/dify-model-gateway-follow-up.md) · [Dify Workflow 接入盘点、调研与实施方案](plans/2026-12-01-dify-model-gateway.md) · [集成回归及未验证项](tasks/dify-model-gateway-implementation.md) · [SOP/纪要/QA 合成文本 HTTP、SSE 与回调实测](tasks/dify-http-acceptance.md) · [真实主会与合成补录端到端回放](tasks/dify-real-meeting-acceptance.md) · [质量诊断与条件化修复方案（未实施）](plans/2026-12-02-supplement-quality-diagnosis.md) · [导入用 DSL 模板（导入后配置模型及 profile）](plans/2026-12-01-dify-model-gateway.workflow.yml)。

Dify 后续修复（C，离线回归完成）：[适配器剩余预算与传输错误诊断](tasks/dify-adapter-follow-up.md)。定向 357 passed，全量 928 passed / 11 skipped；仅本分支验证，与 A/B 的集成及所有合并等待用户后续通知。

当前工作：[18117 集成发布、同端口 HTTP/HTTPS 与业务联调（2026-12-01）](tasks/18117-release-20261201.md) · [18117 联调复用 SOP 与问答入站凭证](tasks/qa-shared-ingress-test.md) · [SOP 终审与纪要证据质量本地验证](tasks/sop-v08-evidence-quality.md) · [SOP 逐点回读与终审纠错修复方案](plans/2026-11-27-sop-evidence-reread.md) · [协作纪要终审覆盖回退诊断](tasks/sop-final-coverage-diagnosis.md) · [SOP 与协作纪要三阶段质量评测](tasks/sop-minutes-quality-eval.md) · [SOP 同游标末检复核](tasks/sop-minutes-same-cursor.md) · [18117 切换与需求、接口、算法复核](tasks/18117-cutover-review.md) · [V0.8 代码改造与双环境联调](tasks/sop-v08-runtime.md) · [实施方案](plans/sop-v08-runtime-alignment.md) · [QA、SOP 与纪要共享数据库部署](tasks/qa-sop-shared-postgres-rollout.md) · [问答与 SOP / 纪要集成首版](tasks/qa-stable-implementation.md) · [SOP 与问答评审稿集成](tasks/sop-qa-integration.md) · [V0.7 原文与持续补录回放](tasks/static-sop-v07-paced-replay.md) · [V0.7 全量规则真实转写回放](tasks/static-sop-v07-full-replay.md) · [V0.7 SOP 与协作纪要 Demo 和联调部署](tasks/static-sop-v07-demo.md) · [公司 GitLab 迁移](tasks/gitlab-migration.md) · [智能问答早期方案记录](tasks/qa-agentic-rag.md) · [V0.7 静态 SOP 多轮审查与协作纪要 Agent](tasks/static-sop-v07-api-redesign.md) · [静态 SOP 批次设计历史](tasks/static-sop-integration-design.md) · [静态 SOP 真实转写覆盖率核验](tasks/static-sop-coverage-validation.md) · [静态 SOP 覆盖率批量评测](tasks/static-sop-coverage-batch.md) · [Demo 首版交接](tasks/static-sop.md) · [首版实施计划](plans/static-sop.md) · [已确认的项目决定](memory/sop-boundaries.md) · [QA 首轮接手与回归](tasks/qa-next-first-pass.md) · [QA 调试台、问答和知识文档管理](tasks/qa-debug-workbench.md) · [QA 0.8.0 运行改造](tasks/qa-v08-runtime.md) · [QA 0.8.0 知识推送与分类契约](tasks/qa-push-contract-v08.md) · [第二版讨论稿](tasks/qa-knowledge-push-draft.md)。
2026-12-02 修复收口：[SOP review 修复与交接](tasks/sop-review-fixes.md#2026-12-02-收口结果) 已关闭纪要失败缓存和回调日志两项 P2，含超时、跨代修复计数及成功成品恢复边界。本地 PostgreSQL 全量 **785 passed、3 skipped**，扩展定向 **89 passed**；正式 Dockerfile + 隔离 Compose 合成端到端五场景全部通过。使用本地假模型，未调用付费模型或部署 69。

后续 Agent 续接本分支时，先读 [2026-12-02 SOP review 修复开发交接](handoffs/sop-review-fixes-20261202.md)：包含提交索引、已关闭缺陷、回归/E2E 入口、本机证据、剩余部署边界和启动提示词。先核对当前 HEAD，不再以 `4733f02` 时的旧交接作为最新状态。

本地 dev 集成与真实调用：[集成验收记录](tasks/local-dev-integration.md) · [SOP 与纪要交接](handoffs/sop-minutes-local-dev.md) · [QA 集成交接](handoffs/qa-local-dev.md)。架构源码核对：[QA 架构文档源码核对](tasks/qa-design-source-refresh.md)。QA 审查修复、2026-12-02 收尾验证与未决项见 [QA 模块代码审查](tasks/qa-code-review.md)。

2026-12-02 QA 分支收口与开发接手：[qa-next 分支交接](handoffs/qa-next-20261202.md)。HTTP/gate 7 passed，完整默认回归 647 passed／14 skipped，真实 PostgreSQL 657 passed／4 skipped，工作台 18 passed；合成资料真实模型端到端与四路并发通过。独立 Spec、Standards 复核无新增确定问题。PDF 补丁在隔离真实解析器上 3 passed，现有未挂补丁服务的两项差异及保留期、重新启用语义、检索评测等未决项继续单列，详见[分支提交收口复核](tasks/qa-code-review.md#2026-12-02-分支提交收口复核)。


模块契约见[智能问答设计](../modules/qa/design.md)、[智能问答接口](../modules/qa/api.md)、[智能问答 OpenAPI 导入文件](../modules/qa/openapi.json)、[问答集成版运行说明](../modules/qa/runbook.md)、[静态 SOP 算法方案](../modules/sop_review/design.md)、[静态 SOP 接口](../modules/sop_review/api.md)和[静态 SOP OpenAPI 导入文件](../modules/sop_review/openapi.json)。工作索引与任务记录用于开发交接。
