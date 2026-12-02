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

2026-12-02 续接：上轮停在 B1 的未提交 `execute()` 保护；A1/A2 分别已提交为 `0250aad`、`9c5ff86`。随后补齐其余实现并取得 PostgreSQL 全量 748 通过、3 跳过。复核新增的两项 P2 现已修复，包括修复中发现的超时与跨代修复计数边界；最终本地 PostgreSQL 全量 **785 通过、3 跳过**，正式镜像的合成端到端五场景通过，详见文末收口记录。没有修改原交接快照、旧会话、69 配置或业务数据，没有运行真实模型。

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
- [x] B3 发送器：只记录投递元数据，不读取或记录响应正文；这是 2026-12-02 用户要求收紧后的最终约定，取代原 300 字节片段。隔离和 401/403/404 用 ERROR；积压汇总告警；`--status`、`--replay-meeting`；主循环退避重连；runbook 补排队时间、积压和失败统计 SQL。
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
| `a0f3a77` | 失败纪要获得新的有限尝试，保留独立有效内容和成功成品；包含超时、跨代次数及接管回归 |
| `7e0a60e` | 防止业务接收端回显进入发送器日志，覆盖不读取/关闭及顺序重放 |

## 未验证项与下一步

- 正式 Dockerfile 与完整隔离 Compose 合成验收已补齐，见文末；没有验证生产镜像发布、宿主入站端口或真实业务接收端。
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

## 2026-12-02 最终复核：两项 P2 的历史发现

以下保留 `4733f02` 时的反例和判断；两项现已关闭，以后文“收口结果”为当前状态。

复核对象为 `4bc579d...4733f02` 的全部修复，规范与方案两个角度分别独立只读审查，主会话另做调用链核查和本地验证。未发现新增 P0/P1 的证据，但不能确认“已发现的问题全部闭环”。本次未修改行为代码、提交、部署或调用真实模型。

**P2 / 方案落实：部分纪要失败会缓存失败结果，内部重跑无法恢复。** `modules/meeting_minutes/v07.py:663` 把含有 `remaining_issues` 的提取结果写入 memo，`:666` 才抛出可重试错误。`modules/sop_review/v07_queue.py:117` 重新排队时保留全部产物及 checkpoint；`platform/sop_v07_runtime.py:95` 又直接返回同键缓存。因此新预算不能用于重新修复这一批失败内容，默认只增加 30 秒等待，然后发布最终失败。此项不是已接受的“再试一次也可能失败”：在该路径中，模型即使恢复也没有再次被调用的机会。

合成反例使用真实 API、SQLite Store、Worker、Queue、TaskRuntime 和纪要图：纪要扫描及回读返回无法逐字验证的问句引文，有限修复失败后任务为 `queued`；将模型替身改为合法响应，换新 Worker 领取相同任务，仍以 `INVALID_EVIDENCE` 失败，纪要模型调用数 `3 → 3`。相同正确替身在新会议的任务上成功。该任务仍只发布一个最终事件，未发现重复发布或错误内容成功落库。PostgreSQL 的同键 memo 与失败节点 checkpoint 续跑也保留该缺口，后者本次为静态核对；现有 PostgreSQL 重跑回归是在模型返回前抛错，未覆盖已缓存失败诊断的分支。

修复应让未通过校验的纪要工作及依赖状态在内部重跑时真正获得新的有限修复机会，保留已验证的独立结果。仅不缓存 `extracted` 不够，上游扫描、草稿和修复状态同样会重放原失败。需补实际 Worker 路径的 SQLite/PostgreSQL 回归，覆盖首次语义失败、同任务模型恢复后成功、唯一事件及总重跑次数上限。

**P2 / 规范判断：接收端回显可能把业务原文写进日志。** `app/v08_sender.py:102` 直接记录非 `204` 响应前 300 字节，接收端若返回带 `input` 的校验详情，原文会进入 `delivery_quarantined` 日志。合成 HTTP 替身返回 `422` 和 `SYNTHETIC_PRIVATE_ECHO`，该标记确实出现在日志中；长度限制与转义只约束大小和格式，不提供脱敏。这符合已确认 B3 的响应片段要求，但与 design.md 数据边界的日志限制存在冲突，因此属于安全判断项，不冒称硬性规格违背。建议默认只记录白名单诊断字段或经明确脱敏的内容，同步修正文档并补回显不泄露测试。

本次验证：

- Git Bash `bash .runtime/sop-review-fixes-pg.sh final-review` → **748 passed、3 skipped，84.44 秒**；日志 `.runtime/sop-review-fixes/final-review-1981.log`。使用一次性本地 PostgreSQL，结束后容器已停止。3 个跳过仍依赖真实文档解析服务。
- `uv lock --check --offline` → 75 packages，通过；`uvx --offline openapi-spec-validator docs/modules/sop_review/openapi.json` → `OK`；修复范围 `git diff --check 4bc579d...HEAD` 通过。
- `uv run --no-env-file --locked python .runtime/sop-review-fixes/final-review-repro.py` → 反例确认：首次排队、重跑失败、调用数 `3/3`、记录重跑一次、最终事件一个、正确替身的新任务成功、响应回显进入日志。脚本仅用合成数据，本机 `.runtime` 留存，未加入提交。

其余 A1、B1/B4、B2、C1/C2/C3/C4、B3 的顺序/重连/重放、C5 已按原方案检查，未发现其他可确认缺口。完整镜像/Compose 验收、实际告警接入、多容器长稳及内部重跑耗尽后无人工重算入口，仍按原交接边界保留，不能从本地测试推导为生产验收通过。下一步先处理上述两项，再复核闭环。

2026-12-02 按用户要求补写 [后续 Agent 开发交接](../handoffs/sop-review-fixes-20261202.md)，随后与本次 P2 修复一并整理提交。交接现在记录已关闭问题、可复现验证及发布边界。

## 2026-12-02 两项 P2 收口计划

用户要求继续修完两项已复现缺陷，使用假模型完成回归与端到端验证，并提交修复及现有交接文档，保持本分支工作树干净。原先响应片段要求收紧为默认不读取或记录任何响应正文；不新增入站接口、不改变最终发布及会议顺序。

- [x] 用真实 API、Worker、Queue、TaskRuntime 和纪要图补 SQLite/PostgreSQL 确定性回归，先确认旧代码失败。覆盖失败诊断已经缓存、模型恢复后同任务成功、持续失败耗尽后唯一失败事件、独立有效产物复用和租约 fencing。
- [x] 纪要图及依赖聚合状态按每次内部重跑的 `len(plan.reruns)` 隔离，包含先缓存失败诊断再超时的情况；只复用验证通过且依赖一致的窗口/议题，以及完整成功文档。普通传输失败的重跑也换代并复用已验证内容，同代租约接管继续恢复 checkpoint；不删除冻结输入、旧产物或失败记录，不放松证据校验。
- [x] sender 去掉响应正文诊断，保留事件/会议/HTTP 状态和投递状态；合成转写、纪要、凭据回显不进入日志，大响应零读取且关闭，顺序、隔离、积压、重放和断线恢复通过回归。
- [x] 定向回归、本地 PostgreSQL 全量、正式镜像构建与隔离网络端到端测试通过。真实 HTTP API、独立 worker/sender、严格接收器和本地假模型网关只使用合成数据与本次隔离环境；未访问付费模型或业务接收端。正式日志/恢复约定、交接和索引同步。

## 2026-12-02 收口结果

**P2-1 已修复。** `TaskRuntime.memo` 支持仅缓存验证通过的结果。纪要失败图、扫描聚合、草稿、检查及修复状态按内部重跑代次隔离；验证窗口和依赖哈希相同的议题可跨代复用，包含后续 repair/extract 才修好的独立议题。完整成功文档在 assemble 内保存到 `verified/document`，入口优先复用，成功成品在最终 checkpoint 或结算失败后也不重新生成时间。两项独立 review 在中途指出的边界也已修复：

- 失败诊断保存后若遇 `TASK_DEADLINE`，不能只按语义错误码递增代次；现在每次内部重跑均换代。同代租约恢复不增加代次。回归同时断言 `plan.reruns.error_code=TASK_DEADLINE` 与过期租约的 attempt outcome 为 `LEASE_EXPIRED`，没有改变原队列记录语义。
- 复用前代修好窗口时，`scan_repair_used` 只在 `repair_generation` 与本代一致时才累计，避免扣掉新代后续窗口的修复机会。同代部分落库后存储断开/租约接管仍恢复已用次数，首窗不重复扫描或修复；新代后窗能获得自己的有限回读。

`tests/test_sop_minutes_semantic_rerun.py` 覆盖 SQLite/PostgreSQL，首次失败后恢复成功、持续失败耗尽、失败诊断缓存后截止超时、成功文档落库后超时、成功 checkpoint 接管、旧租约写入/结算拒绝、独立原始/修复后议题与扫描窗口复用，以及窗口修复计数的同代恢复/跨代重置。测试未放宽证据校验，同 task ID、冻结计划、总次数上限、唯一最终事件保持。

**P2-2 已修复。** sender 不读取响应正文，不记录任意 message 或未知字段；仅保留投递元数据。`test_sop_sender_operations.py` 覆盖 `200/302/400/401/403/422` 隔离、网络错误及 `408/425/429/5xx` 重试、转写/纪要/token 回显不泄露，以及 2 MiB 响应零读取和关闭。会议内顺序、手动重放、隔离 ERROR、积压检查、存储重连未改变。design.md 与 runbook 已替换旧片段约定。

### 回归证据

均在本机合成数据与一次性 PostgreSQL 上完成；下列 `.runtime` 日志不随 Git 提交，正式测试和 E2E 工具随分支提交。

| 阶段 | 命令/日志 | 结果 |
|---|---|---|
| 失败缓存初始反例 | `bash .runtime/sop-review-fixes-pg.sh p2-minutes-red tests/test_sop_minutes_semantic_rerun.py` | SQLite/PG 共 4 项按预期失败，恢复仍失败或调用数不增 |
| 超时旁路反例 | 同 runner，标签 `p2-timeout-red`，选择 `-k deadline` | 6 项按预期失败 |
| 成功文档跨代反例 | 同 runner，标签 `p2-document-red`，选择 `-k completed_minutes` | 2 项按预期失败，生成时间不一致 |
| 跨代修复次数反例 | `uv run --no-env-file --locked pytest -q -p no:cacheprovider --basetemp=.runtime/p2-scan-budget-red tests/test_sop_minutes_semantic_rerun.py -k 'new_attempt_budget and sqlite' --tb=short` | 1 项按预期失败，后窗没有新回读机会 |
| 最终扩展定向 | `bash .runtime/sop-review-fixes-pg.sh p2-boundaries-final`，附上述恢复/发送/不变量/时限 9 个测试文件；日志 `p2-boundaries-final-953.log` | **89 passed，60.59 秒** |
| 最终全量 | `bash .runtime/sop-review-fixes-pg.sh p2-closure-full`；日志 `p2-closure-full-1918.log` | **785 passed、3 skipped，133.20 秒**；3 个跳过依赖真实文档解析服务 |
| 契约与仓库检查 | `uv lock --check --offline`、`uvx --offline openapi-spec-validator docs/modules/sop_review/openapi.json`、`git diff --check` | 75 packages；OpenAPI `OK`；无空白错误 |

sender 的独立红灯先确认回显泄露及读取行为，再去掉响应读取；相关扩展集合 149 项通过。两位独立只读复核分别核对规格与实现边界；发现项均按以上反例修复，没有留下已确认的 P0/P1/P2。结论限于已审代码和本地验收范围。

### 正式镜像与端到端证据

入口：`python evals/sop_review/v08_synthetic_e2e.py --timeout 90`，仅标准库驱动，无 pytest 开发依赖。最终修正后的源码指纹 `b9a2305c1dc46582a9f61c1048862bd9a620ad5afae5e9b553c61f5e1f1925bc`，正式镜像 `sha256:e314ff9b50842b4cd4993d5cec97aeef08fc44816b7baf6ee84883f4813aaed7`；报告 `.runtime/sop-synthetic-20261202115400-62bdd9db/report.json`，详细证据见同目录 `meeting-evidence.json`、`processes.log`、`build.log` 和 `cleanup.log`。

| 场景 | 最终结果 | 唯一事件 |
|---|---|---:|
| 无补录自动纪要 | succeeded | 2 |
| 有遗漏后显式跳过补录 | succeeded | 2 |
| 补录 live、最终封口、自动纪要 | succeeded | 4 |
| `INVALID_EVIDENCE` 后同 task 重排队，重启 Worker 并恢复网关 | succeeded；一次重跑，失败窗口重读、有效 coverage 复用 | 2 |
| 持续 `INVALID_EVIDENCE` | 两次尝试后唯一 failed minutes.final，不含 result | 2 |

共 35 次本地假网关 HTTP 请求（含 2 次 json_schema 能力探测），12 条有序唯一回调；每条与 GET 对象逐字段一致，HTTP 重放 `204` 且 inbox 无重复，错误凭证 `401`、无效事件 `400`，PostgreSQL outbox 全部 `confirmed`。本次网络全部 internal、零宿主发布端口、无外部模型/业务接收端，报告确认容器、网络、PG 卷和唯一镜像 tag 全部清理。修复中途的两个完整 Compose 运行也通过，但最终结论以本次最新源码验收为准。

本机 `uv run` 启动 E2E 标准库驱动时曾在 OpenSSL / Docker 子进程遇到 Windows 权限错误，均在创建容器前停止；改用系统 `python` 后完整验收通过，未改权限或业务代码。完整原始失败报告分别留在 `.runtime/sop-synthetic-20261202114918-abb67e77/` 和 `.runtime/sop-synthetic-20261202115158-78092b7d/`。早期端口映射和 projection 驱动问题已在工具修正，历史材料见 `.runtime/v08-synthetic-e2e-plan.md`。

后续仍由 dev 主会话完成合入、镜像发布、实际告警接入和部署验收；真实模型质量、官方网关限额、多容器长稳、宿主端口发布与真实业务后端不在本次合成验收结论内。仍不新增人工重算入口，已发布失败不能重新计算。以上是已定范围和部署边界，不再遗留本次已确认的两个代码缺陷。
