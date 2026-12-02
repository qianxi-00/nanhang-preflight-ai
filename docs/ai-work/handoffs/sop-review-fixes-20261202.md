# SOP review 修复开发交接 · 2026-12-02

本交接覆盖 `agent/sop-minutes-next` 的失败恢复、运行韧性、诊断和本地负载验证工作。**两项遗留 P2 及其超时/跨代计数边界已修复，最终本地 PostgreSQL 全量 785 passed、3 skipped，正式镜像的合成端到端五场景通过。** 未留下本轮已确认的代码缺陷；集成发布与生产验收由 dev 主会话继续。接手以当前文件为准；[2026-11-27 交接](sop-and-minutes.md)及本任务 `4733f02` 时的复核属于历史背景。

## 1. 接手先核对这四件事

1. 在下表工作树运行 `git status --short`、`git log -20 --oneline`，确认分支包含 `4733f02` 后的 P2 修复、回归、E2E 工具和本交接；不要只检出旧 SHA。
2. 阅读 [任务记录的收口结果](../tasks/sop-review-fixes.md#2026-12-02-收口结果)及 §3，理解同代租约恢复、任务级重跑换代和独立已验证内容复用的差异。
3. 如要继续改动，先以 §4 的已提交回归与 E2E 工具验证当前基线；不再执行断言旧缺陷存在的私有历史脚本。
4. 集成发布时按 §5 核对真实环境；没有新的开发需求时，无需重复修复已关闭 P2。当前合成验证不替代生产验收。

| 项目 | 交接时核对结果 |
|---|---|
| 工作树 | `C:/Users/15146/Job Coding/NanHang/.agents/worktrees/agent/sop-minutes-next` |
| 分支 | `agent/sop-minutes-next` |
| HEAD | 用 `git rev-parse HEAD` 取当前收口提交；`4733f02` 是主体实现的历史交接点 |
| 修复起点 | `4bc579d`；复核范围 `git diff 4bc579d...4733f02` |
| 交付内容 | 两项 P2 修复、测试、合成 Compose 工具及先前未提交的复核/交接文档一起提交 |
| 发布状态 | 本轮未 push、未合并其他分支、未部署或修改 69 |
| Git 提示 | 三个历史 pytest 缓存目录无读取权限，`git status` 有 warning；未修改它们 |

本次按用户要求提交本分支改动并保持工作树干净，不执行推送或跨分支合并。接手后若状态不同，应先识别其他会话的新改动。

## 2. 已完成的开发

| 范围 | 实现及重要语义 | 提交 |
|---|---|---|
| 方案记录 | 用户批准的范围、取舍、测试和交接边界写入任务记录 | `d0e737f` |
| A1 模型退避 | 瞬时传输错误读取秒数形式 `Retry-After`，最多 30 秒；否则 1/2/4/8 秒乘 0.5–1 抖动，默认重试 4 次，等待释放模型槽位且受任务截止时间限制 | `0250aad` |
| A2 收尾重跑 | V0.8 主会末检、补录末检和纪要，可重试失败先以同 task ID 内部重跑一次；重新起算执行时间和预算，保留冻结输入、产物和 checkpoint，最终只发布一次。语义失败恢复补丁见 §3.1 | `9c5ff86` 及后续收口提交 |
| B1 worker 韧性 | 结算和 future 异常隔离；存储错误按 1/2/4/5 秒退避；坏会议领取异常冷却 60 秒；异常日志只记类型与调用位置 | `4a1572c` |
| B4 结算及文案 | 快照/基线/游标/封口不变量不符时不可重试 `INTERNAL_ERROR`，保留原有效状态；未知 Problem 文案兜底 | `bdefd1f` |
| C1 数据库开销 | 从 claim 的数据库时间映射本地单调截止点，`remaining()` 不再查库；写入和模型调用额度预留仍 fencing；槽位等待按 50–500ms 抖动退避 | `6f4e2e7` |
| C2/C3 模型诊断 | 记录真实输入/输出 token、耗时和状态，包括截断/解析失败；网关 400 仅记有界 `type/code/param`，不记 message | `91360a4` |
| B2 ID 长度 | 两协议 `meeting_id`、`batch_id`、`segment_id` 及会议路径参数最长 256 Unicode 码点，超长 422；正文和规则 ID 未顺带收紧，API/OpenAPI/测试同步 | `775e3b8` |
| C4 API 日志 | 方法、路由模板、状态、request_id、有界会议 ID、耗时；503 只记存储异常类型，默认 Uvicorn 下可见 | `47b8c55` |
| B3 sender 运维 | 隔离 ERROR、5 分钟积压检查、超过 15 分钟告警日志、`--status`、`--replay-meeting`、DB/LISTEN 断线重连；会议内顺序不变。响应正文诊断已删除，见 §3.2 | `57f5f92` 及后续收口提交 |
| C5 验收接收端 | Compose 和隔离接收器统一校验完整事件 IDL、连续 event_seq 及持久化幂等；格式校验器进入运行依赖，Compose 挂载 OpenAPI | `bd26249` |
| D1 假模型负载 | 新增 loopback 限定的 `evals/sop_review/v08_load.py`，真实 API/队列/Worker/PG/checkpoint/slots，加合成延迟和 429，检查事件顺序 | `221b6a0` |
| PostgreSQL 补回归 | 新 Worker 续跑纪要 checkpoint、成功扫描不重复调用、唯一最终发布 | `d905052` |
| P2 纪要恢复 | 每次内部重跑换代、只复用独立有效内容；超时旁路、同代接管/跨代修复计数与成功成品稳定恢复 | `a0f3a77` |
| P2 日志边界 | 不读取或记录响应正文；转写/纪要/token 回显和大响应零读取关闭回归 | `7e0a60e` |
| 开发交接记录 | 实现结果、测试证据、配置建议与发布边界 | `4733f02` |

原始基线为 583 passed、3 skipped，主体实现为 748 passed、3 skipped；P2 收口后为 **785 passed、3 skipped**。这是不同代码版本的结果，不是同一版本的重复统计。

代码入口都在 `src/preflight_ai/`：调度与结算看 `modules/sop_review/v07_queue.py`；执行和主循环看 `app/v07_worker.py`；memo/checkpoint/槽位看 `platform/sop_v07_runtime.py`；纪要图看 `modules/meeting_minutes/v07.py`；回调看 `app/v08_sender.py`。文件名保留 `v07`，实现同时承载 V0.7/V0.8。

## 3. 已关闭的两项 P2

### 3.1 P2：失败纪要缓存使内部重跑无实际恢复机会

**状态：已修复，SQLite/PostgreSQL 实际 Worker 路径通过。** 以下调用链保留为 `4733f02` 的历史根因，不代表当前实现。

调用链（行号对应 `4733f02`）：

- `modules/meeting_minutes/v07.py:649–666`：`extract()` 先通过 `runtime.memo()` 缓存含 `remaining_issues` 的结果，再抛出可重试的 `INVALID_EVIDENCE` / `MODEL_INVALID_OUTPUT`。
- `modules/sop_review/v07_queue.py:106–121`：`_rerun()` 重置执行时间及预算，保留同一任务下的产物和 checkpoint。
- `platform/sop_v07_runtime.py:94–99`：memo 直接返回旧值；`:129–141` 恢复同图的 checkpoint，失败节点仍读相同键。
- 上游扫描、草稿、有限修复状态也已缓存。只取消 `extracted` 这一层缓存，仍然无法获得新的模型修复机会。

已验证现象：无效逐字问句引文导致有限修复失败，任务退回 `queued`。随后把模型替身改为合法响应，新 Worker 接管同任务仍失败，纪要模型调用数 **3 → 3**；正确替身在新会议任务上成功。只有一个最终事件，没有发现重复发布、错误内容成功入库或游标损坏。默认配置会多等 30 秒后失败。

这与“额外尝试也可能失败”不同：旧路径没有额外模型机会。当时 `tests/test_sop_v08_rerun_postgres.py` 仅在模型返回前主动抛错，现已补 `tests/test_sop_minutes_semantic_rerun.py` 覆盖失败诊断已经缓存的路径。

**最终修复：** Worker 将 `len(plan.reruns)` 传给纪要图，图及失败诊断按代次隔离；通过校验的扫描窗口与依赖哈希相同的议题复用，含 repair/extract 后修好的议题。跨代不继承旧窗口的修复次数，同代租约接管恢复已用次数和 checkpoint。完整成功文档通过固定的 `verified/document` 在 assemble 内保存、入口复用；结算或最终 checkpoint 失败后，正文及生成时间保持不变。

正式回归入口：

```powershell
uv run --no-env-file --locked pytest tests/test_sop_minutes_semantic_rerun.py tests/test_sop_v08_rerun_postgres.py
```

运行时须用 `SOP_V07_TEST_POSTGRES` 指向专用本地测试库；未配置时 PG 项会跳过。通过的断言包括同 task 恢复成功、持续失败耗尽仅一个 failed 事件、冻结输入与上限不变、旧租约拒绝、已验证独立内容复用、成功成品不变，以及失败诊断已落库后超时仍能恢复。没有放松引文校验。

历史反例输出如下，仅用于理解旧缺陷；私有 `.runtime/sop-review-fixes/final-review-repro.py` 断言缺陷存在，已被正式回归取代，不应在当前代码上作为通过门槛：

```json
{"first_status":"queued","rerun_status":"failed","rerun_error":"INVALID_EVIDENCE","calls_before_rerun":3,"calls_after_rerun":3,"reruns_recorded":1,"final_events":1,"fresh_corrected_control":"succeeded","receiver_echo_in_log":true}
```

### 3.2 P2：业务接收端回显会进入发送器日志

**状态：已修复。** 旧 `app/v08_sender.py:102` 把非 204 响应前 300 源字节直接写日志。`422` 错误若包含 `{"detail":[{"input":"SYNTHETIC_PRIVATE_ECHO"}]}`，该标记出现在 `delivery_quarantined` 中。截断和 `%r` 转义不提供脱敏。

旧实现符合最初批准的 B3 片段要求，但与日志数据边界冲突。用户已明确收紧要求：默认不读取/记录响应正文、任意错误 message 或未知响应字段；现仅记录事件、会议、HTTP 状态和投递状态，正式文档同步。

**回归通过：** `tests/test_sop_sender_operations.py` 覆盖转写、纪要、token、任意错误/未知字段回显不泄露，2 MiB 响应零读取且关闭；隔离 ERROR、积压检查、严格会议顺序、手动重放及断线恢复继续有效。原错误片段断言已替换。

## 4. 验证证据与运行入口

最近一次全量在 2026-12-02：

```powershell
& 'C:/Program Files/Git/bin/bash.exe' .runtime/sop-review-fixes-pg.sh p2-closure-full
```

结果 **785 passed、3 skipped，133.20 秒**；日志 `.runtime/sop-review-fixes/p2-closure-full-1918.log`。脚本起一次性 `postgres:16-alpine`、随机 loopback 端口、进程内随机密码；注入 `SOP_V07_TEST_POSTGRES` 后运行全量，退出即停止容器。3 个跳过依赖真实文档解析服务。没有 PostgreSQL 配置时还会额外跳过 PostgreSQL 专项，不能与上述结果等同。最终扩展定向 **89 passed，60.59 秒**，覆盖 SQLite/PG、发送、重跑、checkpoint、时限和不变量。

核心定向文件：

- 恢复：`tests/test_sop_minutes_semantic_rerun.py`、`test_sop_v08_rerun.py`、`test_sop_v08_rerun_postgres.py`、`test_sop_local_deadline.py`、`test_sop_worker_resilience.py`、`test_sop_settlement_invariants.py`。
- 发送与契约：`tests/test_sop_sender_operations.py`、`test_sop_v08_sender.py`、`test_sop_v08_notify.py`、`test_sop_receiver_validation.py`、`test_sop_id_limits.py`。
- 模型与负载：`tests/test_sop_v07_model.py`、`test_sop_model_telemetry.py`、`test_sop_v08_load.py`。

依赖与契约检查最近均通过：

```powershell
uv sync --locked
uv lock --check --offline
uvx --offline openapi-spec-validator docs/modules/sop_review/openapi.json
git diff --check
```

在新工作树缺少本机 runner 时，先准备专用的一次性本地 PostgreSQL，仅将连接串注入进程 `SOP_V07_TEST_POSTGRES`，再运行：

```powershell
uv run --no-env-file --locked pytest -q -p no:cacheprovider --basetemp=.runtime/pytest-review-next --tb=short
```

PostgreSQL fixture 会创建并删除随机测试 schema，使用专用测试库，不能借用业务库。测试和容量验证均用假模型；不要直接运行真实 worker 启动命令或 `--probe-model` 来做本任务验证，它们可能访问付费网关。

正式镜像与 Compose 合成 E2E 已随分支提供，不依赖私有 runner：

```powershell
python evals/sop_review/v08_synthetic_e2e.py --timeout 90
```

使用 Python 标准库、本地 Docker Compose 2.30.0 以上、缓存的 `postgres:16-alpine` 和 OpenSSL；容器内真实 HTTP/TLS、独立 API/Worker/Sender/严格 receiver/假网关。最终源码指纹 `b9a2305c1dc46582a9f61c1048862bd9a620ad5afae5e9b553c61f5e1f1925bc` 的报告为 `.runtime/sop-synthetic-20261202115400-62bdd9db/report.json`：五场景全部通过，35 次本地网关请求、12 条有序唯一回调、GET 逐字段一致、outbox 全确认，唯一项目资源及镜像 tag 全清理。详细命令、故障记录与验收范围见任务记录及[运行说明](../../modules/sop_review/demo-runbook.md#正式镜像与合成端到端验收)。

### 本地负载结果应如何解读

优化前后各 12 组（5/10/20 场、并发 2/4、有/无补录）以及三 Worker 的两组均零失败。20 场单 Worker 并发 4 的 PG 提交增量约下降 **24%**，但 p95 时延没有稳定改善；不能将事务量下降描述为已证明吞吐提升。三 Worker 是同一进程中的三个 Worker 对象，模型峰值 6，PG 连接峰值 42/41，不代表多容器长稳或生产容量。

细表、原始输出文件和已提交的 `v08_load.py` 复现命令见[任务记录](../tasks/sop-review-fixes.md#本地假模型负载结果)。本机 `.runtime/sop-review-fixes/` 包含 `load-before-c1.json`、`load-after-c1.json`、`load-before-c1-pg.json`、`load-workers3.json`、测试日志与反例脚本；`.runtime/sop-review-fixes-pg.sh` 是全量 runner。**这些 `.runtime` 材料未提交，不能假定其他 checkout 会包含。**

## 5. 已确认决定与发布边界

- DeepSeek 官方 key 按量计费，用户明确取消真实模型压测；并发验证仅用假模型。
- 不新增入站人工重算接口。内部重跑次数耗尽后，已发布失败仍只能重送原事件，不能重新计算。
- 普通实时轮和 V0.7 不做 A2 内部重跑；`TASK_LEASE_EXHAUSTED` 不进入该重跑。主会实时轮不对业务公开是既定设计。
- 实际配置名为 `V08_FINAL_RERUNS=1`、`V08_FINAL_RERUN_DELAY_SECONDS=30`；早期聊天中的 `RETRIES` 命名未采用。模型重试默认 `V07_MODEL_RETRIES=4`。调用预算和重试次数冻结在计划中，内部重跑上限与延迟在结算时读配置。
- `meeting_id`/`batch_id`/`segment_id` 及会议路径 ID 的 256 字符上限已获批准，由用户通知业务方。
- 回调 400/401/403 保持隔离，修复配置后人工重放；会议内后续事件不能跳过隔离事件。11-30 的 18117 历史回放事件已决定放弃，不能重放。
- 补录封口成功即自动生成纪要，即使仍有遗漏；最终遗漏在结果中展示。这是契约，不是本次遗漏的守卫。
- 本分支交给 dev 主会话集成；未经新授权不 push、不合并 dev/test/prod/main、不部署或修改 69。建议发布配置 `WORKER_CONCURRENCY=4`，保留 `V07_MODEL_GLOBAL=6`、每会议 3，仅为建议，尚未生效。
- 完整正式镜像及隔离 Compose 合成 E2E 已完成；多容器长稳、实际日志告警、生产宿主端口和真实接收端仍需部署验收。历史文档对齐及 `7628384` 的运维文件另开任务。

2026-12-01 的 69 只读数据是历史快照，见任务记录；本交接未重新连接服务器核实，不把旧镜像、端口状态或数据库统计当作当前线上事实。原 Orca 会话及交接快照保留只读：`C:/Users/15146/AppData/Local/Temp/orca-handoff-5a996826e41f94dd/dcc0a62fae48ab195cc037b719455910e653354f7c64a886526bcd2ff224f0f5.txt`。

## 6. 给下一位 Agent 的启动提示词

```text
接手 SOP 审查与协作纪要分支，先核对当前状态，再开展已授权的新任务或发布集成。
工作树：C:/Users/15146/Job Coding/NanHang/.agents/worktrees/agent/sop-minutes-next
分支：agent/sop-minutes-next；4733f02 是历史主体提交，包含后续 P2 修复的当前 HEAD 才是收口版本。

先读 AGENTS.md、docs/ai-work/README.md，随后读
docs/ai-work/handoffs/sop-review-fixes-20261202.md 和任务记录的“收口结果”。
先检查 git status/log；当前交付要求工作树干净，若不同先辨认后续会话改动。

两项P2及超时/跨代计数边界已修复。先了解 test_sop_minutes_semantic_rerun.py 与
test_sop_sender_operations.py 的断言，不再重复修复旧聊天中的已关闭问题。
当前回归785 passed/3 skipped，扩展定向89 passed，正式Dockerfile+隔离Compose五场景通过。
后续改动继续验证SQLite/PostgreSQL、唯一发布、fencing、次数上限与日志不泄露。

DeepSeek官方key按量计费，仅用假模型。保持无新增入站重算接口及会议内回调顺序。
不改69、不重放已放弃的历史事件；合入和发布由dev主会话负责。
合成端到端不等于付费模型评估或生产验收；工作树文件优先于旧聊天。
```
