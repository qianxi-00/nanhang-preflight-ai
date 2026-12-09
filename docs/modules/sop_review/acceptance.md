# V0.8.0 SOP 分阶段识别与纪要验收表

> 本表定义 V0.8.0 设计合同的确定性验收和实施后验证，不代表现有 V0.7 运行时已通过或支持这些行为。协议版本差异见 [设计 §1.2](design.md#12-080-相对原需求和现行运行时的明确变更)；机器接口以 [V0.8.0 OpenAPI](openapi.json) 为准，后端接收与事件路由要求见[结果接收手册](backend-result-receiver.md)。历史 V0.7 回放数据是既有实现记录，不得冒充 0.8.0 验收结果。

## 1. 需求和实现边界核对

| 检查 | 通过条件 |
|---|---|
| 权威来源 | 逐项复核本仓库最新 [V0.7 需求原件](../../需求文档/航前协作需求规格说明书V0.7.docx) §2.2.2(3–5)、模型触发/输入/输出表、§2.3.2(1、4–7)、§3.1.3.3–3.1.3.4、§3.2.3.1–3.2.3.3 及 [设计 §1.1](design.md#11-需求来源与优先级) 已确认边界。 |
| 来源语义区分 | 早期图示中的 10 分钟建议不替换当前可配置的 50段/300秒主会和 5段/30秒补录参数；V0.8.0 补录识别明确隔离主会原文，只有全场纪要才能读全部阶段。原型（`docs/原型/`）仅支持 UI 交互定位，不作为语义判定来源。 |
| 当前运行差异 | 审查 `sop_v07.py`、`v07_api.py`、`v07_review.py`、`v07_worker.py`、`v07_queue.py` 对照 [设计 §1.2](design.md#12-080-相对原需求和现行运行时的明确变更)；全链路实测见[统一集成验收记录](../../ai-work/tasks/unified-dev-integration.md)与[审查修复记录](../../ai-work/tasks/review-fixes-20261203.md)。 |
| 改动范围 | 0.8.0 运行时、IDL 和 Apifox 评审分支用于测试联调，业务语义盲评与生产验收单独登记。 |

## 2. V0.8.0 合同静态检查

| 检查 | 通过条件 |
|---|---|
| 四入站 + 一回调 | 仅列四条算法入站路径：`POST /api/v1/sop/meetings/start`、`POST /api/v1/sop/transcripts`、`POST /api/v1/sop/meetings/{meeting_id}/minutes/generate`、`GET /api/v1/sop/tasks/{task_id}`；唯一出站为 `POST /api/v1/sop-provider/task-results`。主会封口独立 `/main/end` 已移除。GET 只用于补偿/排障/对账，不作为正常进度轮询。 |
| 会议元数据 | `meetings/start` 必须接收并冻结完整本场规则及 `meeting_info.flight_no`、`flight_date`；后者为合法日期。`departure`、`arrival`、`aircraft_type`、`crew_leader_name`、`crew_leader_employee_no`、`department` 可选。开始时不要求 `duration_seconds` 或 `supplement_used`。纪要输出的 `supplement_used` 按已封口阶段派生，可靠时长才输出 `duration_seconds`。 |
| 人工纪要入口 | `minutes/generate` 的请求仅 `{ "supplement_used": false }`；只允许不完整主会且业务后端明确跳过补录时调用。metadata 已在会议创建时冻结，不允许人工请求覆盖；存在补录或补录正在进行时拒绝该调用。 |
| 转写与封口 | 任一阶段最后一个含数据批可 `is_final=true`，或此前已持久收到阶段文本后，以空 `segments: []` 的新幂等批封口；空首批、序号缺口、冲突重放、封口后非精确写入拒绝。接收回执仅表示已持久化。主会和补录封口均自动受理本阶段 final review，不另调用主会结束接口。 |
| 阶段输出 | 所有 final review（含全场纪要终审）`phase_final=true`；`coverage_rate` 仅在 `phase_final=true` 时存在。两阶段普通 live 均无 `coverage_rate`/百分比。主会普通 live 只做算法内部识别，不能被业务查询、前端读取或回调；补录普通 live 可通过 callback 返回不带覆盖率的累计全规则/逐点快照，业务页面只更新主会原遗漏范围内的逐点/规则完成状态。 |
| 自动纪要与链接 ID | 主会封口后仅在全快照 `100%` 且从未开启补录时同事务自动入队 minutes；不完整主会本身不自动排纪要，跳过补录须由后端调用唯一手动入口。每次成功补录封口末检都自动入队纪要，即使仍有遗漏。自动 minutes task 已创建时，其前序封口终态携带 `next_minutes_task_id`；其余情况省略。 |
| 证据与输入隔离 | main final 仅依据主会封口全阶段已确认 ASR，并仅检查主会累计 baseline 尚缺点；supplement 仅依据补录全阶段已确认 ASR，仅覆盖主会原 `omitted_rule_ids` 中仍缺点。可向补录模型提供结构化主会 baseline/继承证据地址，但绝不把任何主会 transcript 原文放进补录识别上下文。阶段封口不重判已覆盖点；全场纪要可以重审/修正所有规则及此前 covered 结论。证据 origin/phase 始终指回真实原文，不可改写。 |
| 回调 envelope | `TaskResultEvent` 固定 `schema_version="1"`、必传 `event_type`、稳定 `event_id`、meeting 内 `event_seq`、`task`。`event_type` 仅为 `main.final`、`supplement.live`、`supplement.final`、`minutes.final`，由业务任务阶段路由；失败 task 无 `result` 时也必须依赖事件类型分流。`task` 与 GET 补查的任务终态逐字段一致；只推公开终态，不推 queued/running 或主会内部 live。发送端对重试保留同 event ID/seq/body；接收端持久去重、顺序校验及业务更新后才 `204`。 |

## 3. V0.8.0 设计实施后的确定性测试

使用合成会议、冻结的规则/模型/schema 版本、可控 PostgreSQL 时钟、可计数模型替身、callback 接收模拟器及 worker 故障注入。每例验证 API、模型上下文/调用次数、任务与 phase 状态、数据库游标/版本、证据原址、自动队列、outbox 和接收方排序；验证证据与回归结果见[统一集成验收记录](../../ai-work/tasks/unified-dev-integration.md)与[审查修复记录](../../ai-work/tasks/review-fixes-20261203.md)。

| 用例 | 必须断言 |
|---|---|
| 会议创建元数据 | 缺少/非法 flight_no 或 flight_date 被创建接口拒绝；可选字段缺席可受理。自动 minutes 使用冻结会议元数据；手动请求不能覆盖。只在依据可靠时长来源时才输出 duration_seconds，supplement_used 与封口阶段一致。 |
| 封口两种方式 | 主会、补录各覆盖“最终批携带尾段”和“已收文本后的空封口标记”；确认 `is_final=true` 同事务排入正确 phase-final task。空首批、重复 batch 内容冲突、序号跳跃、封口后新增均拒绝；同内容精确重放幂等。 |
| 收稿与 seal race | 尾段未确认/缺号不封口、不创建最终结果。主会封口直接吸收并中止同会未完成 `MAIN_LIVE` 任务（标为 `absorbed`）；补录封口吸收同阶段未完成补录排队轮，按 OpenAPI 0.8.0 `TaskFailed` 契约结算并同事务发布终态 `supplement.live`（`status="failed"`、`error_code="SUPERSEDED_BY_FINAL"`、`retryable=false`）outbox 事件，随后执行末检。`MAIN_FINAL` 时限 `120` 秒且默认保留 `1` 次内部重跑（`sop.main_final_reruns=1`）；若耗尽后仍以 `failed` 且 `retryable=true` 结束且 `main_baseline` 为空，后端重放同一主会最终批（或空封口重放批，无需新增接口）将自动新建 `MAIN_FINAL` 任务并返回 `ack="accepted"` 与新 `review_task_id`，其余重放仍保持 `ack="duplicate"`。`SUPPLEMENT_FINAL`（`300` 秒）与 `minutes`（`600` 秒）保留 `1` 次内部重跑。前轮失败、模型超时、发布前崩溃不推进已审游标、不漏数据。 |
| 主会 live 隐藏 | 达 50 未审段或最早未审段达到 300 秒之一触发内部轮；内部结果不可 GET、callback、前端读取，且无覆盖率。增加 49/50 段、299/300 秒边界、首次 `received_at`、无新稿定时唤醒、重复回执不重置、空闲无稿不触发；并覆盖累计优先、超限按 10 段重叠回退尾窗及单调不撤销逻辑。 |
| 补录 live | 达 5 段或最早未审段达到 30 秒之一触发；上下边界 4/5 和 29/30 覆盖；回调可返回不带覆盖率的累计全规则/逐点快照，但业务页面只更新主会原遗漏范围内的勾选状态，无覆盖率/百分比。任务成功后可 callback 指定结果更新。 |
| 主会 final 候选 | 封口读取主会全序号已确认文本，候选只包括主会累积仍未覆盖点；测试 `any` 规则某点已 covered、其他点缺失，final 不得重判任何已覆盖点。末检完整计算遗漏清单和封口 rate。没有遗漏时同事务自动唯一创建纪要任务并在封口终态返回 next_minutes_task_id；结果失败不自动排纪要。 |
| 补录隔离和候选 | 构造主会遗漏 A/B，主会已有 covered C。补录模型 spy 的输入包含全部补录已确认文本、A/B 仍缺候选、允许的结构化 baseline 与继承证据引用，但不含任何主会 transcript 文本。C 或原遗漏以外规则均不入补录候选；封口复用已覆盖继承项、只重判仍缺点，包含新证据来源 phase=`supplement`。成功封口无遗漏/仍有遗漏两种结果均自动且仅自动创建一次纪要任务。 |
| seal 不得全量复审 | 对此前 covered 的点构造补充文本中的相反/更正表达，阶段 final 仍不调该点重判，不撤销原证据；断言仅纪要全场终审可按全部原文纠正。 |
| skip 对 supplement 并发 | 同时提交 `{supplement_used:false}` minutes 和第一条 supplement batch，以 meeting 行锁/事务 disposition 唯一决定胜出者：skip 先提交则后来的补录拒绝，补录先提交则人工纪要拒绝。并发重试、服务重启、重复请求均不允许双建 minutes；补录成功封口之后只有自动分钟任务。 |
| 全场纪要全量复核 | 分别构造：主会遗漏但主会原文可纠正、主会 covered 但应撤销、补录实际命中、最后仍缺、`all` 跨阶段满足、其他事项。纪要独立读所有阶段封口全文和全部原规则/点，不限于主会遗漏；同一最终版本原子产出公开字段 `final_sop_coverage`、纪要；reconciliation 作为内部审计数据，不是公开结果字段。蓝色依据必须源于 main，绿色源于真实 supplement，红色由终审仍缺派生，不能复制旧遗漏清单。 |
| rate/结果字段 | `phase_final=false` 的补录输出和任何主会 live 都无 `coverage_rate`；主会/补录 sealed 结果和纪要 `phase_final=true` 且包含正确 coverage。失败和业务 uncovered 分别表示任务失败与已完成判定；失败不能覆盖最近有效结果。 |
| 回调与 outbox 原子性 | 任务终态、阶段游标、符合条件的 minutes task、next_minutes_task_id 和 callback outbox event 同事务提交；模拟事务回滚均不可见，提交后 signal 立即触发 dispatcher，signal 丢失由扫描恢复。minutes 执行不等待 callback 204，任何回调错误不得重跑模型或回滚结果。 |
| 事件有序投递 | 每 meeting `event_seq` 严格递增且持久唯一，不同会议可并行；同会议较新事件不得越过 `pending`/`sending` 状态的前序事件。默认仅接收方返回 `2xx`（含 `204`）视为送达确认；需要把幂等重复 `409` 当确认的后端须通过 `SOP_RESULT_SUCCESS_CODES` 显式配置（默认 `409` 进入 `quarantined`，避免保序跳号被静默确认）。永久错误被隔离（`quarantined`）时记 ERROR 告警并可人工重放，但不再永久阻塞同会议后续事件（放行后续事件时记录 WARNING 告警）。模拟 204 前崩溃、连接失败、超时、408/429/5xx、显式配置 409 幂等重复、重复 event_id、同 ID 异文、乱序/跳号、鉴权/永久 schema 失败和进程重启；重试保持 event_id/seq/type/task body，成功 204 前后端须已持久去重/顺序检查/业务更新。验证四种 event_type 分别匹配 main final、supplement live/final、minutes final；尤其失败 task 没有 result 时仍按 envelope event_type 路由，不能从 kind 或 result 猜 phase。旧事件不能回写新视图。 |
| 全历史与窗口计划 | 使用规则发言顺序交错、跨窗问答、远距补答、代词、否定/条件/更正，验证动态 `sopStage` 优先（回退 `itemCategory`、单组上限 `8` 要点）并行分组、累计优先与超限尾窗回退（主会重叠 `10` 段、补录重叠 `2` 段），以及默认输入预算 `112000`、输出上限 `16384`、切窗重叠 `2` 个切片；核对片段原址与偏移、重复窗口去重。移除单任务 token 上限并按 `min(400, max(160, 4*points+40))` 动态估算每任务调用上限（`sop.max_task_calls_cap` 可调）。无法全读时任务失败，不得截断、摘要冒充原文或发部分 reducer 结果。 |
| 故障恢复与限流 | 验证 `ordered_parallel` + `TaskRuntime.memo` 工作键恰好一次、恢复已验 artifact、checkpoint 仅引用/游标/预算；过期 lease worker 不能发布，心跳异常触发取消信号中止在途执行。模型调用并发支持按会议与全局双层信号量限流，检查多 worker 共享限制。日志无全文、完整 prompt、凭证或人员身份。 |
| 纪要两阶段路由起草 | 验证 `minutes_route -> parallel minutes_draft -> assemble` 两阶段 Map-Reduce 流水线，以及注入无效结构、错误段号、跨阶段证据、伪引文、未锚定事实、缺要点时的定向校验重试（`minutes_route` / `minutes_draft` 各最多 3 次重试，草稿重试携带 `previous_output` 且超窗先裁剪它；超限多窗切分起草、不使用 128 字符截断）。草稿重试耗尽、重试超窗或触及软调用预算时输出基于必需锚点摘录的确定性降级块并写入 `summary.degraded=true`；真实证据不足为成功 uncovered。QA、原文未答问题、纠正、案例及其他事项必须能回到具体来源。 |

### 集成源码中的证据质量回归

下列用例对应 `dev@1f9ca2c`。验收先看逐点判定、证据段和原句，再看规则覆盖率。回放配置与真实模型评测记录可在[本地集成记录](http://192.168.16.90:8888/caoke/nanhang-preflight-ai/-/blob/1f9ca2c00aacd0bc1b6b62bca0c49570f4f80372/docs/ai-work/tasks/local-dev-integration.md)核对。

| 场景 | 应观察到的行为 | 固定版本测试 |
|---|---|---|
| 同游标封口、补录输入隔离 | 有缺点时用同阶段锁定原文再检查。补录 `all` 可携带已覆盖兄弟点的段址，新增覆盖必须引用补录。 | [三条业务路径](http://192.168.16.90:8888/caoke/nanhang-preflight-ai/-/blob/1f9ca2c00aacd0bc1b6b62bca0c49570f4f80372/tests/test_sop_v08_runtime.py) · [补录上下文](http://192.168.16.90:8888/caoke/nanhang-preflight-ai/-/blob/1f9ca2c00aacd0bc1b6b62bca0c49570f4f80372/tests/test_sop_v08_supplement_quality.py) |
| 全场终审出现冲突 | 每个候选组有一条处置，共享段需选中具体原句。撤销须说明缺失条件或引用后续更正；覆盖必须有正证，已覆盖的装具冲突点同时给出检查和全程保持的依据。技术校验修复后仍失败，保留原有效结果。 | [逐点裁决](http://192.168.16.90:8888/caoke/nanhang-preflight-ai/-/blob/1f9ca2c00aacd0bc1b6b62bca0c49570f4f80372/tests/test_sop_v08_final_evidence.py) · [Worker 接线](http://192.168.16.90:8888/caoke/nanhang-preflight-ai/-/blob/1f9ca2c00aacd0bc1b6b62bca0c49570f4f80372/tests/test_sop_v08_final_worker.py) |
| 纪要问答与摘录 | 检查可见切片、同段问句定位、无答复问题、多轮问答时序与 `turn.evidence` 严格归属、`case` 未展开标注、超预算多窗分片不截断，以及正文引用与最终证据对齐。 | [正文对齐](http://192.168.16.90:8888/caoke/nanhang-preflight-ai/-/blob/1f9ca2c00aacd0bc1b6b62bca0c49570f4f80372/tests/test_sop_v08_minutes_alignment.py) · [纪要质量](http://192.168.16.90:8888/caoke/nanhang-preflight-ai/-/blob/1f9ca2c00aacd0bc1b6b62bca0c49570f4f80372/tests/test_sop_v08_minutes_quality.py) |
| 任务成功与回调送达 | 注入提交后通知失败，检查已提交的任务和 outbox。Sender 扫描重发原事件，终态 GET 对应事件中的同一份任务。 | [通知故障](http://192.168.16.90:8888/caoke/nanhang-preflight-ai/-/blob/1f9ca2c00aacd0bc1b6b62bca0c49570f4f80372/tests/test_sop_v08_notify.py) · [投递](http://192.168.16.90:8888/caoke/nanhang-preflight-ai/-/blob/1f9ca2c00aacd0bc1b6b62bca0c49570f4f80372/tests/test_sop_v08_sender.py) |

## 4. 与历史实现记录、真实模型及生产验收区分

- 早期 V0.7 paced replay 历史记录（归档于 Git 历史）只表明旧实现回放，不是 V0.8.0 的通过证据，也不证明阶段隔离、自动纪要、transactional outbox 或新 metadata 行为已运行。
- 确定性合成回放通过只证明协议状态机、规则/证据一致性和故障处理。真实模型质量需要另用业务批准的脱敏样本和获准模型，盲标确认分阶段漏项召回、误覆盖、证据定位、全场纠错、补录来源归属、QA/案例事实准确性，并公开样本范围、分母、版本和限制；不得把历史 `5/13` 解释为目标模型指标。
- 生产验收另行测量主会封口从收到最终已确认 ASR 到遗漏结果可用、补录勾选时延、纪要结束到图二图三一致可用、callback 204 和重试恢复、P50/P95、峰值吞吐、token/计费、超时及故障数。并发档先按每会议 10、全局 20 初值验证后签收；模型、样本授权、留存期限、SLO、成本门槛、重试/告警责任由业务方与服务方另行确认。
- 交付记录必须明确列出实际运行命令、结果、跳过/未验证项、环境/模型/schema 版本、样本授权和下一步；不得把未运行项写成通过。