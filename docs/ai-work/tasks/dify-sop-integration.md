# Dify 改造 2a：SOP / 纪要接入

## 范围与基线

- 2026-12-01，执行已批准计划 `../plans/2026-12-01-dify-model-gateway.md` §4.2–4.5、§6.1–6.2。
- 独占工作树 `C:/Users/15146/orca/workspaces/NanHang/dify-sop`，分支 `agent/dify-sop`，基线 `28ce89f701767d7aba1820687415d2144d500e89`；起始 `git status --short` 无输出。
- 已检查工作树及祖先目录的 AGENTS.md，阅读工作索引、架构、SOP 设计及上述批准计划；本次以用户限定写权限为准，不更新工作索引或共享任务记录。
- 仅修改 `app/v07_worker.py`、`modules/sop_review/v07_queue.py`、相关 SOP 测试和本文；不改共享核心、业务算法、提示词、业务契约、其他工作树或原 Claude 会话。
- 复用现有 `create_structured_model(settings, *, http_client=None)` 和 `model_binding(settings)`；不引入依赖或数据库迁移。

## 计划与测试接缝

1. 检查 Worker → Queue → TaskRuntime → StructuredModel 的现有调用链和限定测试，确认配置绑定、预算、memo、租约及发布边界。
2. 通过已批准的公共客户端、Queue / Worker 入口写失败测试，运行并记录红灯，再逐项做最小修改。
3. 验证新 plan 无凭据绑定、租约恢复不重绑、执行前及接收结果前的绑定/model_name 校验、旧无绑定 plan 仅允许 OpenAI；保持其他治理逻辑。
4. 用 MockTransport 和合成样本验证 SOP、终审与纪要全链路，以及失败不缓存、既有重试/预算/槽/memo/租约行为。
5. 跑限定测试、全量离线回归与 diff 自审；核对既有 Git 身份，只暂存明确文件，在本 agent 分支本地提交，不 push / merge。

测试接缝已获用户批准，不另行确认；数据库使用临时 SQLite，HTTP 仅用 MockTransport。所有配置使用 `_env_file=None`；工作树无 `.env`。`UV_OFFLINE=1`，TMP / TEMP 指向 `C:/Users/15146/Job Coding/NanHang/runtime/pytest-dify-sop`。

## 执行记录

- `uv sync --locked`（`UV_OFFLINE=1`）：退出 0，使用缓存建立本工作树 `.venv`，解析 75 个包、安装 74 个包，无新增依赖或锁文件变更。
- 红灯 1：`uv run --locked pytest -q tests/test_sop_dify_integration.py`，退出 1，**2 failed**；OpenAI / Dify 首次 `Queue.claim` 均在 `claim['plan']['model_binding']` 报 `KeyError: 'model_binding'`，证明当前缺少计划冻结字段。
- 绿灯 1：增加 plan 字段后，同命令退出 0，**2 passed in 3.05s**；JSON 无凭据、规范化 base 及租约恢复保留原 plan 均通过。
- 测试设施修正：新增 HTTP 离线守卫时曾拦截 `socket.socket.connect`，Windows asyncio 创建内部 `socketpair` 也走该入口，导致 **21 failed, 5 warnings**，并非业务红灯；依据堆栈改为拦截真实 `httpx.HTTPTransport` / `AsyncHTTPTransport`，保留 MockTransport 与进程内 TestClient。
- 红灯 2：修正守卫后，`uv run --locked pytest -q tests/test_sop_dify_integration.py --tb=line`，退出 1，**15 failed, 6 passed in 3.85s**。同名模型修改 base / workflow / profile / backend，在执行、租约恢复和结算时被错误接受；结算缺少原 model_name 校验；旧无绑定 plan 被 Dify 错误接受。失败均为预期的终态断言（实际 succeeded，期望 MODEL_CONFIGURATION_CHANGED），无网络请求。
- 绿灯 2：执行与结算共用 Queue 的绑定 / model_name 判定后，`uv run --locked pytest -q tests/test_sop_dify_integration.py`，退出 0，**21 passed in 3.95s**。
- 红灯 3：`uv run --locked pytest -q tests/test_sop_dify_integration.py -k cli --tb=short`，退出 1，**1 failed, 21 deselected in 2.22s**。仅配置 Dify 的 CLI `--probe-model` 仍构造 OpenAI 客户端，报 `MODEL_NOT_CONFIGURED` 并退出 1，尚未使用工厂。
- 绿灯 3：CLI 改用已有工厂后，`uv run --locked pytest -q tests/test_sop_dify_integration.py`，退出 0，**22 passed in 5.60s**；probe 和关闭语义通过。
- 扩展合成回归首次为 **2 failed, 30 passed in 7.92s**：主会初扫坏 schema 的既有行为为一次失败，不是逐点回读的修复重试；2,048 上下文预算的失败码也与测试假设不同。仅修正测试预期，不改业务重试逻辑。
- 额外诊断：用公共 `Worker.build_result` 和合成输入复现 `v07_model_context_tokens=2048` 时 `v07_windows.transcript_windows` 抛出 `WindowBudgetError('Cannot fit contiguous transcript with two overlapping parts')`，现有 Worker.execute 归为 `INTERNAL_ERROR`。这是已有业务窗口错误映射，不在本次批准修改范围；未修改算法。输入预算回归改为验证可用窗口预算内的完整分窗和零缺口原文传输。
- 扩展合成回归修正后：`uv run --locked pytest -q tests/test_sop_dify_integration.py --tb=short`，退出 0，**32 passed in 12.81s**。
- 限定回归：`uv run --locked pytest -q tests/test_sop_dify_integration.py tests/test_dify_model.py tests/test_sop_v07_model.py tests/test_sop_v07_runtime.py tests/test_sop_v07_api_contract.py tests/test_sop_v08_runtime.py tests/test_sop_v08_final_worker.py tests/test_sop_v08_final_evidence.py tests/test_sop_v08_faults.py tests/test_sop_v08_notify.py --tb=short`，退出 0，**294 passed, 4 skipped in 21.07s**；4 项为未启用 PostgreSQL 的 notify 测试。
- 全量离线回归：`uv run --locked pytest -q -rs`，退出 0，**721 passed, 11 skipped in 71.23s**。明确清除本命令进程中的 `SOP_V07_TEST_POSTGRES`、`QA_TEST_INDEX_DATABASE_URL`、`QA_TEST_DOCREADER_ADDRESS`，未访问真实数据库或解析服务器。跳过项：`test_qa_integration.py` 1 项 PDF 集成、`test_qa_weknora_pdf.py` 2 项真实解析、`test_sop_v07_postgres.py` 3 项、`test_sop_v08_notify.py` 4 项、`test_sop_v08_postgres.py` 1 项；均沿用原有环境门禁。
- `node --test tools/qa_workbench/*.test.mjs`：退出 0，**17 passed, 0 failed**；`git diff --check`：退出 0。

## 修改与自审

- `src/preflight_ai/app/v07_worker.py`：CLI 使用现有工厂；执行前复用 Queue 的一致性校验，仍抛 `MODEL_CONFIGURATION_CHANGED(retryable=True)`，原 probe / close 路径保留。
- `src/preflight_ai/modules/sop_review/v07_queue.py`：首次认领的 JSON plan 添加既有 `model_binding(settings)`；恢复代码不改。执行和结算共用 `model_matches`，同时校验原 model_name；旧 plan 缺绑定时只匹配 OpenAI。结算仍先保留 TASK_DEADLINE 优先级，绑定改变沿原失败发布路径处理，既不保存结果也不推进基线或自动创建纪要。
- `tests/test_sop_dify_integration.py`：32 项公共 Queue / Worker / CLI 与 MockTransport 合成回归，覆盖绑定冻结、恢复、执行/结算拒绝配置漂移、旧计划、凭据轮换、base 尾斜杠等价、主会/补录至终审裁决和纪要的原业务契约、外层重试与槽释放、失败无 memo、成功产物恢复、租约 fencing、调用/token 预算、完整分窗。
- 生产代码共 11 行新增、4 行删除；不改业务算法、提示词、TaskRuntime、存储、预算、槽位、重试或租约实现。公开任务查询和 outbox 的业务结构均由原序列化器产生。
- `git status --short` 与允许路径逐项比对：仅上述 3 个文件和本文；`git diff 28ce89f --` 三个受保护共享核心文件无输出。工作索引、共享任务记录和其他模块无变更。
- 提交前确认既有仓库本地身份为 `Cao Ke <1964055097@qq.com>`，未改 Git 身份配置；按用户批准只暂存这 4 个明确路径，在 `agent/dify-sop` 做本地提交，保留工作树，不 push / merge。

## 未验证项与下一步

全部 5 步已完成自审及离线验证，交付本分支本地提交供主会话集成。未连接真实 Dify、模型或服务器，未读取 `.env`、发送业务原文或恢复/修改原 Claude 会话；使用继承默认模型，无另行指定模型或派生 worker。

真实 Dify 实例兼容、真实模型质量、PostgreSQL 和真实 DocReader 验收仍属后续批准阶段；本轮跳过不代表通过。额外发现的极小上下文窗口错误映射维持原状，建议独立业务修复任务处理，不混入本次接入。
