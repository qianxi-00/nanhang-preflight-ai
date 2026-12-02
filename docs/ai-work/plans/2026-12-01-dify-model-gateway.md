# 模型调用改走编排平台中间层（Dify 先行）方案

状态：2026-12-01 用户批准按 §6 分阶段实施，执行安排见 §6.1。分支 `agent/dify-model-gateway`（已快进到 dev `0abd922`）。用户将把附件 [Dify workflow DSL 草稿](2026-12-01-dify-model-gateway.workflow.yml) 导入自部署 Dify 并提供测试接口；真实调用先只用合成数据。推送、部署和环境切换另行确认。

## 1. 背景与目标

本项目当前通过 OpenAI-compatible HTTP 调模型；测试网络可用用户自部署的 Dify，生产环境只可使用内网编排平台已发布的 Workflow/Agent。用户希望把模型调用统一移到编排平台，并指定先完成 Dify 方案；**本稿先做完整调用点盘点、调研、可导入草稿与分阶段实施设计，需用户批准后才改业务代码**。未获批准前不导入 Dify、不发送模型请求、不切换测试/生产环境。

目标是评估并设计一个保持现有 `prompt + payload + Pydantic schema → 已验证结果` 调用契约的薄适配层：调用预算、队列/租约、并发槽、缓存、逐项业务校验和 HTTP 契约不变，用户自建 Dify 仅负责执行一次已发布的模型工作流。必须覆盖生产文本调用、旧版/评测工具及可选 Embedding 的去向，并将动态 Schema、输出截断、长输入、超时重复计费、平台记录原文等差异明确列为验收条件。

**推荐结论：** 首先以 Dify 自建 Workflow Service API 做后端一条受配置控制的分支，保留当前 OpenAI 路径作为明确选择和回归基线；由专用小型 Workflow 接受系统提示词、JSON 文本载荷和本次输出上限，再将模型正文、结束原因及用量元数据返回。我方仍解析并严格校验 Pydantic。只有离线回归、测试 Dify 合成调用和质量评估都通过，才另行申请环境切换。C4 多轮纠错和 C3 向量 Embedding 是分开的交付门槛，不将它们隐藏在“C1 可用”里。

**完成状态（2026-12-02 更新）：** 共享核心、SOP/纪要、QA、C2/C4 与评测入口已在 `agent/dify-model-gateway` 本地集成。回归为 `864 passed, 11 skipped`，Node 为 `17 passed`；本机 Dify 1.20.0 已完成导入发布、真实模型合成调用、动态上限、截断、版本/profile 漂移和 C4 五阶段检查，详见[实施记录](../tasks/dify-model-gateway-implementation.md)。后文保留方案阶段的调研和验收要求，不能据此把数据保留治理、代表性业务质量、旧版兼容或生产切换当成已完成。

## 2. 现有模型调用点盘点

盘点基于 `8db0996`，方法是对 `src/ tools/ evals/ tests/` grep `openai|langchain|ChatOpenAI|OpenAIEmbeddings|chat/completions|httpx`、`StructuredModel|ChatModel|fit_input`、`runtime.call|runtime.fits|self._call(`，再逐个读调用链。结论：**发请求的客户端有 4 个（C1-C4）；经 C1 的业务调用点 21 个（按提示词变体计：①3、②4、③1、④4、⑤5、⑥3、⑦探测 1），另有 Embedding 2 处、离线评测工具 C4 的 5 段、首版遗留 C2 的 1 处，合计 29 处**。LangGraph 只编排步骤和存检查点（`sop_v07_runtime.py:112-132`），不直接调模型；LangChain 只出现在 C1 和 C3。

### 2.1 发请求的客户端（迁移的真正对象）

| 编号 | 位置 | 用途 | 依赖的 OpenAI 协议特性 | 部署状态 |
|---|---|---|---|---|
| C1 | `src/preflight_ai/platform/sop_v07_model.py:37-124` `StructuredModel` | SOP 审查、终审、纪要、QA 共用的结构化调用 | LangChain `ChatOpenAI`（L70-74：`temperature=0`、`max_tokens` 在线上序列化为 `max_completion_tokens`、`timeout`、`max_retries=0`、`use_responses_api=False`）；`with_structured_output(method=json_schema\|function_calling\|json_mode, include_raw=True, strict=False)`（L75-79）；可选 `extra_body.thinking`（L69）；`finish_reason=='length'` 判输出截断（L80）；`v07_model_unix_socket` 走 UDS 并关闭环境代理（L47-50）；无 key 时删掉 Authorization 头（L44-53）；`probe` 用合成输入按 json_schema→function_calling→json_mode 探测（L100-120）。不用流式、不用 usage、不用多轮消息 | 18117 的 worker、qa-worker 在用；测试环境配置为 `V07_MODEL_STRUCTURE=json_mode`（`docs/ai-work/handoffs/sop-minutes-local-dev.md:67`） |
| C2 | `src/preflight_ai/platform/model.py:10-30` `ChatModel` | 首版 SOP（V0.6 以前）`app/worker.py:15` → `modules/sop_review/runner.py:88` → `judge.py`；`evals/sop_review/compare.py:60` | 裸 httpx POST `/chat/completions`，`response_format=json_object`，`temperature=0`，读 `choices[0].message.content` | 未部署：compose 里没有 `preflight_ai.app.worker` 服务（`compose.*.yaml` 只起 `v07_worker`、`qa_worker`、`v08_sender`、`sop_primary`/`v07_api`）。`tests/test_rounds.py`、`tests/test_sessions.py` 仍覆盖其 API |
| C3 | `src/preflight_ai/app/qa_worker.py:49-66` `_embeddings` | QA 文档切片和查询向量 | LangChain `OpenAIEmbeddings`（`/embeddings`，`max_retries=0`，`check_embedding_ctx_length=False`），要求 HTTPS | 可选。不配 `QA_EMBEDDING_NAME` 时只走词法检索（`qa_worker.py:50-53`）；文档（`docs/modules/qa/runbook.md:16`）只写“可选、配套填写” |
| C4 | `tools/sop_coverage/judge.py:98-140` `HttpChatClient.complete`，`_complete` L486-571 | 离线静态 SOP 覆盖率批量评测（stage0/a/b/c/d 五段） | 裸 httpx `/chat/completions`；`json_object`，遇 400 且报错含 `response_format` 时去掉重发（L119-125）；读 `usage`；**校验失败时把上次 assistant 输出和一条 user 纠错消息追加成多轮再发**（L533-547）；自己的配置 `tools/sop_coverage/config.py:36-75` 直接读 `MODEL_BASE_URL/MODEL_NAME/MODEL_API_KEY/MODEL_TIMEOUT_SECONDS/SOP_COVERAGE_CONCURRENCY/SOP_COVERAGE_MAX_TOKENS` | 本地评测工具，不部署 |

不属于模型调用、但在 grep 结果里出现的：`platform/qa_docreader.py` 是 WeKnora docreader 的 gRPC 解析；`platform/qa_provider.py`、`app/v08_sender.py` 是业务回调；`tools/qa_workbench/server.py` 转发到算法 QA 接口；`evals/sop_review/v07_smoke.py`、`v08_replay.py` 调算法自己的 HTTP 接口。

### 2.2 调用治理（迁移时必须原样保留）

| 位置 | 行为 |
|---|---|
| `platform/sop_v07_runtime.py:93-110` `TaskRuntime.call` | 调用前用 `fit_input` 估算输入（`[prompt, payload, schema]` 的 UTF-8 字节数 + 512，`sop_v07_model.py:127-130`），超 `limits.context` 报 `INPUT_BUDGET_EXCEEDED`；`store.reserve_call` 按估算值记调用次数和 token 预算（`sop_v07_store.py:152-160`，超限 `TASK_BUDGET_EXHAUSTED`）；单次超时 `min(limits.timeout, 任务剩余时间)`；只对 `TransportError`（超时、不可用、408/429/5xx）指数退避重试 `limits.retries` 次 |
| `platform/sop_v07_runtime.py:28-64` `ModelSlots` | 并发槽：每会议 `v07_model_per_meeting`（3）、全局 `v07_model_global`（6），PostgreSQL 用两组 advisory lock，SQLite 用进程内信号量 |
| `platform/sop_v07_runtime.py:85-91` `memo` | 按工作键缓存已校验产物，重启后复用；未经校验的结果不缓存 |
| `modules/sop_review/v07_queue.py:55-60` | 认领时把 `model_name` 和 `limits`（context/output/calls/tokens/retries/timeout）冻结进 plan |
| `app/v07_worker.py:94-95` | plan 里的模型名与当前 `MODEL_NAME` 不同则报 `MODEL_CONFIGURATION_CHANGED`（可重试） |
| `app/v07_worker.py:181-189` | 启动时先 `probe`，`--probe-model` 只探测不启动 worker |
| `app/qa_worker.py:38-46` `_model_adapter` | QA 自己查输入预算（同一个 `v07_model_context_tokens`），超时用 `model_timeout_seconds`，输出上限用 `v07_model_output_tokens`；QA 不在启动时探测，第一次调用时探测（`sop_v07_model.py:122-124`） |
| `modules/qa/turns.py:395-401` `_call` | QA 不重试：任何异常都转成该步骤的失败码（`FAQ_MATCH_FAILED`、`RETRIEVAL_FAILED`、`GENERATION_FAILED`） |

错误码出口（`sop_v07_model.py:80-98`）：`MODEL_NOT_CONFIGURED`、`MODEL_OUTPUT_LIMIT`（可重试）、`MODEL_INVALID_OUTPUT`（可重试，业务层据此拆分或修复）、`MODEL_TIMEOUT`/`MODEL_UNAVAILABLE`（`TransportError`）、`MODEL_STRUCTURE_UNSUPPORTED`（400/415/422）、`MODEL_REQUEST_REJECTED`（其他 4xx）。业务层（`v07_review.py:410-425`、`v08_final_evidence.py:232-247`、`meeting_minutes/v07.py:105-108,272-277`）按 `MODEL_INVALID_OUTPUT`、`MODEL_OUTPUT_LIMIT` 决定拆分、补一句提醒重问或降级，所以新实现**必须产出同一组错误码**。

### 2.3 业务调用点（全部经 C1，接口是“系统提示词 + JSON 载荷 + Pydantic 结构 → 已校验对象”）

| 类 | 调用点（文件:行） | 提示词 / 结果结构 | 输入量级 | 输出校验 |
|---|---|---|---|---|
| ① SOP 阶段审查（主会、补录） | 扫描 `v07_review.py:334-339` `_scan_request`（`_SCAN_PROMPT` L58），窗口调用 L830-831；回读 `_reread_request` L303-332（`_REREAD_PROMPT` L68、`_BATCH_REREAD_PROMPT` L75），调用 L671-682；统一出口 `_model_result` L340-349（`runtime.call` L346） | `_Findings`（`extra=forbid, strict`，L106-131） | 规则 + 主会/补录全部或窗口原文；按 `transcript_windows` 切到 500,000 预算内。参考：一段 22 分钟样本转写 51,809 字节（`evals/9-19_13m55s-36m35s/transcript.txt`），静态 SOP 15,322 字节 | Pydantic；要点集合必须与输入一一对应（L418-426）；引文必须逐字出现在给定段（`_visible_refs` L352-364） |
| ② SOP 审查修复轮 | 同文件 `_findings` 内：对半拆分 `:split:` L399、格式错误补提醒 `:malformed` L416、单点重问 `:retry` L425、引文修复 `:validate:` L442-452 | 同上，提示词追加一句提醒 | 同上或更小 | 同上 |
| ③ SOP 增量更正核对 | `v07_review.py:608-631` `_correction`（`_CORRECTION_PROMPT` L95，`_Correction` L134-138，调用 L617） | retain/revoke | 单要点 + 增量邻段 | 同上 |
| ④ V0.8 终审 | 主会检索 `v08_final_evidence.py:251-262` `_search_request`、`_search_window` L282 起（调用 L287，修复 L326）；逐点裁决 `_decide` L348 起（`_PROMPT` L18，调用 L377），`_checked_call` L225-247 带 `repair_hint` 重问一次 | `_Findings`；裁决结构由 `_decision_schema` L98-125 **每次按候选组用 `create_model` 动态生成**，含 `Literal` 选项和 `anyOf` 约束 | 全场主会窗口；单点裁决较小 | Pydantic + 引文、候选处置一致性 |
| ⑤ 协作纪要 | 扫描 `meeting_minutes/v07.py:128` `_scan_window`（调用 L137，`SCAN_PROMPT`/`SPAN_SCAN_PROMPT` 见 `_v07_content.py:89,91`）；扫描修复 `_reread_scan` L98（调用 L104，`_SCAN_REPAIR_PROMPT` L23）；成文 `_draft_topic` L240（调用 L271，`DRAFT_PROMPT`/`REPAIR_PROMPT` `_v07_content.py:96,112`）；LangGraph 图 L686-700 | `ScanOutput`、`SpanScanOutput`、`DraftOutput`（`_v07_content.py:38-72`） | 窗口原文；成文按引文邻段（`_source_reads` L196 起按预算收窄） | Pydantic + 引文定位；结构非法时降级为 issue（L272-277） |
| ⑥ QA 问答 | `modules/qa/turns.py`：FAQ 语义匹配 L440、检索改写 L452（最多两次 L480、L484）、回答 L473（最多两次 L493、L502）；提示词 `PROMPTS` L14-31 | `_FaqMatch`、`_Rewrite`、`_Answer`（L154-183） | 问题 + 最多 4 轮/6,000 字历史 + 8 个 FAQ 候选或 ≤16 个证据块；请求体上限 `qa_request_max_bytes=32768` | Pydantic；引文逐字可找回；改写 ≤2000 字 |
| ⑦ 探活与评测 | 探测 `sop_v07_model.py:100-120`、`v07_worker.py:173,183`；评测 `evals/sop_review/v08_eval.py:33-47`（`approved_model_client` 把目的地钉死为 `<base>/chat/completions`）、L229；`evals/sop_review/v08_final_replay.py:150-170`（要求 `model_name=='deepseek-flash'`、base 为 `https://api.deepseek.com/v1`）；`evals/sop_review/compare.py:60`（C2） | `ProbeResult`（L28-34）及上面各类 | 合成或获准样本 | 同各类 |

另有 Embedding（C3）两处：入库 `modules/qa/knowledge.py:242-254`（每批 32 块），查询 `knowledge.py:286-287`；以及 C4 的五段（`tools/sop_coverage/judge.py:573,587,603,622,639`）。`tools/qa_workbench/demo.py:36` 和 `library_chat.py:73` 用合成 `answer` 替身，不发模型请求。

与 OpenAI 线上格式绑定的测试：`tests/test_sop_v07_model.py`（MockTransport，断言 `thinking`、`max_completion_tokens`、`response_format`）、`tests/test_sop_v08_final_evidence.py:907`（MockTransport 返回 OpenAI 响应）、`tests/test_sop_v08_eval.py:112-127`（批准地址）、`tests/test_sop_coverage_judge.py:24`（URL 拼接）。

### 2.4 配置键（`src/preflight_ai/platform/config.py`）

| 键 | 默认 | 用途 |
|---|---|---|
| `model_base_url`、`model_name`、`model_api_key` | 空 | C1/C2 的端点、模型名、Bearer |
| `model_timeout_seconds` | 45（1-300） | 单次调用超时；也是 plan 里的 `limits.timeout`、QA 超时、启动探测超时 |
| `v07_model_context_tokens` | 500,000 | 单次输入预算（按字节估算），SOP 和 QA 共用 |
| `v07_model_output_tokens` | 64,000 | 单次输出上限，SOP 和 QA 共用 |
| `v07_model_max_calls` / `v07_model_max_tokens` | 160 / None | 单任务调用次数和累计输入预算 |
| `v07_model_retries` | 2（0-5） | 传输类失败重试次数 |
| `v07_model_per_meeting` / `v07_model_global` | 3 / 6 | 并发槽 |
| `v07_model_unix_socket` | 空 | 经本机 UDS 网关调用 |
| `v07_model_structure` | `auto` | json_schema / function_calling / json_mode |
| `v07_model_thinking` | None | DeepSeek `thinking` 开关 |
| `qa_embedding_base_url`、`qa_embedding_name`、`qa_embedding_api_key` | 空 | 可选 Embedding |
| `worker_concurrency` | 2 | 每进程并行任务数（间接决定模型并发） |
| `v07_review_deadline_seconds` / `v07_final_deadline_seconds` / `v07_minutes_deadline_seconds` | 180 / 300 / 600 | 单任务截止时间，约束单次超时上限 |
| `qa_turn_timeout_seconds` | 90 | 单轮问答截止 |

`tools/sop_coverage/config.py` 另读 `MODEL_*`、`SOP_COVERAGE_*` 环境变量，不经 `Settings`。

### 2.5 迁移难点

1. **SOP 长输入**（①②④⑤）：单次可到数百 KB，必须确认 Dify 开始节点变量、LLM 节点和网关都放得下，否则要在我方切更小的窗口，调用次数和成本上升。
2. **V0.8 终审裁决的动态 Schema**（④）：每次调用结构不同，Dify LLM 节点静态的结构化输出配置用不上，只能把 Schema 写进提示词、客户端校验（与现网 `json_mode` 一致）。
3. **截断判断与错误码**：现在靠 `finish_reason=='length'` 报 `MODEL_OUTPUT_LIMIT`，业务层据此拆分重问；Dify 要在 workflow 输出里把 finish_reason 带回来，否则只能退化为“JSON 解析失败”。
4. **C4 的多轮纠错**：其他调用点都是 system + user 两段，只有 C4 追加 assistant/user 消息，需要把多轮拼进 user 文本或给 workflow 加一个消息数组输入。
5. **评测的目的地钉死**（⑦）：`approved_model_client` 和 `v08_final_replay` 写死了 OpenAI 路径和 DeepSeek 地址，换中间层后要新的“批准端点”校验。
6. **Embedding**（C3）：Dify Service API 没有对外的 Embedding 接口（见 §3），只能另起一个 workflow 或者在内网平台另找接口。

## 3. 编排平台调研（Dify 为主）

版本基准：Dify 最新发布为 `v1.20.0`（2026-11-18，`gh release list --repo langgenius/dify`）。1.20.0 的工作流引擎已拆到独立包 graphon：`api/pyproject.toml` 第 60 行 `graphon==0.8.0`，第 83 行钉到 `langgenius/graphon` 的 `4fa22141774dff80e90e4dfa98ea3e6fbf0421bb`。下文源码路径凡以 `api/` 开头指 `langgenius/dify@1.20.0`，以 `src/graphon/` 开头指 `langgenius/graphon@4fa2214`；本地副本在 `/tmp/dify/`（上一会话下载，文件名编码路径）。**测试 Dify 的实际版本未知**，低版本的行为可能不同，见 §8。

### 3.1 开始节点输入变量

- 文本类变量（`text-input`、`paragraph`）只在变量显式设置了非零 `max_length` 时由服务端校验长度：`api/core/app/apps/base_app_generator.py` `_validate_inputs` 中 `case VariableEntityType.TEXT_INPUT | VariableEntityType.PARAGRAPH: if variable_entity.max_length and len(value) > variable_entity.max_length: raise ValueError(...)`。不设 `max_length` 就没有服务端长度上限；按字符数（`len`）而不是字节计。
- 同文件 `_sanitize_value` 会删掉字符串里的 `\x00`；字典值只允许出现在 `file` 和 `json_object` 类型变量上（`_prepare_user_inputs` 的 `invalid_dict_keys` 检查），`json_object` 变量要求传 dict。
- `MAX_VARIABLE_SIZE`（默认 204,800 字节，`api/configs/feature/__init__.py`）只在 `api/factories/variable_factory.py` 的 `build_conversation_variable_from_mapping`、`build_environment_variable_from_mapping`、`build_pipeline_variable_from_mapping` 里检查（`_build_variable_from_mapping` 末尾 `if result.size > dify_config.MAX_VARIABLE_SIZE`）。开始节点输入不走这条路径：`src/graphon/nodes/start/start_node.py` `StartNode._run` 把已校验的输入原样放进输出。上一会话的线索属实。
- 结论：我方把系统提示词和用户载荷作为两个 `paragraph` 变量传入，DSL 里不写 `max_length`（或写一个足够大的值），由我方 `fit_input` 预算控制长度。

### 3.2 应用类型

`api/models/model.py` `AppMode` 有 `completion`、`workflow`、`chat`、`advanced-chat`（Chatflow）、`agent-chat`、`agent`、`channel`、`rag-pipeline`。

| 类型 | 调用接口 | 与本项目的匹配 |
|---|---|---|
| Workflow（`workflow`） | `POST /v1/workflows/run` | 输入全部经 `inputs`，结束节点的 `outputs` 可以自定义多个字段（`text`、`finish_reason`、`usage`、契约版本），无会话状态，支持 blocking 和 streaming。**选它** |
| Chatflow（`advanced-chat`） | `POST /v1/chat-messages` | `query` 必填（`api/controllers/service_api/app/completion.py` `ChatRequestPayload.query`），每次调用会建会话、可带记忆，回复是 answer 文本。我方每次调用独立，会话是多余状态 |
| Agent（`agent`、`agent-chat`） | `POST /v1/chat-messages` | 新 `agent` 模式只支持 streaming（同文件 `_resolve_agent_app_streaming`：`Agent App only supports streaming response mode.`）；Agent 会自主调用工具，输出不可控 |
| 文本生成（`completion`） | `POST /v1/completion-messages` | 只有一个模型加提示词模板，返回 `answer`，不能自定义输出字段，带不回 `finish_reason` |

内网平台若只发布 Agent/对话型应用，退路见 §4.8。

### 3.3 `/v1/workflows/run` 的请求与响应

- **鉴权**：`Authorization: Bearer <应用 API Key>`，一把 key 只对应一个应用（`api/controllers/service_api/wraps.py` `extract_service_api_bearer_token`、`validate_and_get_api_token`）。缺 key 或 key 无效返回 401；应用不存在、状态异常、关闭了 API、工作区已归档返回 403（同文件 `validate_app_token`）。
- **请求体**：`inputs`（dict，必填）、`response_mode`（`blocking`/`streaming`，省略即 blocking）、`user`（必填，缺失时 `ValueError("Arg user must be provided.")`）、`files`、`trace_session_id`（`api/controllers/common/controller_schemas.py` `WorkflowRunPayload`；`api/controllers/service_api/app/workflow.py` `WorkflowRunPayload`、`WorkflowRunApi.post`）。`POST /v1/workflows/{workflow_id}/run` 可指定运行某个已发布版本（`WorkflowRunByIdApi`）。
- **blocking 响应**：`{task_id, workflow_run_id, data: {id, workflow_id, status, outputs, error, elapsed_time, total_tokens, total_steps, created_at, finished_at}}`（`api/core/app/entities/task_entities.py` `WorkflowAppBlockingResponse`）。`status` 取值 `scheduled/running/succeeded/failed/stopped/partial-succeeded/paused`（`src/graphon/enums.py` `WorkflowExecutionStatus`）。`elapsed_time` 是秒（float），`total_tokens` 是整个工作流累计值。
- **节点失败时 HTTP 仍返回 200**，`data.status=failed`，`data.error` 是一段文本；只有工作流以外的错误（`ErrorStreamResponse`）才变成 HTTP 错误（`api/core/app/apps/workflow/generate_task_pipeline.py` `_to_blocking_response`）。所以客户端必须同时检查 HTTP 状态和 `data.status`。
- **streaming**：SSE。Workflow 流首帧是 `ping`，运行中约每 10 秒一个 `ping`（`api/core/app/apps/base_app_queue_manager.py` `listen` 每 10 秒发 `QueuePingEvent`）；事件依次是 `workflow_started`、`node_started`、`node_finished`、`text_chunk`、`workflow_finished`；节点失败体现在 `workflow_finished.status=failed`，其他失败以 `event: error`（`status`、`code`、`message`）结束；事件里的 `task_id` 可用于 `POST /v1/workflows/tasks/{task_id}/stop`，`workflow_run_id` 可用于 `GET /v1/workflows/run/{workflow_run_id}` 查结果（文档 https://github.com/langgenius/dify-docs/blob/main/en/api-reference/guides/streaming.mdx ）。同一文档说明 blocking 的长请求可能被代理切断。
- **HTTP 错误码**（`WorkflowRunApi.post` 的 except 分支 + `api/controllers/service_api/app/error.py` + `api/libs/external_api.py` 的通用映射）：

| HTTP | `code` | 触发 |
|---|---|---|
| 400 | `not_workflow_app` | 应用不是 Workflow 类型 |
| 400 | `invalid_param` | `ValueError`，含 `user` 缺失、`inputs` 类型或必填校验失败 |
| 400 | `provider_not_initialize`、`provider_quota_exceeded`、`model_currently_not_support` | 应用里配置的模型凭据未初始化、配额用尽、模型不可用 |
| 400 | `completion_request_error` | 工作流启动前抛出的 `InvokeError` |
| 401 / 403 | `unauthorized` / 见上 | 鉴权、应用状态 |
| 429 | `too_many_requests` | 应用并发超限（`RateLimit.enter` 抛 `AppInvokeQuotaExceededError`，它是 `ValueError` 子类，`external_api.py` 单独映射为 429） |
| 429 | `rate_limit_error` | `InvokeRateLimitError`（`api/controllers/web/error.py` `InvokeRateLimitError`） |
| 500 | `internal_server_error` | 其他异常 |

错误体是 `{code, message, status}`。401 的 `code` 值按 `external_api.py` 的通用处理推断，未逐行核对。

### 3.4 LLM 节点：输出、动态参数与结构化能力

- `src/graphon/nodes/llm/node.py:710-729` 明确输出 `text`、`reasoning_content`、`usage`、`finish_reason`；启用结构化输出时才另有 `structured_output`。结束节点可以直接引用这些变量（`nodes/end/end_node.py:34-42`），不需要代码节点拆 JSON。
- `reasoning_format` 默认 `tagged`，会把思考标签留在正文；选 `separated` 才能让正文与推理内容分开（`nodes/llm/entities.py:79-95`、`node.py:682-687`）。本方案只返回正文，不输出 `reasoning_content`。这不是所有插件都能正确分离的保证，仍须用合成输入验收。
- 动态 Schema 不放进 Dify 静态结构化配置，随系统提示词逐次传入；Dify 原生结构化输出关闭，客户端用原来的 Pydantic schema 校验。`node.py:271-282` 会在模型声明特性且不含 `STRUCTURED_OUTPUT` 时拒绝原生结构化调用。**“提示词要求 JSON”不等于提供商原生 `response_format=json_object` 保证**，格式失败率需要单独评测。
- **纠正调研中间结论：不能因为 `completion_params` 的类型是 dict，就断言参数只能静态配置。** 固定版本源码 `node.py:331-337` 调用 `llm_utils.resolve_completion_params_variables`；`llm_utils.py:592-656` 会解析字符串参数里的 `{{#节点.变量#}}`，并将数字/布尔字符串恢复为对应类型。因此在本版本中可写 `max_tokens: '{{#1810000000000.output_tokens#}}'`，从开始节点的 number 变量逐次传入上限；温度仍固定为 0。
- 上述两份源码已再次通过 GitHub Contents API 与本地 `git hash-object` 比对：`node.py` blob `aa2f40392f1ff08d740e492a3065cdc5c125ee96`，`llm_utils.py` blob `7ee3b4aa4bc77ef4727e93b89d095d9639e8b74c`，均匹配 graphon `4fa2214`。**动态参数的引擎能力已核实，但用户实例版本、编辑器是否保留变量引用、具体模型插件的参数名/范围及实际转发，尚未验证。** 导入后须分别用 512 和 1024 做合成探测，并核对脱敏参数元数据；不能只看结束节点回显的数字就认定参数生效。
- 若实际版本不支持动态参数，不把 `output_tokens` 悄悄忽略。改用两个已发布配置：探测配置固定 512、业务配置固定双方约定的输出上限；客户端只允许请求与配置一致的上限。旧版兼容配置须重新导出 DSL 并验收，不靠手改文件版本号“兼容”。

### 3.5 长输入、并发与超时

以下是调研基准版本的默认值，不是用户实例的实测配置，也不是建议把所有上限调大：

| 层 | 已核实默认值 / 行为 | 本方案处理 |
|---|---|---|
| 开始节点 | 未显式设置非零 `max_length` 时，不执行该字段的字符数限制（§3.1） | 两个 paragraph 不写 `max_length`；我方继续先做预算检查；导入后确认编辑器没有补回小上限 |
| HTTP 入口 | nginx `NGINX_CLIENT_MAX_BODY_SIZE=100M`；`NGINX_PROXY_READ_TIMEOUT/NGINX_PROXY_SEND_TIMEOUT=3600s`；`proxy_buffering off` | 几百 KB 请求小于默认请求体上限，但额外 ingress、WAF 和实际部署配置须核对 |
| 应用 / 工作流 | `APP_MAX_EXECUTION_TIME=3600`；`WORKFLOW_MAX_EXECUTION_TIME=3600`；`WORKFLOW_MAX_EXECUTION_STEPS=500` | 三节点工作流无循环；我方单次 45 秒及任务 180/300/600 秒截止时间不随平台默认值放宽 |
| 并发 | `APP_DEFAULT_ACTIVE_REQUESTS=0`、`APP_MAX_ACTIVE_REQUESTS=0` 表示默认不限制；具体应用可另有限额 | 保留现有 SOP 并发槽与预算；QA 原有并发行为不变，不宣称 SOP 槽同时覆盖 QA；实测 429 后由现有策略处理 |
| 插件 | `PLUGIN_DAEMON_TIMEOUT=600.0`；OpenAI-compatible SDK 一处正常请求使用 `(10, MAX_REQUEST_TIMEOUT)`，验证请求用 `(10, 300)` | 不能把 600 秒当模型请求统一上限；`MAX_REQUEST_TIMEOUT` 的实际值及插件重试未核实，列为部署验收项 |
| WSGI | 下载的 Docker api-worker 默认文件中 `GUNICORN_TIMEOUT=360` | 作用对象和 worker 类型以实际 Compose 为准，不能据此认定 API 请求一定能运行 360 秒 |
| 代码节点 | `CODE_MAX_STRING_LENGTH=400000`、`CODE_MAX_DEPTH=5`、字符串/对象数组各 30 项 | 通用文本工作流不使用代码节点，因此不受其输出校验路径影响；不为本方案全局放宽 sandbox 限制 |

来源：`api/configs/feature/__init__.py`、`docker/envs/infrastructure/nginx.defaults`、`docker/nginx/proxy.conf.template`、`docker/envs/core-services/api-worker.defaults`、`src/graphon/nodes/code/limits.py`；工作流时间配置由 `api/core/workflow/workflow_entry.py` 传入引擎。

Dify 的 `response_mode=blocking` 只控制客户端响应形式，LLM 节点内部仍可用模型流式调用（`node.py:745-770`），两者不能混淆。第一版客户端选 blocking，方便保持当前同步接口；如果实际入口不能承受所需时长，先切 streaming 并在客户端收齐最终结果再交业务，**不是修改业务接口为流式，也不是无限延长 read timeout**。SSE 的 ping 不应重置我方总截止时间。

另一个不能消失的边界：HTTP 超时或连接关闭不代表 Dify/模型已停止，blocking 超时后也可能拿不到 task_id。外层重试可能产生重复计费；本地工作键不是 Dify 的服务端幂等键，详见 §4.5 和 §7。

### 3.6 数据落盘与日志

- 自部署仍会新增一份平台侧数据副本。LLM 节点的 `process_data` 含 `prompts`（`node.py:689-708`），节点执行仓库保存 inputs/outputs/process_data。大变量在记录中截断时，仓库会 `_truncate_and_upload`，将完整内容经 `FileService.upload_file` 存到平台存储；**界面显示截断不代表原文未保存或已经删除**（`api/core/repositories/sqlalchemy_workflow_node_execution_repository.py`）。
- `WORKFLOW_VARIABLE_TRUNCATION_MAX_SIZE=1024000`、字符串阈值 100000 字符、数组阈值 1000 是执行记录截断配置，不能当作模型输入上限或脱敏机制。客户端须验证大响应完整性，不依赖执行日志的显示值。
- `WORKFLOW_LOG_CLEANUP_ENABLED=false`，`WORKFLOW_LOG_RETENTION_DAYS=30`；只设置保留天数、不打开清理，并不能保证 30 天后删除。还须确认对象存储原文、备份及外部 tracing 的清理范围。
- 验证阶段只传合成文本；真实样本的模型/平台目的地授权、Dify 访问角色、日志保留与备份策略确认后再接入。仓库只记录字段、错误码、计数、运行 ID、耗时和经批准的样本引用，不保存 API Key、原始请求/响应或思考内容。

### 3.7 探活与 DSL 兼容

- `GET /v1/info` 返回应用名称、描述、mode 等；`GET /v1/parameters` 返回输入表单配置；`GET /v1/meta` 返回工具图标等信息（`api/controllers/service_api/app/app.py`）。前两个可做**不调用模型的配置预检**：鉴权通过、mode 为 workflow、必需变量及类型存在。它们不能证明模型可用、finish_reason 存在或某个发布版本的参数已生效。
- 真正 `--probe-model` 仍须运行一次合成输入，验证完整输出契约、Pydantic 和 `finish_reason`。Dify 分支不再尝试 json_schema/function_calling 三种 OpenAI 协议；它只有已声明的 workflow-json 契约，成功后缓存能力。失败不回退到直连供应商。
- Dify `api/constants/dsl_version.py` 的 `CURRENT_APP_DSL_VERSION='0.7.0'`。`api/services/dsl_version.py`：非法版本失败；比实例更新的 DSL 或更低 major 进入 `PENDING`；更低 minor 导入带警告；其他完成。因此附件按 **0.7.0** 写，不能承诺任意旧版直接导入。
- 附件采用官方 `api/tests/fixtures/workflow/basic_llm_chat_workflow.yml` 的 Start→LLM→End 图结构；关闭重试使用实际字段 `retry_config.retry_enabled=false`（`BaseNodeData.RetryConfig`），不使用旧 fixture 中会被忽略的 `enabled` 字段。provider/model 需要在用户自己的实例中选择；没有模型凭据，也不自动安装插件。
- 契约版本和模型配置标识放在普通字符串环境变量，通过结束节点直接引用 `['env', 名称]`。`api/factories/variable_factory.py:70-84` 将环境变量放入此命名空间，End 节点从变量池直接读取。它们是部署配置声明，不是签名，也不能替代 DSL 导出校验或发布版本冻结；真实导入仍待用户执行。

### 3.8 同类平台对照：只能复用内部契约，不能假定协议互通

| 平台 | 本轮官方资料确认的范围 | 对本项目的结论 |
|---|---|---|
| Dify 自部署 | 已逐项检查的 Workflow Service API、DSL、节点与执行记录行为（§3.1–3.7） | 本轮提供可导入后配置的 DSL 草稿和确定的客户端适配设计 |
| Coze Studio | 官方 README 明确包含应用/Agent/工作流的构建发布、工作流与对话 API，Community Edition 使用 Personal Access Token；引导到官方 wiki API Reference | 同样适合用“发布应用→API 调用”承接一次生成，但它的 token 作用域、输入/输出、发布版本与 Dify 不同；没有实际联调，不声称能导入本 YAML |
| FastGPT | 官方 README 声明可视化 Flow 编排、模型调用和 OpenAPI 文档入口 | “有工作流和 API”不足以证明 finish_reason、动态输出上限或任意消息角色兼容；仅作能力对照，不选它新增部署 |
| 用户生产内网编排平台 | 已知只通过已编排应用提供模型能力，产品和正式 API 尚未提供 | 以 §4.8 的能力清单对接，不套用 Dify 名称、路径或 key 语义 |

Coze Studio 调研快照为 `fefb05ff27be1da939612fbf9faf5db62583b8ae`，FastGPT 为 `7f26e08b5d308bb17e4bf663d20a7438a471380a`（2026-12-01 查询 main）；这里只读取其官方说明，没有把 README 功能声明提升为运行时/限额验证。推荐先把现有测试 Dify 走通，而不是为了做抽象同时实现三套平台客户端。

## 4. 方案设计

### 4.1 推荐路线与不做的事

**推荐“薄工作流 + 客户端适配”，不迁移算法到 Dify，也不新增一个伪装成 OpenAI 的 HTTP 服务。**

```text
SOP / 终审 / 纪要 / QA
    → 原有预算、并发、memo、业务校验
    → create_structured_model(Settings)
        ├─ openai：现有 StructuredModel（保留）
        └─ dify_workflow：DifyStructuredModel
             → DifyWorkflowClient
             → 用户自部署 Dify 的专用已发布 Workflow
             → Dify 已配置且获准使用的模型
             ← 正文 / finish_reason / usage / 契约与配置标识
    ← Pydantic 已校验对象
```

- 提示词、动态 Schema、切窗、引文逐字校验、候选约束、任务队列、检查点、重试策略和结果回调继续在本仓库维护。Dify 只承接一次模型生成，既不读算法数据库，也不直接回调业务。
- 第一阶段接通 C1 及其启动探测，覆盖部署中的 SOP、终审、纪要、QA 文本调用；第二阶段覆盖 C2、C4 和启用了的 C3。四个客户端全部有归属，**不会把“生产文本调用通过”说成“所有模型调用已经迁移”**。
- OpenAI 后端保留作显式配置选择和回归基线；Dify 故障时不自动回退直连，不向第二个模型重复发送原文。回退由人员在结清在途任务后切配置。
- 不安装第三方 Dify SDK，不改 LangGraph，不在本阶段删除 LangChain 依赖，不改外部 SOP/QA HTTP 契约，不修改 Dify 源码。

### 4.2 统一内部接口与文件边界

沿用现有结构化模型的鸭子类型接口，不为了两个后端引入插件注册表或新继承体系：

```python
# 现有业务消费的形状不变；实现阶段在原文件新增小工厂。
def create_structured_model(settings, *, http_client=None):
    if settings.model_backend == 'openai':
        return StructuredModel(settings, http_client=http_client)
    from preflight_ai.platform.dify_model import DifyStructuredModel
    return DifyStructuredModel(settings, http_client=http_client)

# DifyStructuredModel 对外提供：
# probe(timeout) -> 'workflow_json'
# __call__(key, prompt, payload, schema, *, timeout, output_tokens) -> schema 实例
# close() -> None
```

| 文件 | 计划职责 / 改动 |
|---|---|
| `platform/config.py` | 集中定义后端选择与 Dify 配置，不分散读环境变量 |
| `platform/sop_v07_model.py` | 保留 `StructuredModel`、错误类型、编码和预算函数；只加 `create_structured_model` 工厂，避免搬动已测通的 OpenAI 路径 |
| **新增** `platform/dify_model.py` | `DifyWorkflowClient` 负责 HTTP、响应契约、元数据和错误映射；`DifyStructuredModel` 负责 prompt+schema 和 Pydantic；同文件两个紧耦合小类，不新起服务 |
| `app/v07_worker.py`、`app/qa_worker.py` | 从直接构造 `StructuredModel` 改为调用工厂，关闭语义不变 |
| `modules/sop_review/v07_queue.py`、`app/v07_worker.py` | 冻结并校验 Dify 模型绑定（§4.4），不改任务表结构 |
| `platform/model.py` | 第二阶段给 C2 加 Dify 分支，仍返回 dict，仍抛原 `ModelFailure`，不迁移旧业务逻辑 |
| `tools/sop_coverage/config.py`、`judge.py` | 第二阶段读取集中配置中的后端字段，复用 `DifyWorkflowClient`；保持 `complete(...) -> Completion` 和阶段、预算、校验逻辑 |
| `evals/sop_review/v08_eval.py`、`v08_final_replay.py`、`compare.py` | 选择对应后端；批准目的地校验扩展到 Dify，不删除原校验 |
| **条件新增** `platform/dify_embeddings.py`、修改 `app/qa_worker.py` | 仅在启用向量检索且独立 Embedding workflow 验收后增加，见 §4.7 |
| `tests/test_dify_model.py`、相关现有测试、`tests/test_dify_embeddings.py` | MockTransport、冻结配置、旧后端回归；Embedding 测试只随该阶段增加 |

上表省略共同前缀 `src/preflight_ai/`；`tools/`、`evals/`、`tests/` 为仓库根目录。这里只定义将来修改范围，本轮没有修改这些文件。

### 4.3 文本调用契约

**请求**：API base 明确以 `/v1` 结尾；运行时优先固定发布版本 `/workflows/{DIFY_WORKFLOW_ID}/run`，人工合成验收可用 `/workflows/run` 获取本次 `data.workflow_id` 后冻结配置。`user` 用固定技术身份 `preflight-ai-test`，不是会议 ID、人员姓名或问题原文。

```json
{
  "inputs": {
    "system_prompt": "请返回 JSON。此处由原系统提示词与本次 schema 拼成",
    "user_content": "{\"sample\":\"合成\"}",
    "output_tokens": 512
  },
  "response_mode": "blocking",
  "user": "preflight-ai-test"
}
```

`system_prompt`/`user_content` 复用 `StructuredModel.messages(..., method='json_mode')` 的内容构建方式：原提示词后追加本次 `schema.model_json_schema()`，用户载荷通过现有 `encoded(payload)` 序列化。保留 system/user 两个不同角色，不把业务原文提升为系统提示词。默认不用聊天记忆，不把已结束任务的内容混入后一次请求。

**成功响应的最小契约**（平台还会返回其他元数据）：

```json
{
  "task_id": "synthetic-task",
  "workflow_run_id": "synthetic-run",
  "data": {
    "workflow_id": "synthetic-published-version",
    "status": "succeeded",
    "outputs": {
      "text": "{\"items\":[{\"status\":\"ok\",\"quote\":\"合成\"}]}",
      "finish_reason": "stop",
      "usage": {"prompt_tokens": 100, "completion_tokens": 20, "total_tokens": 120},
      "contract_version": "nanhang-model-v1",
      "profile_id": "nanhang-json-test-v1"
    }
  }
}
```

校验顺序固定：HTTP → JSON 外壳及 `status` → workflow/profile/契约版本 → `finish_reason` → `text` → Pydantic。即使正文恰好能解析，只要 `finish_reason='length'`，也先报 `MODEL_OUTPUT_LIMIT`；只接受验收过的正常终止值（本草稿为 `stop`）。缺失/空 finish_reason 不是正常结束，不能伪造 `stop`。

- C1 不向业务暴露新的 envelope；返回值仍是 schema 实例。保持严格 schema、额外字段禁止等原约束；不通过正则捞第一个 `{...}`、补括号或静默丢掉非法字段来“修复”。
- usage 仅用于观测和 C4 的统计。现有 `reserve_call` 的累计预算是保守输入估算，不用提供商 usage 倒扣预算或声称两者等价；节点 usage 与工作流 total_tokens 不重复相加。C4 需要的三项计数必须存在且为非负整数，缺失不能当 0 报告成本。
- `key` 仍为我方 memo/调用标识，不被假设为 Dify 幂等键。只记录非敏感的 task/run ID、错误码、耗时、字节数和 token 计数；不输出原始 `data.error` 或 HTTP 响应体，避免异常里回显业务内容。
- 输出上限逐次传入，probe 为 512，业务为冻结的 `limits.output`。模型插件不支持这个参数名或范围时立即失败，不能用一套固定 64,000 配置冒充所有调用的动态限制。

### 4.4 配置、发布版本与冻结

新增键均由 `Settings` 统一读取，名字与 OpenAI 凭据分开：

| 环境变量 | 计划默认 / 要求 | 用途 |
|---|---|---|
| `MODEL_BACKEND` | `openai`；可选 `dify_workflow` | 显式后端选择，旧部署无新增配置时不变 |
| `DIFY_BASE_URL` | 空；Dify 模式必填 | Service API base（含 `/v1`），不是管理后台 URL |
| `DIFY_API_KEY` | 空；Dify 模式必填，`SecretStr` | 专用应用 API Key，不是 Dify 管理员登录凭证 |
| `DIFY_WORKFLOW_ID` | 空；正式 worker 的 Dify 模式必填 | 已验收发布版本 ID，不是 run ID 或 task ID |
| `DIFY_PROFILE_ID` | 空；Dify 模式必填 | 与 DSL 普通环境变量 `gateway_profile_id` 一致的配置版本标识 |
| `DIFY_CA_FILE` | 空；有内部 CA 时填写 | TLS 根证书文件；不使用 `verify=False` |
| `DIFY_USER` | `preflight-ai-test` | 固定技术身份；各环境独立，不带业务个人信息 |

现有 `MODEL_NAME` 保留为模型的可读名称；`MODEL_TIMEOUT_SECONDS`、`V07_MODEL_*` 预算不改名。Dify 模式不读取 `MODEL_API_KEY` 作为平台 key，也不把 `MODEL_BASE_URL` 当平台地址。Dify 模式下显式配置了 OpenAI 特有的 UDS、thinking 或 json_schema/function_calling 时先拒绝不兼容配置，不悄悄忽略。思考开关如有需要，在平台已发布配置里设置并记入 profile，不能从正文中猜。

冻结策略：在现有 JSON plan 里附加一个不含凭据的 `model_binding`，包含 backend、规范化 API base、workflow_id、profile_id、contract_version；任务执行前和接收结果时检查一致。旧 plan 不含此字段时仅按原 OpenAI 语义继续；不能把已认领的旧任务直接换成 Dify 跑。新增字段使用现有 JSON 存储，不引入数据库迁移。切换前先结清任务；凭据轮换不改变模型绑定，换模型、提示模板或关键参数必须新发版本并换 profile。

固定版本接口在基准版本的自部署路径可用：`WorkflowRunByIdApi.post:495-498` 的套餐检查只在 `DEPLOYMENT_EDITION=CLOUD` 且 Sandbox 套餐时触发，**不据 Cloud 限制推断用户自部署实例需要付费**。如果实际旧版本没有该接口，则另建不再覆盖发布的专用应用、冻结验收得到的 workflow_id，调用 `/workflows/run` 并检查返回 ID；版本不一致拒绝结果，不自动接受 latest。该兼容路径只能降低误用风险，不能保证平台管理员无法改动配置。

客户端只访问配置中批准的固定 base，不接收 payload 指定端点；拒绝 URL userinfo、携带凭据的查询参数和跨主机跳转。内网 HTTP 部署可显式使用，但须按明文传递应用 key 的事实评估；HTTPS 校验使用系统或指定 CA。Dify 内网客户端默认 `trust_env=False`、不跟随重定向，避免应用 key/业务数据被外网代理或重定向带走；OpenAI 后端原有代理行为不变。

### 4.5 错误映射、重试和超时

| Dify / httpx 结果 | 对外错误码 | 处理 |
|---|---|---|
| 缺必需配置、保留的模板标记、配置互斥失败 | `MODEL_NOT_CONFIGURED` | 运行前拒绝；诊断只写字段名，不写值 |
| workflow_id/profile/契约版本不符 | `MODEL_CONFIGURATION_CHANGED` | 拒绝使用结果；任务层沿用现有配置变化处理，不在调用内自动切模型 |
| 网络超时 | `TransportError('MODEL_TIMEOUT')` | 仅 SOP 外层按原策略重试；QA 原本不重试，继续不重试 |
| 连接错误、HTTP 408/429/5xx | `TransportError('MODEL_UNAVAILABLE')` | 不在 Dify 客户端另套重试 |
| HTTP 401/403/404、提供商未初始化/配额等配置错误 | `MODEL_REQUEST_REJECTED` | 不当作 JSON 问题拆分输入，不自动换 key/模型 |
| 明确的输入契约/不支持参数错误（如 400 `invalid_param`、415、422） | `MODEL_STRUCTURE_UNSUPPORTED` | 修配置或契约，保留 OpenAI 同名错误码 |
| HTTP 200，`data.status=failed/stopped/partial-succeeded/paused`，没有可靠的机器可读原因 | `MODEL_REQUEST_REJECTED` | 失败封闭；记录 run ID 供平台侧查，不靠中英文错误文本猜是否限流 |
| HTTP 200，但缺外壳或输出字段，finish_reason 缺失/未知 | `MODEL_STRUCTURE_UNSUPPORTED` | 协议不兼容，不将其伪装成模型 JSON 失败反复修复 |
| `finish_reason=length` | `MODEL_OUTPUT_LIMIT(retryable=True)` | 保留原业务的拆分、重问或降级路径 |
| 正常终止，但正文非 JSON、空正文、schema 验证失败 | `MODEL_INVALID_OUTPUT(retryable=True)` | 保留原业务修复与引用校验，不把未经验证结果写 memo |
| 明确的拒绝/内容过滤终止 | `MODEL_REQUEST_REJECTED` | 不尝试通过提示词修复绕过平台限制 |

**有意保留的能力缺口**：blocking 的 `data.error` 通常只有文本，无法可靠还原模型节点的超时/429。因此暂不承诺每个节点级临时失败都能得到与直连完全相同的重试行为。若合成故障测试显示这是关键可用性问题，再增加已验证的机器码输出或 SSE 事件适配；不预先写一套脆弱的错误字符串匹配规则。

重试只归现有外层：附件关闭 Dify 节点 retry，客户端不重试，平台模型插件是否另有重试要核对。每次外层重试继续占用原预算与并发约束；QA 的失败策略不变。`httpx.Timeout` 是分阶段/网络空闲超时，不是严格墙钟截止；调用前传入剩余预算、调用后检查任务截止并拒绝迟到结果，不能声称断开连接等于取消平台执行。

第一版 blocking 的超时重复执行风险明示保留。若上线前要求严格取消/节约重复计费，则把 SSE 收集适配提升为上线前置项：忽略 ping、收集最终 outputs、EOF 前必须有 workflow_finished；取得 task_id 后用同一个 user 尽力 stop，并将停止失败记录为未知结局。即便 stop 成功，也不承诺底层模型一定没有消耗；恢复查询同一 run 的能力须按实际版本验收，不在失败后无界轮询。

### 4.6 C2 与 C4 的兼容范围

- **C2 旧 ChatModel**：Dify 分支调用同一个薄工作流，系统提示词后附“只返回 JSON 对象”；输出 `json.loads` 为 dict 后交现有业务校验，异常仍映射成旧 `ModelFailure`。未部署不是删掉或漏掉它的理由；旧后端单测仍跑。
- **C4 单轮**：system/user 原样放入两个输入，返回 `Completion(text, usage)`，每阶段 max_tokens 仍逐次传入。
- **C4 多轮纠错**：本附件只有静态两个消息角色，不能原生承接任意长的 assistant/user 消息数组。第一版把原 system 保留为 system，其余消息按原顺序序列化为含 `role`/`content` 的 JSON 数组放进 user，并在 system 里说明“这是已有对话记录，按最后一次纠错要求返回本轮 JSON”。**这不是原生多轮的语义等价替换**；必须单独比较五阶段成功率、纠错成功率、引文准确性、usage 与成本，合格后才能启用 C4 Dify 后端。
- 如果 C4 转录式历史效果不达标，就暂停该工具的迁移，要求平台提供保留消息角色的专用 workflow/工具契约；不伪报已覆盖，也不通过修改校验器把错误输出判为成功。这个条件不阻塞部署中的 C1 验证，但会阻塞“全项目所有调用已切换”的验收。
- 所有评测增加 Dify base + 发布版本 + profile 的批准校验；保留 DeepSeek 直连基线的目的地白名单，不简单删除 `approved_model_client` 的路径限制。MockTransport 离线测试不代表获得真实数据目的地授权。

### 4.7 C3 Embedding 的独立契约

Dify 的公开应用 Service API 不能直接当 OpenAI `/embeddings` 使用；知识库内部用向量模型，不意味着对外提供批量向量生成接口。本附件只覆盖文本生成，**不把 Embedding 变成“让 LLM 写一串浮点数”**。

- 若 `QA_EMBEDDING_NAME` 为空，按现有配置继续词法检索；这不是迁移时临时降级。若已有向量模型配置，不得静默清空或自动改为词法检索。
- 若启用了向量检索且必须全量经平台，另建独立 Embedding workflow：平台内的已配置嵌入工具，或 HTTP Request 节点调用平台维护的获准嵌入服务；地址与凭据由平台配置，算法端只持有该 workflow 的应用 key。不得要求算法客户端直连生产底层模型端点。
- 输入为 `texts_json`（JSON 字符串数组，保持顺序）、用途 `document/query`；输出为 `vectors_json`、`dimension`、`model_profile_id`、`contract_version='nanhang-embedding-v1'`。我方适配器实现 `embed_documents(list[str])`、`embed_query(str)`，保持现有文档 32 块一批的行为。
- 校验向量数量与输入数一致、每行维度一致、元素为有限数值、模型 profile 与索引绑定一致；查询和入库必须同一向量空间，换模型/profile 必须重建索引，不能复用旧向量。输出长度/数组上限也须单独验收，避免代码节点默认 30 项限制破坏 32 块批次。
- 嵌入模型、维度、平台节点、实际返回格式现在未知，不能诚实地提前给出可运行的通用 Embedding DSL。本项在其契约与合成测试通过前，不纳入“全部迁移成功”。这属于第二阶段明确的交付门槛，而不是省略 C3。

### 4.8 非 Dify 内网平台如何接入

不假设“类似 Dify”就兼容其 URL、key、DSL 或 SSE 事件。迁移边界固定在内部 `prompt + payload + schema → 已校验对象` 接口；平台侧只需暴露已发布且获准调用的应用，并给出调用契约。

| 平台具备的能力 | 适配方式 | 必须验证的差异 |
|---|---|---|
| 无会话 Workflow API，可输入提示词/载荷并返回正文与结束原因 | 复用本方案内部接口，增加该平台传输实现 | 发布版本、鉴权、长输入、动态 output_tokens、错误结构 |
| 只有 Chatflow/对话应用 | 每次独立新调用，不沿用 conversation_id；映射 query/inputs | 默认记忆是否真的关闭，是否能返回结束原因，是否有额外提示词污染 |
| 只有 Agent 应用 | 请求平台团队发布固定单模型、无自主工具的专用应用；若只能 SSE，由适配器收齐最终结果 | 工具循环、多次模型计费、最终 JSON 与 finish_reason；无法保证时不承诺无损替换 |
| 不输出 finish_reason 或不支持所需输出上限 | 明确列为能力缺口，要求扩展应用输出或使用已验收的固定配置 | 不伪造结束原因，不忽略输出上限，不取消客户端校验 |
| 需要 Embedding | 按 §4.7 单独提供批量向量契约 | 维度、顺序、向量空间及索引迁移 |

生产平台的公开/内部正式文档与获准应用是后续适配依据；目前不虚构平台名称或接口，也不因自部署就假定这些兼容性问题不存在。

## 5. Dify workflow 设计与 DSL 草稿说明

附件：[2026-12-01-dify-model-gateway.workflow.yml](2026-12-01-dify-model-gateway.workflow.yml)。**这是导入配置草稿，不是已在用户实例验证的发布包。** provider、model、profile_id 三处是明确的部署选择标记，没有真实模型默认地址，不会自动调用任何模型。

### 5.1 三个节点和五个输出

| 节点 | 配置 |
|---|---|
| 开始 `1810000000000` | 必填 paragraph `system_prompt`、`user_content`，不写 `max_length`；必填 number `output_tokens` |
| LLM `1810000000001` | system/user 分别引用上述文本；temperature=0；`max_tokens` 引用 output_tokens；reasoning_format=separated；原生结构化开关关闭；无 memory/context/vision；retry_enabled=false |
| 结束 `1810000000002` | 引用 LLM 的 text、finish_reason、usage，以及普通环境变量中的 contract_version、profile_id |

没有 RAG、Agent 工具、循环、代码、HTTP 回调、业务规则或业务数据节点。没有为了得到一个静态版本号再加一次模型调用；环境变量是公开配置，不放凭据。平台已有的强制鉴权、模型准入和审计策略不因本模板而改变。

### 5.2 审批后的导入与发布步骤

1. 在用户自己的 Dify 工作区记录实际版本，导入附件。若导入是 PENDING/警告，先核对具体差异；不要只改 `version` 字符串跳过迁移。
2. 在 LLM 节点选择实例中**已配置且获准使用**的提供商和模型。`dependencies: []` 表示没有打包安装插件，也没有供应商凭据；选择模型后由本实例导出它的真实依赖元数据。
3. 把普通环境变量 `gateway_profile_id` 改为明确的配置版本，如 `nanhang-json-test-v1`。保留 `gateway_contract_version=nanhang-model-v1`，并确认 End 引用的仍是环境变量，不是调用方可任意回显的输入。
4. 检查开始节点的两段文本没有被编辑器补成很小的 max_length；检查 LLM 的 `max_tokens` 仍是变量引用，具体插件把它当输出上限而非字符串原样发送。若所选插件字段名不同，按插件实际 schema 调整并重新导出。
5. 用 §6 的合成样本验证两种输出上限、正文与思考分离、finish_reason、动态 schema、长中文输入和失败路径；不要以画布单步显示成功替代 Service API 整体调用。
6. 发布成专用 Workflow，签发该应用的 API Key；key 只放受限环境变量/部署环境文件，不写进本文、DSL、命令行字面量或聊天。通过一次获准的合成调用取得 workflow_id，与 app ID/run ID/task ID 分开记录。
7. 重新导出实际可运行的 DSL，记录 Dify/插件/模型版本、DSL SHA-256、公开 profile 和发布 workflow_id；检查导出内容不含凭据。客户端再配置同一组标识，运行合成 `--probe-model`。
8. 只有 §6 对应门槛通过后才安排本地集成；本方案的通过不自动授权替换 18117 或生产配置。

### 5.3 当前能验证和不能验证的范围

方案阶段仅做 YAML 安全解析、图结构、变量/选择器、模板引用、重试开关及无代码节点等静态检查。用户批准实施后，已在本机 Dify 1.20.0 导入、发布并用真实模型完成合成检查，具体结果和边界见[实施记录](../tasks/dify-model-gateway-implementation.md)。**YAML 解析通过 ≠ Dify 导入通过 ≠ 真实模型业务质量通过 ≠ 生产验收。**

附件的两个模型选择标记和 profile 标记必须人工替换，不能把保留标记当可用配置。用户实例若不是基准版本，动态参数、reasoning_format、环境变量输出及 finish_reason 都要以实际导入和运行结果为准。

## 6. 实施与验证计划

> **执行门禁：** 用户 2026-12-01 批准按本节分阶段实施，并将导入附件、提供测试 Dify 接口做真实调用。实施用 `subagent-driven-development`，每项先写失败测试、确认红灯，再补最小实现并回归。agent 分支上的本地提交随任务进行；推送、部署、环境切换和向模型发送真实业务数据仍须另行确认。

### 6.1 分阶段交付

| 阶段 | 交付与修改范围 | 完成门槛 |
|---|---|---|
| A：当前审批稿 | 本文、YAML、工作索引 | 调用点完整、源码结论有出处、静态检查通过；无业务代码改动 |
| B：文本客户端 | §4.2 工厂、Dify 客户端、Settings、C1 的两个 worker、plan 冻结、相应测试 | §6.2 离线测试及现有回归通过；C1 四类业务不用改提示词或业务契约即可选择后端 |
| C：测试 Dify 联调 | 用户导入、选模型、发布；获准后跑合成探测和长输入 | §6.3 全通过；真实导出 DSL 替换草稿选择标记并记录版本，不提交 key |
| D：项目剩余调用 | C2、C4、评测目的地批准检查；启用向量时增加 C3 的独立 workflow/适配器 | 旧路径回归；C4 五阶段和纠错质量门槛；C3 向量空间/索引门槛 |
| E：业务质量与切换 | 获准样本的全 any 评测、人工核验；然后单独安排环境切换 | §6.4 通过并获发布批准；不是本次方案审批的隐含步骤 |

实施起点仍为本 agent 分支。开始 B 前先核对 `dev` 新提交和本分支的代码差异；本稿盘点基线是 `8db0996`，后续变更不得靠旧行号猜。每阶段可单独交付，但只有 D 和 E 也通过，才称“全部模型调用改走平台”。

**执行安排**（2026-12-01 批准）：

| 顺序 | 分支 | 负责范围 | 不碰 |
|---|---|---|---|
| 1 | `agent/dify-model-gateway` | 共享核心：Settings、`platform/dify_model.py`、`create_structured_model` 与 `model_binding`、`tests/test_dify_model.py` | worker、模块、工具、评测 |
| 2a | `agent/dify-sop`（从 1 的提交拉出） | `v07_worker` 改用工厂，SOP plan 冻结 `model_binding`，SOP、终审、纪要经 Dify 的离线测试 | 共享核心文件 |
| 2b | `agent/dify-qa` | `qa_worker` 改用工厂，QA 不重试、首调探测不变的测试；Embedding 按 18117 实际配置决定是否需要 | 共享核心文件 |
| 2c | `agent/dify-tools` | C2、C4、评测目的地校验 | 共享核心文件 |
| 3 | `agent/dify-model-gateway` | 合并 2a–2c、全量回归、运行手册与 `.env.example`、用户测试 Dify 的合成验收 | — |

2a–2c 在 1 通过评审和全量回归后并行；需要改共享核心时先报回主会话，由主会话统一改。

### 6.2 离线测试与实现步骤（B / D）

**任务 B1：定义 Settings、传输契约与红灯测试。**

- [ ] 在 `config.py` 加 §4.4 的集中配置；保持默认后端为 openai。只在选择 Dify 时验证它的必填项，不能导致未配置 Dify 的旧部署启动失败。
- [ ] 新增 `tests/test_dify_model.py`，先覆盖下列 MockTransport 用例；第一次运行应因 `DifyWorkflowClient` 尚不存在而失败，不接真实端点。
- [ ] `DifyWorkflowClient(settings, *, http_client=None)` 提供 `run(system_prompt, user_content, *, timeout, output_tokens)` 与 `close()`；成功返回的最小结果字段为 `text: str`、`finish_reason: str`、`usage: dict`、`workflow_id: str`、`workflow_run_id: str`、`task_id: str`。这些是本方案新定义的内部字段，不是现存 API。

第一组可直接落入测试文件的用例（所有标识、key 和 example.test 地址均为合成值）：

```python
import json

import httpx
import pytest

from preflight_ai.platform.config import Settings
from preflight_ai.platform.dify_model import DifyWorkflowClient
from preflight_ai.platform.sop_v07_model import ExecutionError


VERSION = '49c78d56-1b10-4b6b-994a-bfe3629499a7'


def configured():
    return Settings(
        _env_file=None, model_backend='dify_workflow', model_name='synthetic-model',
        dify_base_url='https://dify.example.test/v1', dify_api_key='synthetic',
        dify_workflow_id=VERSION, dify_profile_id='synthetic-profile-v1',
    )


def envelope(reason='stop'):
    return {
        'task_id': 'synthetic-task', 'workflow_run_id': 'synthetic-run',
        'data': {
            'workflow_id': VERSION, 'status': 'succeeded',
            'outputs': {
                'text': '{"items":[{"status":"ok","quote":"合成"}]}',
                'finish_reason': reason,
                'usage': {'prompt_tokens': 10, 'completion_tokens': 5, 'total_tokens': 15},
                'contract_version': 'nanhang-model-v1', 'profile_id': 'synthetic-profile-v1',
            },
        },
    }


def test_workflow_transport_preserves_utf8_and_per_call_output_cap():
    sent = []

    def handler(request):
        assert str(request.url) == f'https://dify.example.test/v1/workflows/{VERSION}/run'
        assert request.method == 'POST'
        sent.append(json.loads(request.content))
        return httpx.Response(200, json=envelope())

    client = DifyWorkflowClient(configured(), http_client=httpx.Client(
        transport=httpx.MockTransport(handler), trust_env=False,
    ))
    try:
        for cap in (512, 1024):
            result = client.run('仅返回 JSON', '{"sample":"合成"}', timeout=3, output_tokens=cap)
            assert result.finish_reason == 'stop'
            assert result.workflow_id == VERSION
            assert result.usage['total_tokens'] == 15
    finally:
        client.close()
    assert [x['inputs']['output_tokens'] for x in sent] == [512, 1024]
    assert all(x['inputs']['user_content'] == '{"sample":"合成"}' for x in sent)
    assert all(x['response_mode'] == 'blocking' for x in sent)


@pytest.mark.parametrize(('status', 'body', 'code'), [
    (401, {'code': 'unauthorized'}, 'MODEL_REQUEST_REJECTED'),
    (429, {'code': 'too_many_requests'}, 'MODEL_UNAVAILABLE'),
    (503, {'code': 'internal_server_error'}, 'MODEL_UNAVAILABLE'),
    (400, {'code': 'invalid_param'}, 'MODEL_STRUCTURE_UNSUPPORTED'),
    (200, {'data': {'status': 'failed', 'error': 'synthetic'}}, 'MODEL_REQUEST_REJECTED'),
    (200, envelope('length'), 'MODEL_OUTPUT_LIMIT'),
])
def test_workflow_failures_are_mapped_without_inner_retry(status, body, code):
    attempts = []

    def handler(request):
        attempts.append(request)
        return httpx.Response(status, json=body)

    client = DifyWorkflowClient(configured(), http_client=httpx.Client(
        transport=httpx.MockTransport(handler), trust_env=False,
    ))
    try:
        with pytest.raises(ExecutionError) as caught:
            client.run('仅返回 JSON', '{}', timeout=3, output_tokens=512)
        assert caught.value.code == code
        assert len(attempts) == 1
    finally:
        client.close()
```

还必须增加以下具名用例，不能只测正常 200：

| 测试组 / 建议函数名 | 具体断言 |
|---|---|
| `test_dify_configuration_is_backend_specific` | 默认 openai 不要求 Dify 字段；Dify 缺字段/保留标记、UDS 或不兼容结构模式在请求前拒绝；日志不含 key |
| `test_probe_checks_info_parameters_and_synthetic_result` | 只允许配置中的 GET info/parameters 与固定 POST 运行路径；mode/变量类型错误时不调用模型；合成 probe 输出上限 512，成功只缓存一次 |
| `test_structured_output_validates_the_call_schema` | 同一客户端交替使用两份不同 schema（含动态 Literal/anyOf、extra=forbid）；错误字段、枚举、类型和多余字段均拒绝；合法结果返回对应模型实例 |
| `test_length_wins_even_when_text_is_valid_json` | JSON 可解析但 finish_reason=length，仍是可重试 OUTPUT_LIMIT；缺失/未知 finish_reason 不冒充 stop |
| `test_wrong_profile_or_workflow_is_rejected` | contract/profile/workflow 任一不一致拒绝；既不缓存结果，也不尝试供应商直连 |
| `test_transport_errors_preserve_error_categories` | ConnectError、ReadTimeout、408、500、401/403/404、未知 400、200 failed/paused/partial-succeeded 分别符合 §4.5；原始 error 文本不进入日志 |
| `test_large_chinese_inputs_are_not_truncated` | 250000 和接近冻结预算的 UTF-8 合成正文完整传输；`fit_input` 超预算时原 `TaskRuntime` 在发送前拒绝，调用预算不重复消耗 |
| `test_model_binding_is_frozen_across_recovery` | JSON plan 新字段冻结、租约恢复不换平台配置；同 MODEL_NAME 但改 base/workflow/profile 也拒绝；旧 OpenAI plan 可续跑 |
| `test_dify_adaptation_keeps_runtime_and_qa_policies` | SOP 仍由外层预算、槽、memo 和 TransportError 重试；失败对象不 memo；QA 不新增重试、不改变 SSE 业务输出 |
| `test_legacy_chat_model_can_select_dify` | C2 仍返回 dict/抛 ModelFailure；旧接口和原 OpenAI 测试不变 |
| `test_coverage_dify_preserves_turn_order_and_usage` | C4 system 与带 role 的历史顺序不丢失；512/16384 等不同上限、五阶段、纠错轮、三项 usage；缺 usage 不伪造 0 |
| `test_eval_destination_guard_is_backend_specific` | 新后端只允许已批准 GET/POST 精确路径；重定向、payload 指定地址、非批准发布版本拒绝；OpenAI 白名单仍有效 |

**任务 B2：实现最小传输与结构化适配（红→绿）。**

- [ ] 只在 `platform/dify_model.py` 实现固定端点构建、Bearer、httpx 超时、§4.5 的确定性错误表、`WorkflowCompletion` 与 `close()`；无内层 retry、无自动后端降级。先跑传输测试，确认错误计数为一次。
- [ ] 同文件实现 `DifyStructuredModel`：复用 `StructuredModel.messages(..., 'json_mode')` 生成两段文本，调用 run，使用 `schema.model_validate_json(result.text)` 返回 schema；解析/验证异常映射成原 `MODEL_INVALID_OUTPUT`。`probe` 先预检，再用现有 `ProbeResult` 的合成内容跑一次，不做 OpenAI 三模式探测。
- [ ] 在 `sop_v07_model.py` 增加工厂，把 C1 的两个 worker 构造点换为工厂；原 `StructuredModel` 的实现和测试保留。
- [ ] 在队列 plan 和 worker 增加 §4.4 的 model_binding 冻结/核对，先验证旧 JSON plan 的兼容行为，再验证恢复中配置改变被阻止。
- [ ] 运行：`uv run --locked pytest -q tests/test_dify_model.py tests/test_sop_v07_model.py tests/test_sop_v08_final_evidence.py`。期望所选测试全部通过；具体数量以实施时输出记录，不预报通过数量。

**任务 D1：关闭剩余调用点缺口（红→绿）。**

- [ ] C2 在 `platform/model.py` 的 Dify 分支复用上述 transport；不要复制另一份鉴权和响应解析。原 OpenAI 分支不变，`ModelFailure` 出口不变。
- [ ] C4 的 `ModelConfig` 从集中 Settings 读取新增平台字段，但保留原工具超时 120 秒、max_tokens 16384、并发 5 等独立默认，不因接入 Settings 变成 worker 的 45 秒。`HttpChatClient.complete` 的 Dify 分支复用 transport 并按 §4.6 序列化历史，已有格式/证据校验仍执行。
- [ ] 扩展评测的精确目的地校验与工厂选择；Dify 目的地授权独立于原 DeepSeek 授权。禁止为了预检方便放开整个 host 上的任意路径。
- [ ] 启用了向量检索时，先给独立 Embedding workflow 写契约测试：0/1/32 条输入、32 个输出、长度/维度错、NaN/Infinity、查询/文档 profile 不同；再实现两个 embed 方法。模型变更的重建索引流程须先在测试库验证，不覆盖旧索引后才检查。
- [ ] 运行：`uv run --locked pytest -q tests/test_rounds.py tests/test_sessions.py tests/test_sop_coverage_judge.py tests/test_sop_v08_eval.py`；Embedding 对应文件只在完成其阶段后加入，不对尚未创建的测试报“跳过即通过”。

**全量离线回归（B / D 收尾）：**

```bash
uv sync --locked
uv run --locked pytest -q -rs
node --test tools/qa_workbench/*.test.mjs
git diff --check
```

PostgreSQL 与打补丁的 DocReader 相关用例按已有测试环境提供配置后补跑，分别记录 passed/skipped/failed；不能沿用上一轮发布的测试数字。对外接口无变化仍要保留 SOP/QA 契约测试。

### 6.3 用户测试 Dify 的合成验收（C）

以下每项经用户批准后运行，记录实例版本、profile、workflow_id、运行 ID、输入字节数、输出上限、耗时、usage、结论，不记录密钥或业务原文：

| 项 | 通过标准 |
|---|---|
| 导入/导出往返 | 三个节点、两条边和五个输出保留；provider 依赖由实际实例导出；未改动关键 selector；没有意外代码/工具/记忆节点 |
| 无模型预检 | info 的 mode=workflow；parameters 中三变量名称、类型及必填属性正确；错误 key 和关闭 API 的行为可识别 |
| 合成 probe | ProbeResult 通过、finish_reason=stop、正文无思考标签；本轮输出 cap=512；只验证一次结构协议，不发真实原文 |
| 参数逐次生效 | 分别传 512、1024；从平台/插件可观察的脱敏参数元数据核对实际整数上限；必要时用受控小上限诱发 length；不能以普通短回答证明 cap 生效 |
| 动态 schema | 连续调用两种不同 schema，其中一种含本项目终审动态枚举/anyOf；都返回可验证对象；不存在被平台静态 schema 固化的情况 |
| 长输入 | 合成中文 250000 字节及接近当前 500000 预算；从首尾哨兵/校验和核对未截断；另对超过我方预算的请求确认根本未发出 |
| 截断 | 刻意限制输出以得到 length；客户端报告 OUTPUT_LIMIT，业务按原路径处理，不能把不完整结果写 memo |
| 失败/并发 | 错误变量、401/403、应用关闭、模型未配置、模拟限流、节点失败、慢响应和断连均能按 §4.5 观察；SOP 至少按全局 6 槽的现有上限做受控并发，不无限压测 |
| 超时未知结局 | 核对客户端超时后平台是否仍执行/计费，明确 blocking 是否可接受；若不可接受，先补 SSE 收集/stop 与绝对截止测试再上线 |
| 配置冻结 | 发布新版本或改变 profile 后旧绑定被拒绝；同一 key 的轮换不改变模型身份；没有自动切到 latest 或直连 |
| 数据管理 | 合成输入在运行日志/文件存储的实际保存位置、权限及清理范围可确认；真实数据仍未发出 |

### 6.4 获准样本质量验收与切换（E）

1. SOP/纪要固定用 `docs/静态SOP.json` 的 **13 条规则、43 个要点、全 any** 快照；不投入 all 规则专项。评测路径中的 `route='all'` 表示“主会全覆盖路径”，不是把规则改成 coverageMode=all。
2. 先跑不出网的 authored-oracle/MockTransport 流程测试，再获准运行真实模型。两类报告分开；SOP 主会全覆盖、跳过补录、存在补录三条路径，以及 `flow`/`fixed` 两种模式均覆盖，建议每组至少 3 次。
3. 能在同一获准模型上比较直连与 Dify 时，固定模型/温度/输出上限/提示词，只比较传输中间层差异；底层模型不同则分别报告“平台接入正确性”和“新模型业务质量”，不把差异都归因于 Dify。
4. 质量项：schema 成功率、逐点覆盖/遗漏、增量撤销、终审纠错与候选处置、引文逐字准确性、纪要依据与遗漏保留、QA 无依据回答、C4 纠错、多轮成本、p50/p95 延迟和任务截止率。建议硬门槛：契约用例全部通过、人工检查中不得出现伪造引文/遗漏校验绕过，其他业务指标不劣于同条件已批准基线；本轮没有实测数值。
5. 切换先在独立本地服务验证，再单独批准测试环境切换。先停止新任务、结清在途/租约、备份当前环境文件，再更新后端绑定和重启对应 worker；原 API、sender、数据库和 outbox 不为此重建。验证失败时停新任务，恢复原后端配置，不能让同一已冻结任务混用两个后端。
6. 正式文档更新 `docs/modules/sop_review/demo-runbook.md`、`docs/modules/qa/runbook.md`、`.env.example`（只变量名/空值）、凭证台账（只用途/位置）、任务记录与工作索引；真实 API Key 只进入受限部署环境。提交、推送、晋级和发布仍须按用户当次指令执行。

**非目标**：不顺带恢复尚未启动的业务测试服务、不处理此前业务回调 400、不重启 18128/18129；用户已把这些业务后端联调事项暂缓。

## 7. 风险

| 风险 | 影响 | 控制与停线条件 |
|---|---|---|
| 实例旧于调研版本、插件不一致 | DSL 能导入但动态 max_tokens/finish_reason 不工作 | 实际导入、两档参数与截断验收；能力缺失时不伪造兼容 |
| 提示词 JSON 不等于供应商强制 JSON 模式 | 解析失败、修复次数/延迟增加 | Pydantic 与业务引用校验不放松；同条件基线评测，不达标就不切换 |
| 200 failed 只有自然语言错误 | 节点级暂态错误可能失去原有自动重试 | 保守映射，不猜错误字符串；必要时增加可验证机器码/SSE，明确作为上线前置 |
| timeout 后平台仍在跑 | 重试重复生成和计费，平台实际并发可能大于我方槽数 | 关闭多层重试；验收未知结局；需要取消时先做 SSE/stop，不声称 exactly-once |
| 同名模型/应用被重新发布 | 恢复任务混用不同模型、缓存污染 | 冻结 backend/base/workflow/profile，校验响应；不自动跟 latest |
| 长输入/大输出被某层截断 | 引文不全、JSON 缺尾、误判覆盖 | 字节预算、首尾哨兵、真实 API 长输入测试、finish_reason 必需；不依赖界面预览 |
| C4 历史转录不等价于原生多轮 | 离线纠错质量下降 | 单独量化纠错与证据质量，不合格就暂停该工具迁移 |
| Embedding 未提供独立应用或向量空间变化 | 全量迁移不完整、查询与文档向量不匹配 | 不静默禁用已配置向量；独立契约/维度校验、版本化索引与重建 |
| 自部署日志/存储新增原文副本 | 访问和保留范围扩大 | 合成数据先行；核对运行日志、文件、备份及 tracing 权限/清理；不把截断当删除 |
| 平台、模型插件额外提示词/重试/排队 | 语义、耗时与成本改变 | 单模型无记忆薄工作流；记录实际依赖与参数；不把本次静态检查当性能保证 |

## 8. 审批建议与实施前信息

### 8.1 本次建议批准的边界

建议按以下一组决定整体审批，不需要为技术细节逐项重新选方案：

1. **采用薄 Workflow + 客户端适配**，先 C1 文本链路，保留显式 OpenAI 配置选择；不迁移算法到平台，不做自动直连回退。
2. **逐次 Schema 放提示词，Pydantic/业务校验保留**；对不能提供原生 JSON 约束的模型，以真实格式成功率作为切换门槛。
3. **优先动态 output_tokens**（基准引擎已核实）；旧版不支持时使用单独固定探测/业务发布配置，绝不忽略该参数。
4. **第一版 blocking**，接受在合成验收中评估 timeout 未知结局；若实际超时风险不可接受，把 SSE/stop 提升为上线前必做，不带缺陷硬切。
5. **C4 多轮按单独质量门槛推进，C3 向量按独立 workflow 推进**；两者未过就不宣布全量完成，也不偷偷停用向量或删除旧工具。
6. 批准后先实现离线适配与合成测试，不自动获得真实业务样本发送、18117 切换、提交/推送或生产发布授权。

### 8.2 实施前核对清单（不是现在要求提供密钥）

| 信息 | 取得方式 / 推荐默认 |
|---|---|
| 自部署 Dify 的实际版本、插件版本 | 由用户实例的版本/部署信息核对，不从公网最新版本推断 |
| Service API base、内部 CA、HTTP/HTTPS、入口请求体/超时限制 | 记录配置位置；HTTPS 正常验证，HTTP 明确为已批准内网入口 |
| 测试模型名称/版本、context 和输出范围、思考/JSON 参数 | 在 Dify 已有模型配置核对；不要直接沿用 500000/64000 就认为所有本地模型都支持 |
| 动态 max_tokens、finish_reason、环境变量 End 输出 | 导入和合成两档输出 cap 验收，记录真实导出 DSL |
| 专用应用 profile、已发布 workflow_id、应用 key 的签发/轮换位置 | 标识可记录，key 只在受限配置中；应用 key 不等于供应商 key |
| 当前 QA 是否实际启用了 Embedding | 查配置是否启用，不打印值；若启用，再确认嵌入模型、维度和独立应用 |
| 运行日志、文件原文、tracing 与备份保留策略 | 平台管理员确认实际开关与清理覆盖范围，不只看“30 天”字段 |
| 生产内网平台的正式接口和可发布能力 | 后续平台适配前取得官方契约；不阻塞本次 Dify 离线实现与合成验证 |

这些未知项已纳入验收，不用为了完成审批稿猜值；本轮没有向用户索取凭据，也没有访问用户 Dify。

## 9. 调研记录（命令、出处与本轮结果）

### 9.1 可追溯资料

1. [Dify 1.20.0 发布](https://github.com/langgenius/dify/releases/tag/1.20.0)：2026-11-18；[依赖与 graphon 固定引用](https://github.com/langgenius/dify/blob/1.20.0/api/pyproject.toml)。这是本稿行为基准，不替代实例版本。
2. [开始输入校验](https://github.com/langgenius/dify/blob/1.20.0/api/core/app/apps/base_app_generator.py)、[变量工厂](https://github.com/langgenius/dify/blob/1.20.0/api/factories/variable_factory.py)、[保留命名空间](https://github.com/langgenius/dify/blob/1.20.0/api/core/workflow/variable_prefixes.py)。
3. [Workflow Service API 与固定版本执行](https://github.com/langgenius/dify/blob/1.20.0/api/controllers/service_api/app/workflow.py)、[应用 info/parameters](https://github.com/langgenius/dify/blob/1.20.0/api/controllers/service_api/app/app.py)、[应用 key 校验](https://github.com/langgenius/dify/blob/1.20.0/api/controllers/service_api/wraps.py)。
4. [LLM 节点](https://github.com/langgenius/graphon/blob/4fa22141774dff80e90e4dfa98ea3e6fbf0421bb/src/graphon/nodes/llm/node.py)、[动态 completion 参数解析](https://github.com/langgenius/graphon/blob/4fa22141774dff80e90e4dfa98ea3e6fbf0421bb/src/graphon/nodes/llm/llm_utils.py#L592-L656)、[LLM 配置与 reasoning_format](https://github.com/langgenius/graphon/blob/4fa22141774dff80e90e4dfa98ea3e6fbf0421bb/src/graphon/nodes/llm/entities.py)、[结束节点取值](https://github.com/langgenius/graphon/blob/4fa22141774dff80e90e4dfa98ea3e6fbf0421bb/src/graphon/nodes/end/end_node.py)。
5. [配置默认值](https://github.com/langgenius/dify/blob/1.20.0/api/configs/feature/__init__.py)、[nginx 默认值](https://github.com/langgenius/dify/blob/1.20.0/docker/envs/infrastructure/nginx.defaults)、[nginx 转发](https://github.com/langgenius/dify/blob/1.20.0/docker/nginx/proxy.conf.template)、[工作流执行入口](https://github.com/langgenius/dify/blob/1.20.0/api/core/workflow/workflow_entry.py)。
6. [节点执行记录及大对象保存](https://github.com/langgenius/dify/blob/1.20.0/api/core/repositories/sqlalchemy_workflow_node_execution_repository.py#L294-L334)。
7. [DSL 版本](https://github.com/langgenius/dify/blob/1.20.0/api/constants/dsl_version.py)、[DSL 兼容规则](https://github.com/langgenius/dify/blob/1.20.0/api/services/dsl_version.py)、[官方三节点 fixture](https://github.com/langgenius/dify/blob/1.20.0/api/tests/fixtures/workflow/basic_llm_chat_workflow.yml)、[节点 retry_config 的实际字段](https://github.com/langgenius/graphon/blob/4fa22141774dff80e90e4dfa98ea3e6fbf0421bb/src/graphon/entities/base_node_data.py)。
8. [Dify SSE 官方文档](https://github.com/langgenius/dify-docs/blob/main/en/api-reference/guides/streaming.mdx)：文档 main 为参考，具体事件/恢复能力须按实例版本确认；停止任务接口也见来源 3。
9. [Coze Studio 调研快照 README](https://github.com/coze-dev/coze-studio/blob/fefb05ff27be1da939612fbf9faf5db62583b8ae/README.md)、[Community API Reference](https://github.com/coze-dev/coze-studio/wiki/6.-API-Reference)、[FastGPT 调研快照 README](https://github.com/labring/FastGPT/blob/7f26e08b5d308bb17e4bf663d20a7438a471380a/README.md)。同类平台仅确认公开说明的能力边界，没有对其 API 做运行验证。

### 9.2 本轮命令与状态

- `git status --short --branch`：确认工作树在 `agent/dify-model-gateway@8db0996`，原有未跟踪文件只有本方案草稿；没有改根工作树 dev。
- 现有调用点按 §2 的搜索词逐链核对，后续又核对 `StructuredModel(`、`MODEL_CONFIGURATION_CHANGED`、C2/C4 配置与评测目的地守卫。盘点不是仅搜索一个 OpenAI 包名。
- `gh api repos/langgenius/dify/releases/tags/1.20.0 --jq '{tag_name,published_at,html_url}'`：确认标签和发布时间。
- GitHub Contents API 对 graphon `node.py`、`llm_utils.py` 取 blob SHA，与 `git hash-object` 本地资料逐一相同；据此更正“参数只能静态”的中间结论。调用中没有执行下载的 Python 源码。
- `gh api` 读取 Dify `variable_prefixes.py`，确认 env 是保留根命名空间；读取 Coze Studio / FastGPT 官方 README 与 commit ID，供 §3.8 对照。
- 本轮当前 shell 找不到 `ctx7`（command not found，常用路径也无可执行文件）；未安装 CLI、未尝试登录，改用官方固定版本源码核对，不把工具缺失当平台能力缺失。
- 本机 `python -I` 检测到 PyYAML 6.0.3，仅用 safe_load 做附件静态检查，不更改项目依赖。
- **本轮静态检查结果在收尾时补入本节；不属于 Dify 导入或模型运行结果。**

### 9.3 本轮未执行与下一步

未改 `src/`、`tests/`、`evals/`、`tools/`、依赖或 Compose；未提交、推送、合并、SSH、部署；未访问用户 Dify 或模型；未读取/记录任何密钥值；未发送真实业务数据。未来测试命令均为实施计划，本轮没有把它们报告为通过。

下一步是用户审批 §8.1 的路线和边界，随后按 B→C→D→E 分阶段推进。业务后端暂缓事项保持不动。
