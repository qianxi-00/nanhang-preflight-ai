# Dify 改造 2b：QA 接入

## 范围与基线

- 日期：2026-12-01；独占工作树 `C:/Users/15146/orca/workspaces/NanHang/dify-qa`，分支 `agent/dify-qa`，基线 `28ce89f701767d7aba1820687415d2144d500e89`；接手时工作树干净。
- 已核对祖先目录及工作树内适用约定、工作索引、架构说明、QA design/api/runbook，以及 Dify 方案 §4.2–4.5、§4.7、§6.1–6.2。
- 仅修改 `src/preflight_ai/app/qa_worker.py`、QA 测试和本记录；不修改共享核心、QA 算法/提示词、SSE、工作索引及其他工作树。
- 复用共享 `create_structured_model(settings, *, http_client=None)`；保留输入预算、首个实际模型调用触发 probe、关闭及 QA 不重试语义。
- 18117 未启用 Embedding：Dify 配置 `QA_EMBEDDING_NAME` 时明确报 unsupported，不清除配置、不直连 OpenAI 嵌入服务；OpenAI 既有 Embedding 行为保留。
- 测试接缝已获批准：worker 公共入口、经真实 Dify 适配器的 `_model_adapter` 业务行为、现有 QA/SSE 契约。模型 HTTP 全部使用合成 `MockTransport`。

## 计划

1. 已完成：核对调用链、依赖及 QA 基线；执行 `uv sync --locked`。
2. 已完成：从 worker 公共入口添加 Dify 启动失败测试，确认红灯；最小改为后端工厂及分支配置校验，确认绿灯。
3. 已完成：为 Dify + Embedding 添加明确拒绝的失败测试，确认红灯；最小实现后确认绿灯，并验证 OpenAI 向量路径。
4. 已完成：以真实适配器和合成 HTTP 覆盖 probe、三种 QA 操作、预算、失败不重试/不回退、资源关闭及 SSE。
5. 已完成：QA 限定及全量离线回归、自审和收尾记录；交付采用按明确路径暂存、本分支本地提交，不 push、不 merge。

## 验证记录

接手时及提交前核对仓库现有身份为 `Cao Ke <1964055097@qq.com>`，不修改身份配置。测试均将 `TMP`、`TEMP` 指向 `C:/Users/15146/Job Coding/NanHang/runtime/pytest-dify-qa`，不改其他工作树。

| 命令 / 阶段 | 结果 |
|---|---|
| `uv sync --locked` | 成功；创建本工作树 `.venv`，CPython 3.13.15，安装锁定的 74 个包；未改依赖与锁文件 |
| QA 基线：`$qaTests = @(rg --files tests -g 'test_qa*.py'); uv run --locked pytest -q -rs $qaTests` | `169 passed, 3 skipped`；跳过真实 DocReader/PDF 集成 |
| 红：`uv run --locked pytest -q tests/test_qa_dify_worker.py::test_worker_selects_dify_without_openai_base_or_key` | `1 failed`；旧 worker 因 OpenAI base 为空在 `parser.error` 退出 |
| 绿：同一启动用例 | `1 passed`；工厂选择真实 Dify 适配器，无 OpenAI base/key，语义 FAQ 返回既有终帧 |
| 红：`uv run --locked pytest -q tests/test_qa_dify_worker.py -k rejects_dify_embeddings` | `2 failed`；仅名称时报通用 HTTPS 错误，完整 OpenAI 嵌入配置时旧 worker 错误启动 |
| 绿：`uv run --locked pytest -q tests/test_qa_dify_worker.py` | `3 passed`；两种 Dify 嵌入配置均在服务启动前明确 unsupported |
| 红：`uv run --locked pytest -q tests/test_qa_dify_worker.py -k requires_dify_configuration` | `4 failed`；逐项缺少 Dify base/key/workflow/profile 时原校验未拒绝启动 |
| 绿：`uv run --locked pytest -q tests/test_qa_dify_worker.py` | `7 passed`；按后端校验必填项，诊断只含字段名 |
| 合成业务回归：`uv run --locked pytest -q tests/test_qa_dify_worker.py` | 扩展后 `49 passed`；覆盖真实 Dify probe、FAQ/改写/回答、SSE 重放、输入预算及 OpenAI 词法/向量路径 |
| QA 最终限定回归：`$qaTests = @(rg --files tests -g 'test_qa*.py'); uv run --locked pytest -q -rs $qaTests` | `225 passed, 3 skipped`，42.88 秒；包含本任务 56 项用例及非默认 timeout/output 上限断言 |
| 全量离线回归：`uv run --locked pytest -q -rs` | `745 passed, 11 skipped`，59.01 秒；3 项真实 DocReader/PDF、8 项 PostgreSQL 显式启用用例未运行 |
| `node --test tools/qa_workbench/*.test.mjs` | `17 passed, 0 failed, 0 skipped` |
| `git diff --check` | 成功，无空白错误；提交前另对明确暂存的三个路径执行 `git diff --cached --check` |

### 测试隔离修正

新增 OpenAI 嵌入回归最初只守卫 `httpx.HTTPTransport`，而锁定的 OpenAI SDK 默认使用 `httpx2`；一次仅含合成凭据/文本的 `embedding.example.test` 连接进入代理并因 TLS `UNEXPECTED_EOF_WHILE_READING` 失败，未得到模型响应，也未使用真实模型地址或业务数据。随后按已安装依赖源码确认 `http_client` 接缝，向真实 `OpenAIEmbeddings` 显式注入 MockTransport 客户端，并增加 `socket.create_connection` / `socket.getaddrinfo` 守卫。直接阻断所有 socket connect 的中间版本阻止了 Windows asyncio 内部 socketpair，已改为上述连接/DNS 守卫；修正后的 QA 限定回归无警告、无网络调用。

### 本轮覆盖与自审

- worker 启动不探测，精确 FAQ 不探测，首次需要模型时才 GET info/parameters + 合成 probe；后续复用 probe，逐次传入原 timeout/output 上限。
- 三类业务调用分别在 probe 与业务请求阶段注入 timeout、403、503、非法 JSON、错误 schema、输出截断；即使 `V07_MODEL_RETRIES=5`，仍仅发送一次失败请求，无模型/后端回退，失败轮次重放不再调用模型。
- 既有 FAQ/文档答案、引文、progress/delta/done、历史指代改写和 HTTP SSE 重放保持；超输入预算在 probe 前拒绝。
- 正常停止与 serve 异常均走模型/provider HTTP 客户端、解析器及两个 store 的关闭路径；OpenAI 的无 key 直连及可选嵌入路径通过合成 HTTP 回归。
- 共享核心、QA 业务算法/提示词、SSE 接口、README 索引及共用任务记录无改动；生产改动仅 worker 工厂、配置分支及嵌入配置守卫。

## 未验证与下一步

本轮完成离线验证，不代表真实模型评测或生产验收：未验证真实 Dify 实例的导入、发布版本、profile、平台节点配置和模型质量；未验证独立 Embedding workflow、真实业务服务、PostgreSQL 和打补丁的 DocReader 集成，也未部署或切换 18117。

下一步向主任务交付本分支提交 SHA，由主任务按批准方案集成；完整测试命令及红绿结果见本记录。不操作其他工作树、原 Claude 会话，不 push、不 merge。运行手册、`.env.example` 和 README 索引仍由主任务统一维护。
