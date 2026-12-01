# SOP 审查与协作纪要 review 修复

**目标**　修复 2026-12-01 两份代码 review 中确认的问题：V0.8 收尾任务失败后会议卡住、模型瞬时错误重试过短、worker 与发送器主循环缺少保护、回调隔离没有告警、入参 ID 没有长度上限，以及数据库开销和可观测性不足。V0.8 对外接口语义不变，不新增入站接口。

**基线**　分支 `agent/sop-minutes-next`，起点 `4bc579d`，基于统一发布点 `f3755a6`（dev、test、prod、main 同为该提交，tag `release-20261201`）。本地全量测试 583 通过、3 跳过，用时 68.65 秒。该次运行开启了 PostgreSQL 用例，跳过的 3 个是需要真实文档解析服务的 QA 用例；不开 PostgreSQL 时另有 8 个跳过。

## 已确认的决定

2026-12-01 用户确认：

- V0.8 主会末检、补录末检和纪要遇到可重试失败时，worker 用同一份冻结输入、重新起算的截止时间和调用预算内部重跑 1 次，仍失败才发布。不新增入站接口，所以不采纳"新增重算接口"的建议。
- 发送器增加诊断日志、告警日志、积压汇总和按会议批量重放。隔离语义保持[结果接收约定](../../modules/sop_review/backend-result-receiver.md)：400/401/403 告警并隔离，修复后重放。此前"发送器保持 test 现状"的决定作废。
- `meeting_id`、`batch_id`、`segment_id` 和路径参数 `meeting_id` 上限 256 字符。IDL 收紧由用户通知业务方。
- 模型用 DeepSeek 官方 key，按量计费，不做真实模型压测。并发和容量只用本地假模型验证。
- 7628384 中的 compose 覆盖、runbook 与 api.md 说明及 5 份 SOP 文档，等服务器核对确认在用后再并入本分支（转 LF），另开任务。该提交里的发送器差异只是 CRLF 加一句报错文案。
- 11-30 的 18117 回放中被隔离的 1 条和待发的 8 条回调放弃，不重放、不追查。dev 主会话已把 8 条待发改为 `quarantined`、`last_error=DISCARDED_TEST_MEETING`。
- 业务回调地址是 `http://192.168.16.102:8088/api/v1/sop-provider/task-results`，即发送器源码中 `DEV_HTTP_RECEIVER` 的明文例外。

## 69 只读核查

2026-12-01 通过 SSH 只读查看容器、环境变量名和数据库统计，没有修改配置或数据。

- 容器 `nanhang-sop-v07-{api,worker,sender,qa-worker,postgres,ingress}-1` 的重启策略均为 `unless-stopped`，重启次数 0。对外只有 ingress `192.168.16.69:18117`，没有单独的 0.7 监听。
- worker：`SOP_PROTOCOL=0.8.0`、`MODEL_NAME=deepseek-flash`、模型主机 `api.deepseek.com`、`MODEL_TIMEOUT_SECONDS=45`、`V07_MODEL_THINKING=disabled`、`V07_MODEL_STRUCTURE=json_mode`。并发和槽位为代码默认值（2 个任务、每会议 3 路、全局 6 路）。没有代理环境变量，没有 CPU 和内存限制。PostgreSQL `max_connections=100`。
- V0.8 任务没有失败，也没有租约过期。纪要平均 15.4 次调用、26.1 秒，最多 44 次、127.0 秒，出自 11-30 C 场 `v08-C-60e0a8760d2e`（主会 156 段、补录 24 段，共 17 个任务）。
- outbox 有 96 条已确认、9 条隔离（1 条 `HTTP_400`、8 条 `DISCARDED_TEST_MEETING`），隔离的都属于该 C 场。
- `sop_v07_attempts` 中的 10 次失败（6 次 `MODEL_INVALID_OUTPUT`、3 次 `INVALID_EVIDENCE`、1 次 `TASK_BUDGET_EXHAUSTED`）都属于 V0.7 会议。

## 计划与结果

第一期：失败恢复与 worker 稳定性

- [x] A1 模型瞬时错误退避。429、503 等遵守 `Retry-After`（只认秒数，最多 30 秒），否则按 1、2、4、8 秒乘 0.5–1 的随机系数退避，不超过任务剩余时间。`v07_model_retries` 默认 2 改为 4，每次重试记日志。
- [x] A2 收尾任务内部重跑一次。范围是 V0.8 `phase_final=1` 的三类任务，错误可重试且不是 `TASK_LEASE_EXHAUSTED`，实时轮不重跑。`fail()`、`complete()` 和 `claim()` 的超时分支先判断能否重跑：任务回到 `queued`，延迟后可领取，清空开始时间，调用计数清零，失败记录追加到 `plan['reruns']`，不发布事件，不动会议游标。新增 `V08_FINAL_RERUNS=1`、`V08_FINAL_RERUN_DELAY_SECONDS=30`。
- [ ] B1 worker 主循环保护。`execute()` 兜住结算异常，只记异常类型和调用栈。调度遇到存储错误时退避；单个会议领取时抛出意外异常，只把该会议冷却 60 秒。失败日志带任务类型。
- [ ] B4 `_finish` 的状态不变量不成立时直接以 `INTERNAL_ERROR`（不可重试）失败。`problem_response` 找不到错误文案时兜底，并用测试核对所有错误码都有文案。

第二期：数据库开销、日志与本地压测

- [ ] C1 截止时间在本地计算，租约仍在每次写入时校验。等模型槽位的轮询改为 50–500 毫秒退避加抖动。
- [ ] C2 每次模型调用记录真实用量和耗时。design.md 写明输入按 UTF-8 字节估算，`tokens` 列是"估算输入加输出预留"。
- [ ] C4 API 访问日志（方法、路径、状态码、request_id、meeting_id、耗时，不记请求体）。返回 503 时记录异常类型。
- [ ] D1 本地假模型压测：5、10、20 场会议，注入延迟和 429，对比 C1 前后，并验证 `WORKER_CONCURRENCY=4`。

第三期：对外改动

- [ ] B2 ID 长度上限 256 字符，同步 api.md、openapi.json 和契约测试。
- [ ] B3 发送器：非 204 时记录最多 300 字节响应体；隔离和 401/403/404 用 ERROR；积压汇总告警；`--status`、`--replay-meeting`；主循环退避重连；runbook 补排队时间、积压和失败统计 SQL。
- [ ] C3 网关 400 记录错误的 `type`、`code`、`param`，看清实际格式后再决定是否拆分错误码。
- [ ] C5 compose 验收接收端补 IDL 和 `event_seq` 连续性校验。

收尾

- [ ] 给 dev 主会话 69 配置建议：`WORKER_CONCURRENCY=4`，`V07_MODEL_GLOBAL=6` 不变，`V07_MODEL_RETRIES` 用新默认值。
- [ ] 同步 api.md、design.md、demo-runbook.md，记录测试结果和未验证项。

## 第二份 review 的核对

| 条目 | 结论 |
|---|---|
| 1.1 重算入口 | 确认，按 A2 处理。新增接口与已定决定冲突，不采纳 |
| 1.2 隔离阻塞后续事件且无告警 | 确认，并入 B3 |
| 2.1 主循环无保护 | 确认。worker 见 B1，发送器见 B3。69 由 docker 拉起进程，不会持续停摆 |
| 2.2 旧协议会议集合启动时冻结 | 不是当前问题：69 没有单独的 0.7 监听，不会再产生 0.7 会议 |
| 2.3 容量 | 确认。D1 验证后调整 `WORKER_CONCURRENCY`；发送器需要时多副本 |
| 2.4 实时轮失败不可见 | 设计如此：下一批从同一游标重查（`v07_service.py:127`），末检全量复核。B1 给失败日志加任务类型 |
| 2.5 补录末检后自动纪要 | 契约规定（api.md 补录最终批一行），不改 |
| P3 预算单位 | 确认，C2 写明单位，不改配置名 |
| P3 重试语义 | 由 A2 解决 |
| P3 逐字对齐的失败成本 | 设计取舍。B3 的 runbook 给出失败统计 SQL |
| P3 空列表下标 | 已核实安全：`grounded` 和 `Presented.evidence` 保证非空 |
| P3 `started_at` 为空 | 只有不公开的主会实时轮会被合并；A2 不新增这条路径 |
| P3 可观测性 | 部分采纳，见 C4 |
| P3 模型请求走代理 | 69 没有代理变量，不改。本机用户级代理会作用于本地 worker |
| P3 窗口切分复杂度 | 暂不改，D1 观察 CPU 时间 |
| P3 发送器无限重试 | 保持。最长重试期待双方确认，B3 的积压告警覆盖 |

## 不做和暂缓

- 不做：模型槽位复用 PostgreSQL 连接、发送器多线程、`GET /tasks` 按会议鉴权、真实模型并发测试。
- 上生产前再做：数据保留与清理、回调改 HTTPS、入站 token 轮换。

## 测试记录

- A1（`0250aad`）：`tests/test_sop_v07_model.py` 覆盖 408/429/5xx 保留状态码与有界 `Retry-After`、退避不超过任务截止时间、最后一次重试后抛出。
- A2：新增 `tests/test_sop_v08_rerun.py` 9 例，覆盖重跑成功（截止时间和预算重新计算）、重跑仍失败只发一个 `failed` 事件、`claim()`/`complete()` 两条超时路径、不可重试/重跑关闭/`TASK_LEASE_EXHAUSTED` 直接发布、普通轮不重跑、纪要重跑。`test_sop_v08_notify/postgres/runtime/sender` 中检查已发布失败的用例设 `v08_final_reruns=0`。V0.7 测试未改动，全部通过。
- A2 提交前全量（开本地 PostgreSQL）：`bash .runtime/sop-review-fixes-pg.sh a2` → 599 通过、3 跳过，72.39 秒。

## 未验证项与下一步

- A2 只用假模型验证，重跑用例跑在 SQLite 上。PostgreSQL 下重跑从失败节点的 checkpoint 续跑，走的是租约过期恢复的同一段代码（`TaskRuntime._run`），没有单独的 PostgreSQL 重跑用例。
- 没有在 69 或真实模型上触发过重跑。
- 下一步：B1、B4。
