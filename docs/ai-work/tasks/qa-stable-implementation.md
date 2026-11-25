# 问答与 SOP / 纪要集成首版

## 实施计划

1. 从已验证的 SOP 和问答契约集成提交创建 `agent/qa-stable`，按问答 OpenAPI 0.7.3 实现四项入站操作和两项出站业务调用。
2. 持久化 FAQ 快照、会话、轮次及 SSE 事件。覆盖精确 FAQ、保守语义匹配、知识检索、无依据和运行失败。流式交付前校验引用，原样重发复用已受理轮次。
3. 以不可变文档版本组织索引，验证原件地址和摘要，保留原文定位。通过租约保护入库终态，以事务切换生效版本并登记独立回调。测试旧版本迟到、停用和回调重试。
4. 统一 V0.7 API 入口，分别运行 SOP Worker 与 QA Worker。用合成文件和替身业务端、模型端验证四项 QA 路由及两项出站交互，并回归 SOP 主会/补录和协作纪要。记录开发数据库、解析器和模型联调各自的验证范围。

契约与目标设计见[问答接口](../../modules/qa/api.md)和[问答设计](../../modules/qa/design.md)。

## 交付结果

- `agent/qa-stable` 基于 `e60f8a8f141c9fc2cbc74320676d058beb7bde69`，包含上一轮已验证的 SOP 审查与协作纪要。V0.7 API 按配置启用 QA，问答作业由独立 Worker 处理。
- 支持 ETag FAQ、联想、固定文档版本的证据检索、可重放的 SSE、文件摘要校验、原文定位、版本停用和持久化回调。模型只接收问答所需的文本和证据 ID。文件地址及定位由应用从索引组装。
- 首版以 PostgreSQL 词项匹配和可选精确余弦排序检索，按版本合并候选。PDF 和 Word 连接 WeKnora v0.9.1 DocReader。启动步骤、环境字段和业务联调入口见[运行说明](../../modules/qa/runbook.md)。

## 验证记录

| 范围 | 命令或环境 | 结果 |
|---|---|---|
| 全仓回归 | `uv run --locked --offline pytest -q --tb=short --basetemp=.venv/pytest-qa-stable-final` | 199 通过，1 个 PostgreSQL 测试按默认设置跳过 |
| 联合 HTTP 及数据库回归 | 一次性 Docker PostgreSQL 16，设置 `QA_TEST_INDEX_DATABASE_URL` 和 `SOP_V07_TEST_POSTGRES`，运行 `uv run --locked --offline pytest -q --tb=short --basetemp=.venv/pytest-qa-pg-boundary tests/test_qa_integration.py tests/test_qa_knowledge.py tests/test_qa_turns.py tests/test_sop_v07_postgres.py` | 34 通过。实际 PostgreSQL 覆盖统一 HTTP 流程、知识索引及 SOP 进程恢复。问答轮次单测使用 SQLite，联合 HTTP 用例的 FAQ、文档入库、回调、引用和重放使用 PostgreSQL。业务与模型交互使用测试替身 |
| 真实解析器 | 本机 WeKnora v0.9.1 DocReader，以 gRPC 解析合成 Word 和 PDF | 各返回 1 个有效分块，PDF 物理页码为第 1 页 |
| 真实模型 | 现有模型配置，通过问答模型适配器处理合成问题和原文 | `json_schema`，答复状态 `supported`，1 条已校验原文引用 |
| 部署配置 | `docker compose -f compose.v07.yaml -f compose.qa.yaml config --no-env-resolution --quiet` | 通过 |

## 待业务验收

使用业务后端实际的 FAQ 快照、测试文档和预览地址验证完整链路。真实语料的召回与答复准确性、Embedding 服务和并发容量需单独测量。本地集成分支可用于下一轮部署联调。
