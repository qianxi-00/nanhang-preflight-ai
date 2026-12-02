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

2026-12-02 续接：上轮停在 B1 的未提交 `execute()` 保护；A1/A2 分别已提交为 `0250aad`、`9c5ff86`。本轮在同一工作树补齐其余实现和回归测试，最终 PostgreSQL 全量回归 748 通过、3 跳过。没有修改原交接快照、旧会话、69 配置或业务数据，没有运行真实模型。

第一期：失败恢复与 worker 稳定性

- [x] A1 模型瞬时错误退避。429、503 等遵守 `Retry-After`（只认秒数，最多 30 秒），否则按 1、2、4、8 秒乘 0.5–1 的随机系数退避，不超过任务剩余时间。`v07_model_retries` 默认 2 改为 4，每次重试记日志。
- [x] A2 收尾任务内部重跑一次。范围是 V0.8 `phase_final=1` 的三类任务，错误可重试且不是 `TASK_LEASE_EXHAUSTED`，实时轮不重跑。`fail()`、`complete()` 和 `claim()` 的超时分支先判断能否重跑：任务回到 `queued`，延迟后可领取，清空开始时间，调用计数清零，失败记录追加到 `plan['reruns']`，不发布事件，不动会议游标。新增 `V08_FINAL_RERUNS=1`、`V08_FINAL_RERUN_DELAY_SECONDS=30`。
- [x] B1 worker 主循环保护。`execute()` 兜住结算异常，只记异常类型和调用栈。调度遇到存储错误时退避；单个会议领取时抛出意外异常，只把该会议冷却 60 秒。失败日志带任务类型。
- [x] B4 `_finish` 的状态不变量不成立时直接以 `INTERNAL_ERROR`（不可重试）失败。`problem_response` 找不到错误文案时兜底，并用测试核对所有错误码都有文案。

第二期：数据库开销、日志与本地压测

- [x] C1 截止时间在本地计算，租约仍在每次写入时校验。等模型槽位的轮询改为 50–500 毫秒退避加抖动。
- [x] C2 每次模型调用记录真实用量和耗时。design.md 写明输入按 UTF-8 字节估算，`tokens` 列是"估算输入加输出预留"。
- [x] C4 API 访问日志（方法、路径、状态码、request_id、meeting_id、耗时，不记请求体）。返回 503 时记录异常类型。
- [x] D1 本地假模型压测：5、10、20 场会议，注入延迟和 429，对比 C1 前后，并验证 `WORKER_CONCURRENCY=4`。合成延迟、事务统计和时延结论见下文。

第三期：对外改动

- [x] B2 ID 长度上限 256 字符，同步 api.md、openapi.json 和契约测试。
- [x] B3 发送器：非 204 时记录最多 300 字节响应体；隔离和 401/403/404 用 ERROR；积压汇总告警；`--status`、`--replay-meeting`；主循环退避重连；runbook 补排队时间、积压和失败统计 SQL。
- [x] C3 网关 400 记录错误的 `type`、`code`、`param`，保留原错误码；格式用 HTTP 替身验证，未向官方网关制造错误。
- [x] C5 compose 验收接收端补 IDL 和 `event_seq` 连续性校验。

收尾

- [x] 给 dev 主会话准备 69 配置建议：`WORKER_CONCURRENCY=4`，`V07_MODEL_GLOBAL=6` 不变，`V07_MODEL_RETRIES` 用新默认值；见文末交接。
- [x] 同步 api.md、design.md、demo-runbook.md，记录测试结果和未验证项，并更新工作索引。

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
- B1/B4：`tests/test_sop_worker_resilience.py`、`tests/test_sop_settlement_invariants.py` 覆盖坏会议冷却、数据库退避恢复、结算/异步 future 异常隔离、四类状态不变量、未知错误文案兜底和错误码表。先复现异常传播及源码行泄露，再改成只记录异常类型与位置。同步 PostgreSQL 竞争测试的扫描替身参数后，阶段全量 `bash .runtime/sop-review-fixes-pg.sh b1-b4-fixed` → 674 通过、3 跳过，89.53 秒（已包含 B2 的 64 个新测试）。
- B2：`tests/test_sop_id_limits.py` 64 例，覆盖两协议的三个 ID、所有已注册 meeting 路径、256/257、四字节 Unicode，以及超长 ID/业务文本不回显；规则 ID 和正文未被顺带收紧。独立 OpenAPI 规范校验通过。
- C1：`tests/test_sop_local_deadline.py` 证明剩余时间随单调时钟推进且不触发 SQL，以及等槽位期间被接管后不会调用模型。原模型重试测试改用完整 claim 和固定单调时钟，仍验证有界退避。
- C2/C3/C4/B3：真实 HTTP 结构化模型替身验证成功及解析失败都记录实际用量、400 只记 `type/code/param`；API 验证方法/路由/状态/请求 ID/会议关联以及 SQL 异常不泄露正文；发送器验证 300 字节读取上限、隔离 ERROR、5 分钟报告节流、会议重放顺序、数据库暂错恢复和无回调配置的 `--status`。
- C5：两入口统一严格 IDL 与序号校验，日期格式依赖移入运行依赖，版本未升级。旧的简化/乱序验收改为完整、有序事件流。`receiver/faults/isolated_receiver/access_logging/model_telemetry` 定向 → 86 通过，5.56 秒。补齐 Compose schema 只读挂载后，用现有本地 Linux 镜像、锁定版本离线 wheel 和同样挂载路径做容器冒烟：接收器启动，首次 `204`、相同事件重放 `204`、缺字段 `400`。这是接收器运行验证，不是整个新镜像的发布验收。
- 最终复核补回归：默认 Uvicorn 配置下可输出 `api_access`；`json_mode` 与 `json_schema` 截断输出仍保留实际用量；负载工具拒绝 `host`、`hostaddr`、`service` 查询参数，并显式固定 loopback `hostaddr`，不受 `PGHOSTADDR` 改写。PostgreSQL 专用重跑用例验证纪要失败后由新 Worker 续跑 checkpoint，已完成的扫描不再调用模型，且只发布一个最终纪要事件。
- 最终环境同步：`uv sync --locked` → 75 个包解析、74 个包检查通过；`uv lock --check --offline` → 通过，没有升级依赖版本。
- 最终全量：Git Bash `bash .runtime/sop-review-fixes-pg.sh final-final` → **748 passed、3 skipped，91.56 秒**，日志 `.runtime/sop-review-fixes/final-final-107.log`。脚本在一次性本地 PG 中运行 `uv run --no-env-file --locked pytest -q -p no:cacheprovider --basetemp=... --tb=short`；3 个跳过仍是需真实文档解析服务的 QA 用例。
- 提交收尾复跑：`bash .runtime/sop-review-fixes-pg.sh handoff-verify` → **748 passed、3 skipped，88.76 秒**，日志 `.runtime/sop-review-fixes/handoff-verify-260.log`。一次性 PostgreSQL 已自动停止；随后只整理提交和补交接文档，未再改行为代码。独立只读规格复核无阻塞发现，另核对了默认 Uvicorn 日志、截断 usage 和 loopback 防绕过三项回归。
- 独立契约校验：`uvx --offline openapi-spec-validator docs/modules/sop_review/openapi.json` → `OK`；`git diff --check` → 通过。测试结束后一次性 PostgreSQL 容器已停止。

## 本地假模型负载结果

`evals/sop_review/v08_load.py` 运行真实 API/队列/Worker/checkpoint/PG advisory slots，模型仅按合成关键词返回结构化结果。没有加载 `StructuredModel` 或发送到外部服务。只允许 loopback 数据库，每次使用随机 schema，结束后清理自身 schema。

- 输入：13 条合成 any 规则，每条 1 个要点；无补录主会覆盖全部，有补录主会覆盖 7 条、补录覆盖剩余 6 条。均走阶段封口及自动纪要，并检查各会议 outbox 类型与序号。
- 延迟：`0.05 × {0.5,1,2,4}` 秒，固定种子随机注入 `5%` 的 `429`，提示退避 `0.05` 秒。原计划提到“按 69 实测分布”，但手头只有任务级时长，没有请求级分布，故使用明确的合成延迟，不冒充官方网关延迟。
- 基线矩阵：`--meetings 5 10 20 --concurrency 2 4 --workers 1`，有/无补录共 12 组，均无失败。优化后同样 12 组均无失败，分别保存在 `.runtime/sop-review-fixes/load-before-c1.json`、`load-after-c1.json`。
- 为补数据库统计对照，在 `.runtime/load-baseline-src` 复制当前源码，只将 runtime 替换为 `9c5ff86` 的版本，经独立 `PYTHONPATH` 运行相同负载工具，不替换工作树文件。20 场、并发 4 的两个场景保存在 `load-before-c1-pg.json`。

| 20 场，单 Worker 并发 4 | 无补录：原 runtime → 优化后 | 有补录：原 runtime → 优化后 |
|---|---:|---:|
| 模型调用（含注入错误） | 354 → 354 | 375 → 375 |
| 注入 429 | 14 → 14 | 15 → 15 |
| PostgreSQL xact_commit 增量 | 10858 → 8154 | 12219 → 9342 |
| SQLAlchemy 事务/模型调用 | 12.771 → 8.777 | 13.499 → 9.429 |
| 纪要 p95（秒） | 39.393 → 42.848 | 35.954 → 48.162 |

提交数下降约 24%，但时延没有稳定改善，不声称吞吐或响应时间已按比例提升。统计包含初始化、调度、监测及 checkpoint 开销；不是“每次模型调用只剩 N 个事务”的直接证明。只有单次采样，受 Windows/Docker/磁盘负载影响。

三 Worker、每 Worker 并发 4、全局模型槽位 6 的 20 场验证（有/无补录）也均无失败：模型峰值均为 `6`，PG 连接峰值分别 `42/41`，纪要 p95 为 `20.991/22.828` 秒，事件数 `40/60`。结果保存在 `load-workers3.json`。这些是同一 Python 进程内的多个 Worker 对象，不能代替多容器长稳压测；PG 进程接管和竞争发送器另由回归用例覆盖。

复现入口（先配置专用本地 `SOP_V07_TEST_POSTGRES`，仅进程环境，不写入仓库）：

```powershell
uv run --no-env-file --locked python -m evals.sop_review.v08_load --meetings 5 10 20 --concurrency 2 4 --workers 1 --delay 0.05 --rate-429 0.05 --output .runtime/sop-load.json
uv run --no-env-file --locked python -m evals.sop_review.v08_load --meetings 20 --concurrency 4 --workers 3 --delay 0.05 --rate-429 0.05 --output .runtime/sop-load-workers3.json
```

本轮本机使用一次性 `postgres:16-alpine` 容器、随机 loopback 端口和进程内生成的密码；测试结束停止容器。没有使用现存业务库或 69。

## 提交索引

实现与回归按职责提交在 `agent/sop-minutes-next`，均为本地提交：

| 提交 | 范围 |
|---|---|
| `0250aad` | A1 模型瞬时错误退避 |
| `9c5ff86` | A2 收尾任务内部重跑 |
| `4a1572c` | B1 worker 异常隔离与存储退避 |
| `bdefd1f` | B4 结算不变量失败与错误文案兜底 |
| `6f4e2e7` | C1 本地单调截止时间与槽位退避 |
| `91360a4` | C2/C3 实际模型用量与有界网关诊断 |
| `775e3b8` | B2 入站及路径 ID 长度限制、契约同步 |
| `47b8c55` | C4 访问日志与存储异常关联 |
| `57f5f92` | B3 发送器积压诊断、重放与断线恢复 |
| `bd26249` | C5 接收器严格事件校验与运行依赖 |
| `221b6a0` | D1 本地假模型负载工具与防绕过回归 |
| `d905052` | A2 PostgreSQL checkpoint 续跑与唯一发布回归 |

## 未验证项与下一步

- 未重建完整正式新镜像，也未启动完整 Compose 栈；已做的容器冒烟只覆盖接收器及 schema 挂载、锁定运行依赖。
- 未做多容器长时间稳定性压测；本机多 Worker 共用模型槽位的结果不能替代真实部署容量验收。C1 证明减少事务量，未证明降低时延。
- 未接入实际日志告警渠道。发送器已产出 `ERROR`，部署方需配置收集和告警。
- 没有在 69 或真实模型上触发重跑，没有测官方网关限额，没有改 69 配置。DeepSeek 官方 key 按量计费，后续容量验证继续只用假模型。
- 真实文档解析器依赖的 3 个 QA 用例仍跳过；本任务未改相关模块。
- 用户通知业务方三个入站 ID 与会议路径 ID 上限 256 字符。已发布失败依然只能重送原事件，内部重跑次数用完后不提供人工重算入口。

## 给 dev 主会话的交接

- 合并和发版由 dev 主会话负责，本任务只在 `agent/sop-minutes-next` 整理提交。
- 建议随发布将 `WORKER_CONCURRENCY=4`，保留 `V07_MODEL_GLOBAL=6`、`V07_MODEL_PER_MEETING=3`。全局模型最大并发仍为 6；注意同库 QA 和其他进程连接数，本机三 Worker 场景 PG 连接峰值为 42。
- `V07_MODEL_RETRIES` 使用新默认值 `4`；V0.8 内部重跑默认 `V08_FINAL_RERUNS=1`、`V08_FINAL_RERUN_DELAY_SECONDS=30`。模型调用预算和重试次数在计划中冻结，只影响新冻结计划；内部重跑上限和延迟在结算时读配置。
- 重建接收器镜像时包含更新后的运行依赖，并使用带 `openapi.json` 只读挂载的 `compose.v08.yaml`。按 runbook 核查 `--status`、回调 `204`、隔离告警和顺序投递；已决定放弃的历史回放会议不重放。
- 本分支不 push、不合并 dev/test/prod/main、不直接部署 69；文档对齐及 `7628384` 的历史运维文件继续另开任务。
