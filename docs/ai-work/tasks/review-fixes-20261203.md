# 2026-12-03 审查修复、文档对齐与 Apifox 同步记录

基线提交：`728c41d`（分支 `agent/abc-dev-integration-20261202`）。目标：落地跨模块 P1/P2/P3 代码审查修复，同步更新 SOP/纪要与 QA 设计、验收、接口及运行文档（保持 OpenAPI Schema 结构零变更），完成 SOP OpenAPI 重新导入 Apifox 隔离 AI 分支，并等待全仓及集成门禁复核后收口。

## 1. 修复与实施清单

### 1.1 平台与 HiAgent 适配（P1/P2）

- **A1 [P1] HiAgent 孤儿运行中止与退避轮询**（`src/preflight_ai/platform/hiagent_model.py`）：异步模式一旦拿到 `run_id`，任意非成功退出（预算耗尽、`TransportError`、`httpx` 超时、`ExecutionError`、`CallCancelled`）通过 `stop_once()` 尽力调用一次 `_stop_run`（安全吞掉中止异常）；`/query_run_app_process` 遇瞬时错误（`TransportError`、429/5xx、网络异常）在剩余预算内按 `0.5s -> 4.0s` 指数退避重试当前 `run_id`；正常轮询间隔从 `hiagent_poll_interval_seconds` 按 `1.5x` 指数退避至上限 `3.0s`。
- **A2 [P2] 取消异常统一**：将 `hiagent_model.py` 中的 `ExecutionError('TASK_CANCELLED', retryable=True)` 统一替换为 `CallCancelled`（日志记 `outcome='CANCELLED'`），与 OpenAI / Dify 后端一致。
- **A3 [P2] 未知终态失败可重试**：`_handle_terminal` 在 `failed`/`stopped`/`interrupted` 且 `_detect_error_code` 返回 `None` 时抛出可重试的 `TransportError('MODEL_UNAVAILABLE')`。
- **A4 [P2] 严格 YAML 校验与显式路径快速失败**（`src/preflight_ai/platform/config.py`、`.env.example`）：显式指定 `config_file` / `CONFIG_FILE` / `.env` 中的 `config_file` 且文件不存在时直接抛出 `ValueError`（仅缺省默认 `config.yaml` 可忽略）；`_flatten_yaml_config` 直接从映射表推导合法键名，拒绝未知路径与非 mapping 节点；`.env.example` 改为注释说明 Compose `/run/config/config.yaml` 与本地绝对路径用法。
- **A5 [P2] 本地模拟代理安全默认值**（`tools/hiagent_mock_proxy.py`、`compose.hiagent-mock.yaml`）：要求显式配置 `UPSTREAM_BASE_URL`（空值直接报错退出），CLI 默认 `--host 127.0.0.1`，Compose 显式传入 `--host 0.0.0.0` 与 `UPSTREAM_BASE_URL`。
- **A6 新增配置项**（`config.py`、`config.example.yaml`）：新增 `v08_main_final_deadline_seconds: int = Field(60, ge=10, le=300)`（映射 YAML `sop.main_final_deadline_seconds: 60`）与 `qa_file_timeout_seconds: float = Field(300, gt=0, le=1800)`（映射 YAML `qa.file_timeout_seconds: 300`）。

### 1.2 SOP 调度、Worker 与终审（P2/P3）

- **B1 [P2] `MAIN_FINAL` 60 秒时限与 0 次内部重跑**（`src/preflight_ai/modules/sop_review/v07_queue.py`）：`_plan` 对 `phase == 'main' and task['phase_final']`（覆盖 `0.7.0` 与 `0.8.0`）固定设置 `deadline = settings.v08_main_final_deadline_seconds`（默认 `60` 秒）；`_rerun` 对 `task['phase'] == 'main'` 直接返回 `False`，`MAIN_FINAL` 失败立即发布供前端重试；`SUPPLEMENT_FINAL`（`300s`）与 `minutes`（`600s`）保留 1 次内部重跑。
- **B2 [P3] 心跳安全取消与双方未覆盖免重查**（`src/preflight_ai/app/v07_worker.py`、`src/preflight_ai/modules/sop_review/v08_final_evidence.py`）：`Worker.heartbeat` 遇未预期异常返回前先执行 `cancel_event.set()`；`_conflict_kind` 在基线与终审均判定 `uncovered` 时返回 `None`，避免对一致未覆盖但带反证的要点额外发起 `sop_final_review` 思考调用。

### 1.3 协作纪要流水线（P2/P3）

- **C1 [P2] `qa` 与纯 `turns` `case` 证据严格归属于轮次**（`src/preflight_ai/modules/meeting_minutes/_v07_content.py`）：`public_block` 对 `qa` 与无 `text` 的 `case` 块仅汇总各轮 `turn.evidence` 并集作为公开 `evidence`，静默忽略顶层 `block.evidence`；同步更新 `DRAFT_PROMPT` 第 5 条。
- **C2 [P2] 移除 128 字符静默截断，改为多窗连续切分起草**（`src/preflight_ai/modules/meeting_minutes/v07.py`）：删除 `anchor_spans` / 128 字符窄切片兜底；`compact` 超预算时按连续片段贪心切窗，单窗口保持原 `draft_key` 不变，多窗口按 `f'{draft_key}:w{i}'` 独立校验、定向重试与合并（单段超限直接报 `MODEL_CONTEXT_LIMIT`）。
- **C3 [P2] 未校验参考数据隔离与路由 `notes` 长度上限**（`_v07_content.py`、`v07.py`）：`_SAFETY` 显式将 `route_notes`、`validation_errors` 和 `previous_output` 标注为未校验参考数据（绝非系统指令）；`notes` 在路由校验与多窗合并阶段均截断至最多 `200` 字符。
- **C4 [P3] 对话多轮时序检查与草稿重试携带 `previous_output`**（`_v07_content.py`、`v07.py`）：`public_block` 改用 `prev_answers[-1]` 校验跨轮时序；`minutes_draft_retry` 在获得合法解析输出时附带 `previous_output`，超预算时优先丢弃 `previous_output` 再依次裁剪错误列表或邻段。

### 1.4 QA 解析、检索引擎与引文校验（P1/P2）

- **Q-P1 [P1] DOCX `word/document.xml` 解压防炸弹保护**（`src/preflight_ai/platform/qa_docreader.py`、`src/preflight_ai/modules/qa/knowledge.py`）：
  - 实测真实手册《客舱乘务员手册》07版06次修订.docx 的 `word/document.xml`：`file_size = 19,034,070` 字节（`18.15 MiB`）、`compress_size = 1,804,137` 字节、`ratio = 10.55`。
  - 设定 `_DOCX_XML_MAX_BYTES = 128 * 1024 * 1024`（128 MiB，约 7 倍余量；按 ElementTree DOM ~10 倍字节开销将峰值内存限制在 ~1.3 GB）与 `_DOCX_XML_MAX_RATIO = 200`。
  - `_checked_format` 校检 ZIP 头大小与压缩比，`_parse_docx_local` 使用 `zf.open(info)` 按 `64 KiB` 流式分块读取并计字节上限，超限统一返回中文 `PARSE_FAILED`（`'DOCX 正文过大或压缩异常，请拆分后上传。'`）。
- **Q1 [P2] 收紧 QA 引文模糊匹配**（`src/preflight_ai/modules/qa/turns.py`）：`_ground_quote` 的双字词句窗兜底仅在候选句窗同时包含 `cited` 中全部 NFKC 规范化数字 token（`\d+(?:\.\d+)?`）与全部否定词（`不`/`未`/`无`/`非`/`禁止`/`严禁`/`不得`/`勿`/`否`）时才通过，否则抛 `SOURCE_VALIDATION_FAILED`。
- **Q3 [P2] 下载超时与切片上限中文报错**（`src/preflight_ai/platform/qa_provider.py`、`knowledge.py`）：`QaProvider.file()` 使用 `settings.qa_file_timeout_seconds`（默认 `300s`）；`len(parsed) > _MAX_CHUNKS`（`4096`）抛出 `ParseError('文档切片数超过上限（4096），请拆分文档后上传。')` 返回中文 `PARSE_FAILED`。
- **Q4/Q5 [P2] TXT/MD 线性行号与本地 Markdown 表头重复**（`qa_docreader.py`）：`_emit_text_pieces` 改为 `O(n)` 增量累计换行符；`_text_chunks` 对 `fmt == 'md'` 识别围栏代码块外表格并调用 `_split_markdown_table` 在续块重复表头并严格满足 `<= max_chars`（远端 gRPC 路径未改）。
- **Q6 [P2] DOCX 单元格嵌套表格与 `w:sdt` 递归解析及真实手册复测**（`qa_docreader.py`）：`_extract_docx_table_items` 递归遍历 `_iter_docx_body_children(tc)` 提取 `w:sdt` 段落并按 `' | '` 展开嵌套 `w:tbl`。`DocReader()` 复测两份真实手册：
  - `《客舱乘务员手册》07版06次修订.docx`：`775` 块，`max = 998` 字符，`over_1000 = 0`；
  - `【1116】客舱机组操作手册（3章）--安全管理部分.pdf`：`25` 块，`max = 620` 字符，`over_1000 = 0`。

## 2. 文档更新与 Apifox 同步

- **SOP / 纪要文档**：
  - [SOP 算法设计](../../modules/sop_review/design.md)：对齐 `96000 / 16384` 预算、槽位 `6 / 12`、`50/300`（重叠 `10`）与 `5/30`（重叠 `2`）触发节奏、`itemCategory`/`sopStage` 动态并行分组（上限 `15` 点）、累计优先+尾窗回退、单调实时覆盖、`MAIN_FINAL` `60s`/0 重跑、`SUPPLEMENT_FINAL` `300s`/`minutes` `600s` 保留 1 次重跑、移除单任务 token 上限与 `V07_MODEL_MAX_TOKENS`、重写 §5.3 为真实 `minutes_route -> minutes_draft -> assemble` 两阶段 Map-Reduce 流水线（移除已删 `scan/repair/extract` 描述），并新增 **「与 V0.7 原文的已确认差异（2026-12-03 用户确认）」** 四条记录。
  - [SOP 验收表](../../modules/sop_review/acceptance.md) 与 [SOP 接口文档](../../modules/sop_review/api.md)：同步触发阈值、并发初值、预算、重跑/耗时语义、`MinutesBlock` 轮次与 `evidence.quote`（完整呈现 VAD 分句原文）约定。
  - [SOP OpenAPI 3.1](../../modules/sop_review/openapi.json) 与 [后端结果接收手册](../../modules/sop_review/backend-result-receiver.md)：仅更新 `description`（`processing_duration_ms` 仅计最后一次尝试、`status` 在 `SUPPLEMENT_FINAL`/`minutes` 内部重跑时可能 `running -> queued` 而 `MAIN_FINAL` 不重跑、`qa` 多轮与 `[Q]` 未答、`case` 双轮及“未展开讲述”、`evidence.quote` 权威整句），在接收手册补充 1 个合成非 PII 多轮 `qa`（`Q -> A -> Q`）样例和 1 个双轮 `case` 样例。**Schema 结构零变更**。
- **QA 文档**：
  - [QA 架构设计](../../modules/qa/design.md) 与 [QA 运行说明](../../modules/qa/runbook.md)：切换为本地无 OCR 解析器（`pymupdf` + stdlib XML，不要求 WeKnora / `QA_DOCREADER_ADDRESS`）、`jieba` + BM25 + `section`/`clause` 加权、`1000 / 100 / top_k=10`、`100 MB / 300s`、`_MAX_CHUNKS=4096`、DOCX XML `128 MiB / 200`、扫描件与 `.doc` 中文 `PARSE_FAILED`、数字/否定词引文校验，以及升级重推提示与 `pymupdf` AGPL-3.0 / 远端 gRPC 表头风险提示。
- **Apifox 同步（仅 SOP 模块 `8950149`，项目 `9082858`，未动 QA）**：
  - 导入前 OpenAPI 质量指标：`paths=5`, `operations=5`, `schemas=28`, `writes=4`, `withBody=4`, `emptyObjectBodies=0`, `tags=["业务后端接收"]`。
  - 在隔离 AI 分支 `ai/20261203-from-main-sop-minutes-turns-doc`（ID `8936657`）先 `pick-to` 源分支 SOP 资源再导入：`apiCollection` `updateCount=5, ignoreCount=0`；`schemaCollection` `updateCount=28, ignoreCount=0`；`responseCollection` `updateCount=6, ignoreCount=0`；`securitySchemeCollection` `updateCount=1, ignoreCount=1`。
  - 已在 AI 分支回读 5 个接口及 `MinutesBlock` / `MinutesTurn` / `Evidence` / `TaskCoverageSucceeded` / `TaskAccepted` 描述确认同步完整。
  - **合并结果**：尝试 `apifox branch merge --to main` 被服务端拒绝（`422001 / server: Invalid Parameter`，`main` 分支 `isAiWritableBranch=false`，项目未对主分支开启「外部 AI 编辑权限」）。按规则未绕过权限，改动安全保留在 AI 分支 `ai/20261203-from-main-sop-minutes-turns-doc`，待项目管理员在客户端手工合并或批准权限。

## 3. 最终验证结果（已通过终验）

以下结果由独立只读终验方（`review-verifier`）在统一工作树 `agent/abc-dev-integration-20261202`（基于 `728c41d` + 全部修复与文档修订）实跑确认，零密钥、零真实会议原文泄漏；脱敏证据报告保存于根仓库运行目录 `runtime/review-fix-verify.json`：

- **静态与契约检查**：
  - `uv lock --check --offline` → 退出码 `0`（87 个锁包）；
  - `git diff 728c41d` 与未跟踪非 `.runtime` 文件密钥扫描 → `0` 处命中；
  - `docs/modules/sop_review/openapi.json` 经 `openapi-spec-validator==0.9.0` 校验 → `OK`；剔除 `description` / `example` / `examples` 后与 `728c41d` 结构比对 → `SCHEMA_IDENTICAL: True`（0 处 Schema 结构变更）；
  - `docs/modules/qa/openapi.json` 与 `src/preflight_ai/app/qa_api.py` 相对 `728c41d` → `0` 差异；
  - 契约与对齐定向测试（`test_sop_v07_api_contract.py`、`test_sop_id_limits.py`、`test_sop_v08_isolated_receiver.py`、`test_sop_v08_minutes_alignment.py`）→ `110 passed in 4.28s`。
- **全量 PostgreSQL 测试套件**（本机 `nanhang-qa-pgvector` `127.0.0.1:15432`）：
  - `uv run --no-env-file --locked pytest -q -p no:cacheprovider -rs --basetemp ".runtime/review-fix-pg" --tb=short` → **`1168 passed, 4 skipped, 0 failed`（耗时 `204.02s`）**；4 项跳过分别为 3 项需外部 `QA_TEST_DOCREADER_ADDRESS` 的集成用例与 1 项仅适用 SQLite 的 CLI 目标检查。
- **Gate-1 本地三模块实模基准测试**（`MODEL_BACKEND=hiagent_workflow` + `async` → 本地 `tools/hiagent_mock_proxy.py` → `deepseek-flash`）：
  - **SOP 与协作纪要**：`main_final` `2.66s`（`<= 60s`，`succeeded`，`6/13`）；`supplement_final` `2.63s`（`succeeded`，`9/13`）；`minutes_generate` 首轮 `review_coverage(phase='final')` 命中 `MODEL_INVALID_OUTPUT`（4 calls, `82.14s`）后按契约自动内部重跑 1 次成功（19 calls, `117.05s`，最终覆盖 `9/13`）；全流程共 `40` 次调用、`0` 代理错误、`269,555` tokens、`230.06s`；`MinutesResult` 与 `MinutesDocument` 均通过 OpenAPI 契约校验；`原文摘录：` 兜底数 = `0`。
  - **QA 双真实手册 + 扫描件 + 三真题**：
    - `《客舱乘务员手册》07版06次修订.docx`：`775` 片（`max=998 <= 1000`，`over_1000=0`，`section=775/775`，`clause=634/775`）；
    - `【1116】客舱机组操作手册（3章）--安全管理部分.pdf`：`25` 片（`max=620 <= 1000`，`over_1000=0`，`section=25/25`，`clause=25/25`，`page=25/25`）；
    - 空白扫描件 PDF → `failed` / `PARSE_FAILED`；
    - 3 题在线问答（5 次调用、`0` 错误、`15,242` tokens）：`Q1=supported`（`4.86s`，11 条来源）、`Q2=supported`（`2.63s`，7 条来源）、`Q3=partially_supported`（`2.88s`，1 条来源、1 项未覆盖），全部 3 份 SSE `done` 载荷通过 OpenAPI `Done` 校验。
  - **模拟代理审计与实时取消探针**：基准测试 `45/45` 次调用全部成功（`0` 错误；`thinking=disabled: 33`、`enabled: 12`；总计 `284,797` tokens）；实时取消探针抛出 `CallCancelled` 且代理记录 `/stop_run_app_workflow` 后状态变为 `stopped`（`cost_ms=152`）；测试结束清理后残留代理进程 `0`。

## 4. 未验证残余项与下一步

### 4.1 未验证残余项

1. **内网真实 `HiAgent` 画布联调与参数校准**：目前实网仅经 `hiagent-mock` 验证，待内网真实 `HiAgent` 2.6 工作流地址、密钥与画布节点参数就绪后实测双分支流转与 `stop_run_app_workflow`。
2. **生产模型 `Qwen3-30B-A3B` 质量评测**：需使用获准脱敏样本与生产目标模型测量 SOP 覆盖召回、误覆盖、纪要段落/问答/案例事实准确性及 QA 检索问答质量。
3. **`pymupdf` AGPL-3.0 商业/生产许可核查**：`pymupdf` 采用 AGPL-3.0 双许可，对外商业或正式生产交付前须完成法务/商业授权确认或替换为合规解析方案。
4. **QA 可选远端 gRPC 路径 Markdown 表头重复**：`QA_DOCREADER_ADDRESS` 远端 gRPC 分支的 Markdown 切分逻辑保持原样未改（仅本地 `_text_chunks` 支持自动重复表头）。
5. **QA 存量部署升级索引重推 / 回填**：因检索分词由早期单字/双字改为 `jieba` 且切片上限改为 `1000` 字符，已部署旧版本在升级后需由业务端重新推送存量文档（及按需执行 `--backfill-embeddings`）。

### 4.2 下一步

1. 在 Apifox 客户端审阅分支 `ai/20261203-from-main-sop-minutes-turns-doc` 并手动合并至 `main`。
2. 按仓库 `dev -> test -> prod -> main` 单向合入规范推进发布与测试环境复验。
