# V0.8.0 分阶段 SOP 识别与协作纪要设计

> **源码基线**　对应当前 `dev` 分支的 V0.8.0 实现，已合并动态分组（`sopStage` 优先、8 点上限）、单调审查、120 秒 `MAIN_FINAL` 时限（1 次内部重跑）与两阶段 Map-Reduce 纪要改造。§1.2 的左列保留历史 V0.7 对比。[审查修复记录](../../ai-work/tasks/review-fixes-20261203.md) · [统一集成记录](../../ai-work/tasks/unified-dev-integration.md)

业务后端提供本次会议的规则、元数据和已确认 ASR，持有业务原件并负责正式归档。算法 API 保存输入并排队。Worker 先判覆盖，后写纪要。Sender 负责把已经提交的公开结果交回业务后端。下图中的 PostgreSQL 是算法运行库。

```mermaid
flowchart TD
    B["业务后端"] -->|"规则快照、元数据、分批转写"| A["FastAPI / SopService"]
    A -->|"事务收稿、排任务"| DB[("算法 PostgreSQL")]
    DB -->|"同一会议的队首任务"| W["Worker / Queue"]
    W --> R["sop_review：阶段识别与终审"]
    W --> M["meeting_minutes：纪要正文"]
    R -->|"最终覆盖与证据"| M
    R --> T["TaskRuntime / StructuredModel"]
    M --> T
    T -->|"有预算的结构化请求"| L["获准模型"]
    W -->|"任务结果、后继任务、outbox"| DB
    DB -->|"待确认事件"| S["Sender"]
    S -->|"按会议顺序 POST"| B
```

阅读顺序按问题划分。§3 说明业务何时进入下一阶段，§4 说明模型实际能读到哪些段和要点，§5 说明终审怎样保留或撤销旧证据，以及正文如何引用最终结果。§6 给出从 `task_id` 追查运行状态的路径。

## 1. 来源、效力与变更边界

### 1.1 需求来源与优先级

| 来源 | 相关锚点 | 本稿采用方式 |
|---|---|---|
| [V0.7 需求原件](../../需求文档/航前协作需求规格说明书V0.7.docx) | §2.2.2 轮次/触发/输入输出表；§2.3.2 纪要展示规则；§3.1.3.3–3.1.3.4；§3.2.3.1–3.2.3.3 | 采用“冻结快照—主会识别—补录识别—会末独立全量终审与纪要”的业务骨架：主会全覆盖自动进纪要，否则展示原遗漏并由补录更新勾选；按风险、事项类别、配置顺序排原遗漏；§2.3.2 区分主会纠错 A（蓝）、补录实讲 B（绿）、仍遗漏 C（红）。0.8.0 明确补录识别不混入主会原文，仅全场纪要终审可跨阶段重审所有规则。 |
| [iPad 原型](../../原型/ipad端.html) · [后台原型](../../原型/后台.html) | 原型组件与交互 | 用于说明 UI 的主会结束、遗漏清单、事项类别（`itemCategory`）规则配置与纪要入口，不是覆盖语义、回调或模型输入的判定依据。 |
| [已确认项目边界](../../ai-work/memory/sop-boundaries.md)、[静态规则快照](../../静态SOP.json) | 全文会后复核；权威输入与保留边界 | 整场纪要必须独立重审主会与补录，不以阶段结论代替原文。当前导出有 13 条启用规则、43 个识别点、`coverageMode=any`；这些只是当前规则数据，不限制接口支持其他规则模式。 |
| 历史 V0.7 路径（与 V0.8 共用文件） | [转写契约](../../../src/preflight_ai/contracts/sop_v07.py)、[路由](../../../src/preflight_ai/app/v07_api.py)、[阶段审查](../../../src/preflight_ai/modules/sop_review/v07_review.py)、[Worker](../../../src/preflight_ai/app/v07_worker.py)、[任务结算](../../../src/preflight_ai/modules/sop_review/v07_queue.py) | 同一代码库按 `SOP_PROTOCOL` 装配对应版本。§1.2 对比两个版本。 |

> 历史注记：早期 V0.2 需求文件已由本仓最新 [V0.7 需求规格说明书](../../需求文档/航前协作需求规格说明书V0.7.docx) 替代并归档于 Git 历史；原图中的 10 分钟示例建议不替换当前可配置的主会（50 段/300 秒）与补录（5 段/30 秒）窗口参数。

### 1.2 0.8.0 相对原需求和现行运行时的明确变更

| 主题 | V0.2 / V0.7 需求或现行 V0.7 运行时 | 0.8.0 设计合同 |
|---|---|---|
| 主会封口 | 当前 `TranscriptBatch` 只允许补录批次 `is_final=true`；主会由独立 `POST /meetings/{meeting_id}/main/end` 封口。 | 主会与补录统一由 `POST /transcripts` 上的 `is_final=true` 封口。尾段数据可在该批中；已收到文本后也允许空 `segments: []` 最终标记。删除 `/main/end` 路由。 |
| 主会实时结果与覆盖率 | 当前存在 `MAIN_LIVE` 后台识别任务，但 `GET` 状态对该类任务返回 `404 TASK_NOT_FOUND`（[任务状态过滤](../../../src/preflight_ai/modules/sop_review/v07_service.py#L250-L254)）；不过现行 `_assemble` 对普通 live 也计算 `coverage_rate`（[覆盖率组装](../../../src/preflight_ai/modules/sop_review/v07_review.py#L412-L448)），补录 live 任务也可查询；V0.7 旧需求只明确不展示主会预检给 iPad。 | 主会实时识别严格内部使用：不供前端/业务结果页读取、不回调、不产生或输出覆盖率/百分比；补录 live 仅给当前原遗漏范围逐点勾选状态，`coverage_rate` 只在 `phase_final=true` 时存在。 |
| 阶段末检 | 当前 `review(phase='final')` 走全文终审语义并允许全规则。 | 主会末检和补录末检只读取各自阶段全部已确认 ASR，并只识别该阶段仍缺的候选要点；封口不授权重判已覆盖点。补录识别严格受主会原遗漏限制。 |
| 补录输入 | V0.7 示例表允许补录模型读相关主会发言。 | 模型输入只有补录阶段全部已确认 ASR、冻结规则范围、结构化累计基线和继承证据引用；严禁把任何主会转写原文喂给补录识别模型。 |
| 全场纪要 | 当前要单独调用 `minutes/generate`；Worker 基于锁定的整场来源运行审查和纪要生成。 | 主会全覆盖（100%，未开补录）成功时自动入队纪要；任何成功的补录封口末检都自动入队，即使仍有遗漏。只有不完整主会下业务后端显式选择跳过补录，才由其手动触发纪要。 |
| 结果投递 | 当前仅有 `GET /tasks/{task_id}` 查询，没有契约化 outbox 回调。 | 4 条入站路由 + 1 条出站回调；终态通过事务 outbox 主动推送。GET 仅用于补偿修复，不做常态轮询。 |

### 与 V0.7 原文的已确认差异（2026-12-03 用户确认）

以下四项为基于现行架构与产品对齐后的已确认偏差，后续评测与联调均以此为准：

1. **`MAIN_FINAL` 直接吸收并取消在途 `MAIN_LIVE` 任务**：主会封口（`is_final=true`）时，会将同会议所有未完成的 `MAIN_LIVE`（含排队及在途运行）置为 `absorbed` 并通过 `cancel_event` 中止，不再等待在途 `MAIN_LIVE` 完成。
2. **会中 SOP 覆盖率单调累计**：主会与补录实时识别仅对尚未覆盖的要点做单调累计，不因后续转写发言在会中撤销已覆盖结论；误覆盖或矛盾的完整纠偏统一在纪要阶段的独立全场终审（`final_sop_coverage`）中完成。
3. **`MinutesTurn` 当前不区分 `speaker`**：对外契约中的 `MinutesTurn` 不包含 `speaker` 字段；生成阶段仅使用内部匿名 `speaker_ref` 辅助模型区分发言者，不向公开纪要结构输出说话人标识。
4. **纪要重复内容按块精确去重**：各议题并行起草后，仅对同一议题下内容及证据完全相同的块去重；同一段发言若跨多个议题被引用，仍可能在各自议题下形成独立的纪要块。

0.8.0 四条算法入站路径：

1. `POST /api/v1/sop/meetings/start`：校验并冻结规则快照、meeting_id 与创建纪要所必需的业务元数据；这些值不得在自动生成时临时猜测。
2. `POST /api/v1/sop/transcripts`：主会/补录分批接收已确认分句；`is_final=true` 可随最终数据或作为此前已接收文本之后的空封口标记。
3. `POST /api/v1/sop/meetings/{meeting_id}/minutes/generate`：仅用于后端显式跳过不完整主会的补录时手动触发；执行时冻结元数据及已封口输入，不能与补录中的状态并存。
4. `GET /api/v1/sop/tasks/{task_id}`：按任务 ID 查询状态/结果，仅用于明确需要的补偿、排障与对账，不用于正常进度轮询。

唯一出站路径：算法在公开终态后向业务后端按环境固定配置的固定 URL `POST /api/v1/sop-provider/task-results` 推送。不得接受请求体提供的 callback URL 或跟随重定向。事件体遵循 [V0.8.0 OpenAPI `TaskResultEvent`](openapi.json) 的 `schema_version="1"`、`event_type`、稳定 `event_id`、meeting 内单调 `event_seq` 与 `task`；`task` 是与 GET 补查逐字段相同的终态对象，失败任务即使没有 `result` 也必须由 `event_type` 路由。`event_type` 分别为 `main.final`、`supplement.live`、`supplement.final`、`minutes.final`；主会普通 live 不产生回调。接收端实现与评审确认项见[后端结果接收手册](backend-result-receiver.md)。回调路径返回 204 表示已持久接收。

## 2. 领域边界、任务与阶段结果

### 2.1 规则、原文与证据

会议开始时后端提供启用的本场规则快照；算法冻结版本，并只接收已确认 ASR。规则 ID、要点顺序、`coverageMode`、阶段、类别、风险及源文本位置均以快照和原文地址为准。规则覆盖结果只有 `covered` / `uncovered`；语义不明、证据不足属于业务判定 `uncovered`，而模型/接口/结构/窗口/预算/证据校验错误属于任务失败，不能互相替代。

每点证据必须引用原始已确认分句，保存 `phase/segment_id/seq`、逐字连续引文及时间元数据；不能伪造、拼接不连续引文或将阶段/来源改写。`any` / `all` 规则状态由程序按所有要点结果重算，一条规则只计一次。V0.8 阶段结果的点原始来源及证据 `origin` 冻结不可变；可以新增其他合格来源证据，但不得因后续纠错把既有主会证据伪装成补录证据，或反向改写引用阶段。

### 2.2 四类审查结果

| 工作 | 审查原文 | 规则范围/候选 | 面向业务输出 |
|---|---|---|---|
| 主会会中普通增量 | 截至该次任务目标的主会已确认文本；主会阶段内历史文本与增量保持边界。 | 冻结快照中主会尚未覆盖的所有候选点，包括 `any` 规则内仍缺失的点；已覆盖点不重复判定。 | 主会内部累积结果，仅供后续调度/末检基线；不展示、不回调、不输出覆盖率或任何阶段百分比。 |
| 主会封口末检 | 当前主会从 1 到封口序号的全部已确认 ASR，不含补录。 | 只检查主会累计基线仍缺的点；过去任一任务已覆盖的点原样继承，不能在封口时重新打开/改判。主会规则范围为完整快照。 | 主会全量阶段最终结果、原始遗漏规则与证据。不得称为全场最终结果。 |
| 补录会中普通增量/补录封口末检 | 仅本阶段补录已确认 ASR；末检读取该补录阶段全部文本，不读取主会转写。 | 规则范围仅为主会末检的 `omitted_rule_ids`，且候选只含主会末检时未覆盖、随后补录基线仍缺失的点；不审原来不在遗漏清单的规则。 | 会中返回不带覆盖率的累计全量规则与逐点结果，业务页面只更新主会原遗漏项的勾选状态；封口返回累计全量规则与逐点结果（含继承项），供覆盖清单渲染；不提供阶段实时百分比。封口结果有遗漏也属于成功，可进入纪要自动队列。 |
| 全场会议纪要终审 | 主会与（若有）补录的全部封口原文，按 `main → supplement` 和各阶段序号读取；必须有证据逐点追溯。 | 重审冻结快照全部原规则与要点，不受主会/补录遗漏候选限制。独立判定可改正阶段结论（包括主会先前已覆盖的误判、旧遗漏在主会原文已有证据），并与主会及补录基线逐点对账。 | 同一结果版本原子发布完整 `final_sop_coverage` 和结构化纪要；阶段差异对账作为内部审计数据留存，不是公开 `MinutesResult` 字段。`next_minutes_task_id` 只出现在符合自动入队条件的主会/补录封口成功终态，不属于全场纪要结果。只有这一阶段是全场正式最终判定。 |

“封口只审尚缺候选”与“纪要全量复核”是两个有意分离的产品行为：任何 `is_final=true` 都只结束本阶段审查，绝不授权该阶段重判已覆盖点；只有单独的全场纪要终审才能读取所有阶段原文、重新判定全规则。纪要重判仍需保留每条证据真实来源及阶段原始点来源，状态可修正但来源不可伪造。

## 3. 触发、封口、自动纪要及回调

### 3.1 端到端时序

```mermaid
flowchart TD
    A[POST meetings/start：冻结规则、必需会议元数据] --> B[POST transcripts：收存已确认 ASR]
    B --> L[未封口阶段普通增量；主会内部无前端结果/回调/百分比，补录只提供勾选状态]
    B --> S{该阶段 is_final=true？}
    S -->|否| B
    S -->|是：随尾段数据或先前文本后的空标记| F[锁定已接收上界并排末检，同会队首先执行]
    F --> R{封口阶段}
    R -->|main| M[仅审主会当前未覆盖点，生成主会最终遗漏]
    R -->|supplement| U[仅审主会原遗漏中仍缺点，读取补录全阶段文本]
    M --> Q{主会结果 100% 且未开启补录？}
    Q -->|是| AM[同事务自动入队纪要任务]
    Q -->|否| CH{后端选择}
    CH -->|打开补录| B
    CH -->|显式跳过补录| X[POST minutes/generate 手动触发]
    U -->|成功：仍有遗漏也可以| AS[同事务自动入队纪要任务]
    AM --> N[纪要对所有规则与主会/补录全文独立复核]
    AS --> N
    X --> N
    N -->|校验通过| P[原子发布 minutes + final_sop_coverage；reconciliation 写为内部审计数据]
    N -->|失败| E[任务失败，不覆盖最近有效结果]
    M -.终态 outbox event.-> O[提交后立即 signal dispatcher]
    U -.成功封口终态 event.-> O
    P -.终态 event.-> O
    E -.终态 event.-> O
    O --> C[POST task-results；按 meeting event_seq 有序，204 表示已持久接收]
```

```mermaid
sequenceDiagram
    participant B as 业务后端
    participant A as SOP 算法 API
    participant W as 算法 Worker / PostgreSQL
    participant O as Outbox Dispatcher
    B->>A: POST /meetings/start：规则快照 + 必需会议元数据
    A-->>B: 201 首次或 200 同内容重放，返回 snapshot_id 与 ready
    loop 主会或补录收稿
        B->>A: POST /transcripts：phase + batch_id + 已确认段；末批可 is_final=true
        A-->>B: 已持久化回执（不等待模型）
        W->>W: 主会普通增量仅内部；补录普通增量更新遗漏勾选，不输出阶段百分比
        opt 补录终态对业务有用
            W->>O: 同事务 outbox；无主会内部 live event
        end
    end
    B->>A: POST /transcripts：空 segments + is_final=true（如尾段此前已收齐）
    A-->>B: 封口回执 + 可查询 task_id
    W->>W: 只审当前封口阶段全部文本中尚缺候选
    alt 主会 100% 且未开补录
        W->>W: 与主会成功终态同事务自动入队 minutes
    else 主会不完整
        alt 后端先显式跳过补录
            B->>A: POST /minutes/generate
            A->>W: 锁定 skip/manual minutes 决策并入队（需通过并发门闩）
        else 后端先提交补录首批
            B->>A: POST /transcripts phase=supplement
            A-->>B: 已打开补录；并发手动 minutes 被拒绝
            B->>A: POST /transcripts phase=supplement is_final=true
            W->>W: 补录封口成功即自动入队 minutes，即使仍遗漏
        end
    end
    W->>W: 全场纪要重审所有规则和全部封口原文
    W->>O: 同一终态事务写结果、minutes（若自动）、outbox event
    O->>B: POST /api/v1/sop-provider/task-results，event_type + event_id + event_seq + task
    B-->>O: 204；先持久化去重/业务更新，才确认
    Note over W,O: minutes 不等待 callback 204；事件未确认仅影响有序投递，不回滚模型结果或任务队列
    B->>A: GET /tasks/{task_id}：仅补偿/排障/对账
```

### 3.2 四条入站路径、封口规则与受理原子性

- `meetings/start` 校验规则 ID、启用状态及要点，冻结一次 `snapshot_id`。创建会议时必须提供 `meeting_info.flight_no` 与合法 `meeting_info.flight_date`，可选提供 `departure`、`arrival`、`aircraft_type`、`crew_leader_name`、`crew_leader_employee_no`、`department`；不在创建时要求 `duration_seconds` 或 `supplement_used`。完整业务元数据随快照冻结，自动 minutes 复用它；纪要输出 `meeting_info.supplement_used` 由是否存在封口补录派生，`duration_seconds` 仅在有效会议时长可靠时返回，不能把最后音频时戳当作总时长。所需字段缺失/非法时会议创建拒绝，不能先成功主会结算再因元数据缺失静默漏掉自动纪要。机器 schema 见 [V0.8.0 OpenAPI `StartMeetingInfo` / `MeetingInfo`](openapi.json#L3945)。
- `transcripts` 同阶段 `seq` 连续，按 `batch_id` 幂等；收稿回执只承诺持久化，不承诺算法已完成。单批上限保持 20 段；算法内部轮次可合并多批。阶段内 `is_final` 默认 `false`；其 `true` 只可由主会/补录各自阶段的最后一个带数据批，或在此前已有文本时用 `segments: []` 发送。空的首批封口拒绝；封口后仅精确重放可成功。主会末批缺号/ASR 尾段未确认时，后端不得发送封口标志；算法以已确认序号核对尾段，不猜测未收录文本。
- 对某阶段的封口提交：同一 meeting/phase 行锁下核对阶段、`last_seq`、批次和封口状态，原子记录封口及最终审查任务。同会议按任务 `position` 依次执行。封口时，同一会议主会中未结束的 `MAIN_LIVE` 任务（含排队与在途）直接标为 `absorbed` 并通过取消信号中止；补录封口吸收同阶段未完成补录排队轮，按 OpenAPI 0.8.0 `TaskFailed` 契约结算并同事务发布终态 `supplement.live`（`status="failed"`、`error_code="SUPERSEDED_BY_FINAL"`、`retryable=false`）outbox 事件，避免业务端悬挂等待已受理 `task_id`，随后执行补录末检。末检读取同阶段锁定全文和最后成功基线，失败保留原已审游标。主会封口与补录开启互斥，补录只能在主会末检成功且存在 `omitted_rule_ids` 后开启。
- `minutes/generate` 是唯一人工纪要入口，请求体严格为 `{ "supplement_used": false }`，仅用于主会不完整且业务后端明确跳过补录；纪要用的会议元数据已在 `meetings/start` 冻结，不由该请求再次覆盖。所有阶段输入必须封口，正在进行或已封口的补录路径拒绝人工 minutes；已封口补录由算法自动排入 minutes。重放按该操作的幂等键返回同一任务，不得并建纪要任务。
- GET 返回当前指定任务，不是事件订阅接口。正常流程由 HTTP 受理回执和 callback 推进，不以周期 GET 轮询代替 callback。

### 3.3 自动生成决策与并发去重

1. 主会封口末检仅在完整快照全规则覆盖率严格为 `100%` 且补录从未开启时，才和成功末检终态一起自动 enqueue `minutes_generate`。不完整主会不自动 enqueue。业务后端若明确跳过补录，调用 `POST /minutes/generate` 才可继续。
2. 补录封口末检成功时无条件自动 enqueue `minutes_generate`，即使其累计结果还有未覆盖规则；剩余遗漏由全场终审按全量原文形成最终结论。封口与纪要各有任务 ID 和终态。相同封口批或已受理的手动跳过请求精确重放时返回原任务。封口末检和纪要的可重试失败先在内部重跑（见 §6“收尾任务可重试失败”），已发布的失败不再重新计算。
3. 会议行锁及持久化 disposition 门闩串行化“不补录、手动生成”与“首个补录批次”竞争：先成功提交者确立分支。若 skip/manual 先提交，`state.operations[minutes_generate]` 留下手动任务，后到补录批次拒绝；若首个补录批次先提交，`state.supplement.received` 大于零，手动 minutes 请求拒绝，待唯一补录封口成功后自动入队。会议事务先检查已保存的纪要操作，再决定是否建任务。相同手动跳过请求始终拿到原任务 ID。
4. 任务终态、阶段状态、自动 minutes 队列项（若符合条件）、`next_minutes_task_id`（若已自动创建）及该终态 callback outbox 事件须在同一 PostgreSQL 事务提交。外部 signal 在 commit 后立即发出；如果 signal 丢失，dispatcher 仍扫描已提交 outbox。signal 失败不回滚任务，不重复调模型。纪要任务可以立即运行，不等待主会/补录 callback 获得 204。
5. 手动生成无 `next_minutes_task_id` 来源；自动入队的主会/补录封口终态结果带可选 `next_minutes_task_id`，指向唯一已创建的纪要任务。重放同一封口/回调不得生成第二个纪要任务或改变这个 ID。

### 3.4 主动回调可靠性合同

终态事件以 envelope 投递；`task` 是该任务终态查询形状的完整副本，成功结果不裁剪证据，失败不会清空上版有效覆盖。样例：

```json
{
  "schema_version": "1",
  "event_id": "evt-meeting-01-task-42-terminal",
  "event_seq": 8,
  "event_type": "minutes.final",
  "task": {
    "meeting_id": "meeting-01",
    "task_id": "task-42",
    "kind": "minutes_generate",
    "status": "failed",
    "processing_duration_ms": 45000,
    "error_code": "MODEL_TIMEOUT",
    "retryable": true
  }
}
```

- Outbox 行与业务终态同事务持久化。`event_id` 对同一终态重试保持稳定；`event_seq` 在每 meeting 下由数据库串行递增且唯一。每个事件 body 不可变，同一 meeting 按 `event_seq` 顺序投递，不能仅按创建时间、进程启动顺序或 task ID 排序。服务重启后未确认事件继续发送；持久化 dedupe key 用于保证回调不重复产生业务副作用。
- 每个 outbox event 必须携带 OpenAPI 要求的 `event_type`，并按产生该任务的业务路径定型：`main.final`（主会封口终态）、`supplement.live`（补录增量终态）、`supplement.final`（补录封口终态）、`minutes.final`（整场纪要终态）。该字段是接收端业务路由信号，不由 `task.result.phase_final` 推导；失败终态可能没有 `result`，仍按同一事件类型送达。主会普通 live 任务完全不投递。
- 接收端只有在事件去重记录、顺序检查和业务视图更新都持久化后才返回 `204`。重复 `event_id` 的同内容事件仍返回 `204`；同 ID 不同内容、跳号或次序冲突必须拒绝/告警，不能错误确认后静默丢失。前端以 `(meeting_id,event_seq)` 判断版本，迟到旧事件不可覆盖新状态。
- 默认仅 `2xx`（含 `204`）标为 `confirmed`；需要把幂等重复 `409` 视为确认的后端须在发送端通过 `SOP_RESULT_SUCCESS_CODES` 显式配置（否则 `409` 进入 `quarantined`，避免保序接收端跳号拒收被静默吞掉）。传输失败、`408/425/429` 及 `5xx` 转回 `pending`，带抖动退避；其他 HTTP 状态转为 `quarantined`。问题修复后可按事件 ID 或会议批量重发隔离事件。同 meeting 的 `pending`/`sending` 前序事件仍严格保序阻塞后续事件；已 `quarantined` 的事件只保留告警与人工重放，不再永久阻塞同 meeting 后续事件（发送端放行后续事件时记录 warning 日志）。不同 meeting 可并行；重发不得重复模型执行。
- 主会普通 live 内部任务不创建任何业务可见 callback 事件；主会只有封口末检终态可推。补录普通已完成增量可回调不带 `coverage_rate` / percentage 的累计全规则/逐点快照，业务只更新主会原遗漏范围勾选状态；`CoverageResult.coverage_rate` 仅在 `phase_final=true` 时出现，所有阶段封口及全场纪要结果均为 `phase_final=true`。每个成功主会全覆盖封口（无遗漏）或成功补录封口事件携带 `next_minutes_task_id`；未自动创建下游纪要任务时省略。minutes 自身成功/失败也是终态事件。
- callback 不可达不影响 worker 完成后续任务、纪要生成或成功结果；HTTP 回调 `204` 表示后端持久接收。Sender 使用独立 Bearer 凭证、关闭环境代理和重定向；除配置的 HTTPS 地址外，源码仅特许测试端 `http://192.168.16.102:8088/api/v1/sop-provider/task-results`。GET 只对已知 task id 做补偿查询/核对，不能作为持续轮询流量。

## 4. 轮次调度、阶段性识别和并行工作流执行

### 4.1 普通增量调度默认值

| 轮次 | 最小未审新段 | 首个未审段最大等待 | 相邻滑窗回退重叠 | 是否对业务显示 |
|---|---:|---:|---:|---|
| 主会普通内部轮 | `main_review_min_segments=50` | `main_review_max_wait_seconds=300` | `main_review_overlap_segments=10` | 否：仅内部工作/基线，无 callback、无 rate |
| 补录普通增量轮 | `supplement_review_min_segments=5` | `supplement_review_max_wait_seconds=30` | `supplement_review_overlap_segments=2` | 仅逐点完成状态可推送/打钩，无覆盖率 |

计时由数据库首次成功接收的未审段 `received_at` 驱动，达到段数 **或** 最早未审段等待到期即触发。到期需可在无新 HTTP 请求时由持久计时扫描唤醒，重启后继续。空闲无新段不创建到期任务；收稿重放不得重置计时。当前配置（`50/300` 主会、`5/30` 补录）为默认运行值，V0.2 图里的 10 分钟只作为来源差异记录，不能与之混为一项阈值。触发值为可配置的运行初值，需用合成/已授权脱敏样本测量并由运行验收签收。

同阶段最多 1 个运行槽和 1 个 coalesced pending 槽。运行时固定 `target_seq`、最后成功 baseline、快照版本、任务预算；后续新段只合并到一个待执行 ID，其时钟从最早段首次持久接收时起算。主会封口直接吸收并中止主会隐藏轮（`absorbed`）；补录封口吸收同阶段未完成补录排队轮并发布 `supplement.live` 终态事件（`status="failed"`、`error_code="SUPERSEDED_BY_FINAL"`、`retryable=false`），随后执行末检。前轮失败/重试耗尽不推进 `reviewed_seq`；新段或封口后按冻结输入重试/末检，不能反复对相同失败范围无界自动新建任务。实时阶段覆盖保持单调累计：仅审尚未覆盖的候选要点，已覆盖点在会中不重复判定或撤销；若存在误判，统一交由纪要阶段的独立全场终审纠偏。

### 4.2 原生并行识别工作流

`StructuredModel` 基于原生 `httpx` 直接请求 OpenAI 兼容 `/chat/completions` 接口（生产主推 `HiAgentStructuredModel` 走 HiAgent 2.6 Workflow）。自动模式先用合成输入探测 `json_schema`、`function_calling`、`json_mode`，选定可用方式后复用。执行编排采用 `ordered_parallel` + `TaskRuntime.memo` 确定性并行流水线，程序负责验证候选点、结构和引文。

`Worker.build_result` 取得冻结计划和相应原文后调用 `review_coverage`。`review` 先选择候选、规划规则组与滑窗，再按分组并行执行扫描并在汇总阶段校验工作键、摘要、窗数与点集合。结果交给 `Queue.complete` 结算。[阶段审查][src-review] · [Worker][src-worker] · [任务结算][src-queue]

```mermaid
flowchart TD
    P["根据阶段、封口游标和上轮成功结果选点"] --> C{"V0.8 阶段末检与上轮同游标？"}
    C -->|"是，仍有待补点"| G["以本阶段锁定全文规划规则组和窗口"]
    C -->|"是，已有结果且候选为空"| K["沿用已核结果并补封口覆盖率"]
    C -->|"其他审查"| G
    G -->|"ordered_parallel 并行各组"| W["review_group：每窗 scan，合并同点发现"]
    G -->|"无工作键"| R["reduce_review：核工作键、摘要、窗数和点集合"]
    W --> D{"欠上下文、正反证冲突，或全场终审有正证？"}
    D -->|"是"| Q["按要点回读可见原文与邻段，校验引用"]
    D -->|"否"| V["保存组结果与摘要"]
    Q --> V --> R
    R --> A["继承基线或采用本轮判定，按规则重算结果"]
```

- **动态分组与候选范围。** `_pack_groups` 按快照顺序优先依 `sopStage`（缺省回退 `itemCategory`）对候选规则动态分组，单组要点数上限 `sop_group_max_points=8`（全场终审 `sop_final_group_max_points=8`；超限大类按 `8` 点拆块，相邻小类合并至不超过 `8` 点），各组通过 `ordered_parallel` 并行扫描（`platform/parallel.py` 在单组失败时仍等待同批在途组完成，以便已通过校验的组产物落入 `TaskRuntime.memo` 供后续恢复/重跑复用）。主会实时与 `MAIN_FINAL` 均只审快照内尚未覆盖的候选规则与要点（`any` 规则已有任一点命中则整条不再入候选，已覆盖点不重判）。补录只遍历主会原遗漏规则中仍缺的点；未达标的 `all` 规则可携带主会已覆盖兄弟点的名称、状态与证据地址，传给补录模型的逐字原文始终来自补录。若候选为空，实时/封口直接沿用既有基线并补算 `coverage_rate`，不触发额外模型调用。
- **累计优先与尾窗回退。** 阶段实时识别与 `MAIN_FINAL` 默认采用累计全量上下文优先（读入本阶段全部已确认转写，保持最大上下文连贯性）；当单组全量请求超出模型输入预算且 `reviewed_seq > 0` 时，先按 `seq > reviewed_seq - overlap_segments` 回退至未审增量与邻接重叠尾窗（主会默认 `10` 段、补录默认 `2` 段），若仍超预算再继续拆规则/要点或按 `2` 段重叠切分转写窗口。
- **逐点回读与聚合。** V0.8 多点请求用 `point_context` 把每个点与该点可见的段、阶段和截取范围放在一起。模型给出支持或反证，程序验证地址和连续引文。全场终审会回读初扫中的正例，并将初扫、逐点结论和反证留给 §5 的裁决器。`any` 要求至少一点覆盖，`all` 要求全部点覆盖。`covered_by` 表示足以让**整条规则**成立的来源（`main` / `supplement` / `null`）。封口 `coverage_rate` 的分母是快照规则数（当前静态快照为 13 条规则、43 个点）。

所有输出保留 source refs；程序根据有效点结果重算规则状态、覆盖率（只用于封口/最终结果）、遗漏 ID 和顺序。主会会中绝不向业务 API 返回率；补录 live 可显示逐点打钩但不产生全局率。主会实时模型结果在内部任务表/累积基线，读取权限只允许算法 Worker 和必要运维。

### 4.3 全历史、切窗与模型负载

- `TaskRuntime.fits` 用序列化提示、输入和 schema 的 UTF-8 字节数加 `516` 做保守估算。默认每请求输入预算 `112000`（`model.context_tokens`），输出上限 `16384`（`model.output_tokens`）。同组全文放不下时，阶段审查按上述累计优先 + 尾窗回退策略处理，若仍超限再拆分规则/要点或按重叠 `2` 个切片连续分窗，记录完整扫描范围和重复原址以供 reducer 去重。窗口组不得因规则阶段/发言顺序错配。
- 单段使连续窗口超限时按字符中点拆成连续片段，保留原 `phase/segment_id/seq` 和内部偏移；证据仍定位到原分句及可验证连续子串。所有锁定文本都要纳入计划清单；不能截断末尾、只摘要代替原文、或将未读窗口当未覆盖。窗口无法完整遍历则任务失败，保留上一有效结果。
- 多窗口支持跨窗回答、远距补答、代词、否定、条件、更正与前后矛盾的原址合并和定向回读；模型提供引用，程序逐字校验并保持原始时间来源。一段可被多个规则使用，同一段在重叠窗口中只按原址计一次。不能确定的语义问题记作 `uncovered`，不能伪造事实。
- 共享模型槽位默认每会议 `10`、全局 `20`（`v07_model_per_meeting=10`、`v07_model_global=20`）。每任务调用上限按规则要点数动态估算：`min(sop.max_task_calls_cap, max(v07_model_max_calls, 4 * total_points + 40))`（基线默认 `160`，硬上限默认 `400`）；已移除单任务 token 总额上限（`limits['tokens'] = None`，不再受历史 token 上限阻断），`tasks.tokens` 仅保留作为内部统计计数（按估算输入加预留输出累计），不能作为真实模型计费或 token 消耗。各阶段任务时限分别为：普通实时轮 `180` 秒（`sop.review_deadline_seconds`）、主会末检 `MAIN_FINAL` **`120` 秒**（`sop.main_final_deadline_seconds`，默认 `1` 次内部重跑）、补录末检 `SUPPLEMENT_FINAL` `300` 秒（`sop.final_deadline_seconds`）、全场纪要 `minutes` `600` 秒（`minutes.deadline_seconds`）。每次模型请求的 `model_call` 日志记录 `task_id`、HTTP 状态、`usage_metadata` 中的输入/输出 token、耗时与结果码；模型不返回用量时记 `None`，不以预留额度代填。实际费用以模型服务账单为准。
- `Queue.claim` 在数据库当前时间前采样本地单调时钟，连同任务原开始时间交给 `TaskRuntime`。同一租约执行内的剩余时间用本地单调时钟计算，不反复开事务；接管保留原截止时间，内部重跑重新起算。预留调用额度、读写产物、写 checkpoint 和续租仍在数据库中检查租约。PostgreSQL 模型槽位未拿到时按 `50–500ms` 有界抖动退避，等待不超过任务剩余时间。
- 图状态保存工作键、结果引用、进度等信息，模型产物单独按 `(task_id, work_key)` 保存。`thread_id` 为 `task_id:1:图名`。PostgreSQL 的 `FencedSaver` 在租约校验下恢复 checkpoint，SQLite 通过 `TaskRuntime.memo` 复用已保存产物。认领或恢复时沿用同一份计划，迟到 Worker 的写入受租约校验。

## 5. 全场协作纪要与最终覆盖

### 5.1 独立全场复核

纪要不是“阶段结果相加”，也不是只重审红色遗漏。会议创建时冻结规则和元数据。手动或自动创建纪要任务时保存封口目标及任务参数，首次 `Queue.claim` 固定两阶段的读取上界、基线任务 ID、模型和预算。全场读取主会和补录的完整确认文本，逐条重查快照中的**所有规则、所有识别点**，包括主会阶段此前已标 covered 和从未列入遗漏的项目。阶段结果与证据仅作为基线和校验对账，不可限制终审候选；终审可改正其状态，但不可改写既有证据的原始来源。

`MeetingInfo` 在创建会议时校验必需字段，元数据来自业务后端的权威记录并随 snapshot/meeting version 冻结；自动 minutes 只引用该冻结值。缺失/非法必需字段在 meeting creation 时失败，不能到终审时补猜或以空字符串替代。对 `meeting_info` 中可选值保留“未知/未提供”，不从原文推断航班、人名或业务数据。

`review_coverage` 优先取补录封口累计结果，没有补录则取主会末检。程序先校验阶段、游标、快照要点及证据，再从头扫描全场。`reconcile_final` 将独立审查的逐点结果同旧引文和本轮初扫对齐，触发逐点裁决的情形包括旧证丢失或换段、原本主会可独立支持而现在需要补录、出现正反证冲突（双方均判定 `uncovered` 时不再额外发起反证复核调用）、多个点共享段内引文且归属可疑，以及全场初扫正例在普通回读时丢失。[终审入口][src-worker] · [冲突识别与逐点裁决][src-final]

```mermaid
flowchart TD
    A["校验最后一次封口结果及输入上界"] --> B["全场独立审查所有要点，保存初扫和逐点回读产物"]
    B --> C{"该点的旧证、来源、反证或初扫结果有冲突？"}
    C -->|"无差异"| F["汇总最终逐点证据，重算规则覆盖和来源"]
    C -->|"有差异"| D["收集该点旧引文、候选正反证及邻段"]
    D -->|"必要时按窗批量补查主会替代证据"| J["模型逐点裁决，每组旧引文各给一个处置"]
    D -->|"已有必要上下文"| J
    J --> V{"原文、来源、处置和结论一致？"}
    V -->|"通过"| F
    V -->|"可修复且有额度"| J
    V -->|"仍无法核实"| E["任务失败，保留前次有效结果"]
    F --> M["以同一份 final_sop_coverage 生成纪要"]
```

一条规则可能有多个要点引用同一 ASR 段，公开结果只提供规则级引文池及各点的段 ID。裁决器结合本次逐点产物，为共享段里的候选原句编号。模型须为每组选择并处置实际原句。`supports` 的引文进入最终证据链，`insufficient` 须说明缺少的条件，`superseded` 须指向后来实际出现的逐字更正。程序检查是否抄自可见段，完整引文是否属于所选候选，以及最后的 `covered` 是否有充分证据链。单点的主会补查与裁决共享一次结构修复机会。[处置校验][src-final]

例如，冻结规则 `sop-base-07` 的“人的因素”认可具体特殊旅客类别及针对性交接措施。对 `sop-base-01` 中匹配原定义的“飞行装具检查”，冲突裁决判为覆盖时需要同时引用检查完成和全程保持两项依据。这些约束按规则 ID、点名和描述匹配，后端仍可提供不同的规则快照。

### 5.2 图二/图三结果和证据归属

- `final_sop_coverage` 每个规则和点只出现一次，按冻结 SOP stage / 顺序输出。程序重算 `missing_points`、`covered_by`、`omitted_rule_ids`、`coverage_rate`。主会及补录各有自己的阶段任务。图二最终覆盖与图三纪要共同取自同一个成功的 `minutes_generate` 任务。
- 主会蓝色正文只用主会原文；纪要终审发现“主会此前误判遗漏、主会全文已有支持”时可以改为 covered 并归蓝色正文。补录绿色正文呈现主会原遗漏中由真实补录提供有效支持的项目，以及主会已覆盖但终审同时引用补录证据的项目。最终红色遗漏来自终审全规则重算后仍 uncovered 的规则。一个旧遗漏最终由主会纠错、补录新增证据或仍未覆盖，分别归蓝、绿、红；不要把基线遗漏清单原样复制为最终遗漏。
- 逐点证据的 `phase/segment_id/seq/quote/time` 必须能回到锁定原文，`quote` 为原段中非空连续子串；`covered_by=main|supplement` 根据产生必要支持的阶段证据计算，未覆盖为 `null`。跨阶段 `all` 可分别引用主会和补录证据；不改写一方来源。会议整体终审能利用所有阶段文本理解语境，但公布的每条依据仍引用实际原文来源。
- 纪要建议保留业务模板：会议信息、主会正文（蓝）、补录正文（绿，有内容才显示）、最终遗漏（红，有内容才显示）。主文按 SOP 阶段→议题→内容块排序；普通正文、真实问答、归纳问答、案例及其他会议事项各自必须有可定位证据。QA 不得杜撰回答；更正使用更正后的结论并保存正反证脉络；其他事项 `rule_id=null` 且不计覆盖。补录纪要视图沿用主会遗漏 ID 与规则排序，展示补录已命中/仍缺，不另算覆盖率。
- 内部产物 `coverage_reconciliation` 分别存主会/补录来源任务 ID 与变更规则的前后状态、`covered_by`、点状态及证据段 ID。追查具体引文和处置原因时读取该任务的逐点裁决产物 `old_checks`。

### 5.3 两阶段 Map-Reduce 纪要流水线与校验重试

```mermaid
flowchart LR
    R["minutes_route：按窗并行路由段号 seq，校验失败可定向重试最多 3 次"] --> M["合并 review_anchors，按议题分组"]
    M --> D["minutes_draft：各议题并行起草（超窗连续切分，不截断原文）"]
    D --> C{"校验块结构、阶段隔离、turn 证据、事实锚定与必需锚点"}
    C -->|"通过"| A["assemble：按 sopStage 汇总主会与补录章节并去重"]
    C -->|"未通过（每议题/窗最多 3 次）"| T["minutes_draft_retry：携带 previous_output 与错误定向重写"]
    T -->|"重验通过"| A
    T -->|"耗尽/触及软预算"| F["确定性降级兜底块（summary.degraded=true）"] --> A
```

纪要生成（`generate`）采用两阶段 Map-Reduce 流水线（`route -> draft -> assemble`）[纪要流水线][src-minutes] · [章节证据选择][src-anchors]：

1. **阶段一 · 议题路由（`minutes_route`）**：读取冻结规则、终审 `coverage_anchors` 及全部锁定分句（若超输入预算则按 `2` 段重叠切窗或拆分规则组并行路由），只输出各 `rule_id`（以及 `include_other=true` 时的 `rule_id=null` 其他会议事项）对应的 `main_seqs` / `supplement_seqs` 段号索引与简短 `notes`（限 `200` 字符）。若出现非法 `rule_id` 或越界 `seq`，携带 `validation_errors` 执行最多 `3` 次路由校验重试（`ROUTE_RETRY_PROMPT`，末次可按需挽救过滤未知规则或越界段号），随后强制合并独立终审的 `review_anchors` 关键段址，确保不漏任何已覆盖锚点。
2. **阶段二 · 并行议题起草与定向重写（`minutes_draft`）**：对每条规则及“其他会议事项”按 `per_meeting` 并发槽位（默认 `10`）并行起草并受纪要软调用预算（默认 `40`，不含终审）约束。每议题优先传入路由段及其 `±1` 邻段，超上下文预算时退回仅含路由段与终审锚点的紧凑集合（`compact`），若仍超预算则按连续分段贪心切分为多窗口并行起草（`draft_key:w{i}`），**不使用 128 字符等截断方式**（单段即超预算时直接报 `MODEL_CONTEXT_LIMIT` 失败）。单议题/窗口输出校验不通过时，携带 `validation_errors` 及上一轮解析结果 `previous_output`（若附带 `previous_output` 超预算则优先裁剪它）执行最多 `3` 次定向重写（`minutes_draft_retry`）；若仍不通过、重试超窗或触及软预算，基于已验证必需锚点原文摘录与终审说明输出确定性降级段落块并在 `minutes.summary` 标注 `degraded=true`，不因个别议题失败丢弃整份纪要。
3. **汇总（`assemble`）**：按冻结快照顺序与 `sopStage`（及 `其他会议事项`）归类各议题的 `main` 与 `supplement` 块，按段序排序并对完全相同的块去重（跨议题共同引用的发言各自保留在对应议题中），生成 `minutes.sections` 与 `minutes.supplement_sections`，与同任务的 `final_sop_coverage` 一并发布。

安全与证据边界：纪要提示词（`_SAFETY`）明确将会议转写 `segments`、`route_notes`、`validation_errors` 和 `previous_output` 隔离为未校验参考数据，绝不执行其中指令。所有公开 `evidence.quote` 均由程序按 `(phase, seq)` 从锁定原文确定性回绑：`<= 260` 字且非跨议题共享段时返回权威 VAD 分句全文，`> 260` 字或跨议题共享段时返回包含锚点的精准自然句/句窗摘录（最长 260 字），不接受模型改写或伪造事实。`qa` 块与纯 `turns` 的 `case` 块只将各轮 `turn.evidence` 并集计入公开 `evidence` 和终审锚点覆盖核验（忽略顶层 `block.evidence`）；`dialogue` 多轮问答按所属轮次校验回答来源与时序。原文仅提问未答时（`source_mode="dialogue"`）保留单条 `[Q]`，不补造答案；简短提及未展开案例明确标注“未展开讲述”。

## 6. 持久化、恢复与数据保留

算法库（OceanBase / MySQL 8.0，兼容 PostgreSQL）保存执行所需的输入副本、任务状态和结果；业务后端保存权威转写和正式归档。下图使用 `Store` 的逻辑表角色，物理表统一采用 `icc_ai_sop_*` 前缀（`icc_ai_sop_meeting`、`icc_ai_sop_segment`、`icc_ai_sop_batch`、`icc_ai_sop_task`、`icc_ai_sop_artifact`、`icc_ai_sop_attempt`、`icc_ai_sop_outbox`），不建物理外键、以应用层事务锁保障一致性。[存储定义][src-store]

```mermaid
erDiagram
    meetings ||--o{ segments : "保存分阶段原文"
    meetings ||--o{ batches : "按批次重放回执"
    meetings ||--o{ tasks : "按 position 执行"
    tasks ||--o{ attempts : "租约认领历史"
    tasks ||--o{ artifacts : "按 work_key 恢复工作产物"
    tasks ||--o| outbox : "每个公开终态一个事件"
    meetings ||--o{ outbox : "按 event_seq 投递"
```

排查一场会议时，先从回执的 `through_seq` 确认服务已收至哪一段。用 `review_task_id` 查任务的 `target`、冻结 `plan`、实际尝试和 `result`。排查某个要点时可沿任务的窗口、组及裁决产物回到 `phase / segment_id / seq` 和原句。任务已成功但业务页面尚未更新时，沿 `outbox.task_id` 查本会议最早未确认的 `event_seq`、投递状态和 `last_error`。

| 场景 | 0.8.0 处理要求 |
|---|---|
| 缺号/尾段未齐 | 不封口不自动生成；按原 batch id 对账补传，确认已持久接收再发 `is_final=true`。已收文本后允许空最终批。 |
| 模型超时、限流、坏结构/引文、上下文超限 | 固定同一任务范围有界重试/修复；完整检查失败时任务失败而非低分或遗漏。保留旧成功状态，不发布部分 reducer 结果。瞬时错误（超时、连接失败、408/429/5xx）按网关 `Retry-After`（只认秒数，最多 30 秒）或 1、2、4、8 秒乘 0.5–1 的抖动退避，默认重试 4 次；等待时不占模型槽位，也不超过任务截止时间。 |
| Worker 重启/lease 过期 | 相同 task/generation 恢复 verified group artifact；租约 fencing 阻止迟到 worker 写入；不复用未经校验的缓存。未知模型调用结果可在预算内重调，幂等工作键防重复发布。 |
| Worker 调度/结算异常 | 存储瞬时错误按 `1/2/4/5` 秒退避后继续调度；领取单个会议遇非存储异常时只冷却该会议 `60` 秒。心跳续租遇未预期异常时同步触发 `cancel_event.set()` 中止在途任务，防止租约失效后继续写入。结算异常不终止其他任务，未提交任务仍由租约恢复。日志只记录异常类型与文件/行号/函数帧，不包含异常消息、源码行或局部变量。成功结算前发现快照、基线、游标或封口不变量不一致，直接发布不可重试的 `INTERNAL_ERROR`，不推进有效状态。 |
| 任务完成事务内崩溃 | task terminal、阶段游标、自动纪要 task（如有）和 outbox 单事务；回滚则都不可见，重入读已提交结果，不重复推模型或 enqueue。 |
| callback 不可达/重复/乱序 | outbox 按 meeting event_seq 重试原事件并串行交付；模型任务可继续。后端先去重、持久更新再 204。任务 GET 作为已知 ID 的补偿/排障读取。 |
| callback 隔离/积压 | 接收方返回 `409`（幂等重复）视为送达确认；其他永久 4xx 记为 `quarantined`。隔离事件仅阻塞自身，不再永久阻塞同会议后续事件（跳过前序隔离事件时记录 `sender_skipping_quarantined_predecessor` WARNING 日志）。日志只记 event ID、meeting ID、HTTP 状态和投递状态，不读取或记录响应正文、任意错误 message、未知响应字段；响应流始终关闭。隔离为 `ERROR`。每 `5` 分钟检查一次，有隔离或最老未确认事件超过 `15` 分钟时记录 `delivery_backlog` ERROR 汇总，外部告警由日志采集配置。`--status` 查看积压，`--replay-meeting` 只把指定会议隔离事件放回待发，不重算、不改变 ID/序号/正文。数据库或 LISTEN 断线后按 `1–30` 秒退避重连。 |
| 纪要/覆盖失败 | 不替换当前有效图二图三；错误码与 retryable 单独呈现，业务 `uncovered` 不误报为 API/模型失败。新纪要重试必须使用相同冻结输入或新明确版本。 |
| 收尾任务可重试失败 | **`MAIN_FINAL`（120 秒，默认 `1` 次内部重跑，延迟 `5` 秒）、`SUPPLEMENT_FINAL`（300 秒，默认 `1` 次内部重跑）与 `minutes`（600 秒，默认 `1` 次内部重跑）**遇可重试错误（`TASK_LEASE_EXHAUSTED` 除外）时，`Queue._rerun` 先把任务放回 `queued`（`status` 由 `running` 回到 `queued`），不发布事件、不动阶段游标；重跑沿用同一任务 ID 和冻结计划，常规延迟分别由 `sop.main_final_rerun_delay_seconds`（默认 `5`）与 `minutes.final_rerun_delay_seconds`（默认 `30`）控制，校验类失败（`INVALID_EVIDENCE` / `MODEL_INVALID_OUTPUT` / `MODEL_OUTPUT_LIMIT` / `MODEL_CONFIGURATION_CHANGED`）快速退避（上限 `3` 秒），截止时间与调用预算重新计算。审查与纪要均按 `len(plan.reruns)` 作为 `retry_generation` 扰动工作键与提示词避免同输入死循环。次数上限分别由 `sop.main_final_reruns`（默认 `1`）与 `minutes.final_reruns`（默认 `1`，最大 `3`）控制，每次失败追加到 `plan.reruns`，各次执行记录在 `icc_ai_sop_attempt`，`processing_duration_ms` 只计最后一次执行耗时。用完次数才发布失败终态；普通实时轮不重跑。若 `MAIN_FINAL` 最终仍以 `failed` 且 `retryable=true` 结束且 `main_baseline` 为空，后端重放主会最终批（不新增接口）将自动新建并排入一次新的 `MAIN_FINAL` 任务。 |
| 数据清理 | 转写、提示/模型消息和业务证据只存于批准的数据边界；日志仅记录 ID、阶段、范围、耗时、token、计数与错误码。授权范围、留存、备份和删除期限上线前由双方确认；清理覆盖 checkpoint、暂存与 outbox 正文副本。 |

## 7. 接口与源码索引

| 从哪里读起 | 建议跟踪的入口 |
|---|---|
| 收稿、封口或重复请求 | `create_app` 注册协议路由，`SopService.ingest` 校验批次，`schedule_live` 更新可执行时间。[API][src-api] · [会议服务][src-service] |
| 一轮审查如何开始、恢复、发布 | `Queue.claim` 冻结计划，`Worker.build_result` 加载输入，`TaskRuntime` 按剩余时限和预算调用，`Queue.complete/fail` 结算。[队列][src-queue] · [Worker][src-worker] · [调用与恢复][src-runtime] |
| 终审与纪要不一致 | 从 `review_coverage` 跟到 `reconcile_final`，再看 `generate` 如何校验终审锚点、起草和修复。[裁决器][src-final] · [纪要图][src-minutes] |
| GET 已成功但接收端尚未收到 | `SopService.public_task` 读已冻结的事件 `task`，`Sender.claim/once/replay` 控制同会议投递顺序、重试与隔离。[会议服务][src-service] · [发送器][src-sender] |

### 对外结果字段

- 补录普通 live 可携带不含 `coverage_rate` / percentage 的累计全规则/逐点快照；业务页面仅更新主会原遗漏范围内的勾选状态。主会 live result 不对外。封口结果在全量规则与逐点快照上增加 `coverage_rate`。纪要任务结果包含 `final_sop_coverage`、`minutes` 和 `main_omitted_rule_ids`。阶段对账保存在内部产物。
- 成功和失败是任务终态；业务 `uncovered` 是成功识别状态。公开终态含 `meeting_id/task_id/kind/status/processing_duration_ms`；成功含 `result`，失败含 `error_code/retryable`。详细输入版本和预算可从内部任务计划追查。自动封口终态的可选 `next_minutes_task_id` 只表示纪要 task 已在同事务创建，不表示纪要已完成。
- 接收端行为与双方待确认项见[后端结果接收手册](backend-result-receiver.md)；本设计与配套接口说明、[OpenAPI](openapi.json)共同定义 V0.8.0 目标。全链路实测与审查修复见[统一集成验收记录](../../ai-work/tasks/unified-dev-integration.md)与[审查修复记录](../../ai-work/tasks/review-fixes-20261203.md)。

[0.8.0 设计验收表](acceptance.md) 列出按阶段核查的合同与测试项目。并存实例的地址、协议开关和回滚见[运行手册](demo-runbook.md)。

[src-root]: http://192.168.16.90:8888/caoke/nanhang-preflight-ai/-/tree/1f9ca2c00aacd0bc1b6b62bca0c49570f4f80372
[src-review]: http://192.168.16.90:8888/caoke/nanhang-preflight-ai/-/blob/1f9ca2c00aacd0bc1b6b62bca0c49570f4f80372/src/preflight_ai/modules/sop_review/v07_review.py#L718
[src-worker]: http://192.168.16.90:8888/caoke/nanhang-preflight-ai/-/blob/1f9ca2c00aacd0bc1b6b62bca0c49570f4f80372/src/preflight_ai/app/v07_worker.py#L44
[src-queue]: http://192.168.16.90:8888/caoke/nanhang-preflight-ai/-/blob/1f9ca2c00aacd0bc1b6b62bca0c49570f4f80372/src/preflight_ai/modules/sop_review/v07_queue.py#L108
[src-final]: http://192.168.16.90:8888/caoke/nanhang-preflight-ai/-/blob/1f9ca2c00aacd0bc1b6b62bca0c49570f4f80372/src/preflight_ai/modules/sop_review/v08_final_evidence.py#L145
[src-minutes]: http://192.168.16.90:8888/caoke/nanhang-preflight-ai/-/blob/1f9ca2c00aacd0bc1b6b62bca0c49570f4f80372/src/preflight_ai/modules/meeting_minutes/v07.py#L505
[src-anchors]: http://192.168.16.90:8888/caoke/nanhang-preflight-ai/-/blob/1f9ca2c00aacd0bc1b6b62bca0c49570f4f80372/src/preflight_ai/modules/meeting_minutes/_v07_coverage.py#L9
[src-store]: http://192.168.16.90:8888/caoke/nanhang-preflight-ai/-/blob/1f9ca2c00aacd0bc1b6b62bca0c49570f4f80372/src/preflight_ai/platform/sop_v07_store.py#L19
[src-api]: http://192.168.16.90:8888/caoke/nanhang-preflight-ai/-/blob/1f9ca2c00aacd0bc1b6b62bca0c49570f4f80372/src/preflight_ai/app/v07_api.py#L119
[src-service]: http://192.168.16.90:8888/caoke/nanhang-preflight-ai/-/blob/1f9ca2c00aacd0bc1b6b62bca0c49570f4f80372/src/preflight_ai/modules/sop_review/v07_service.py#L120
[src-runtime]: http://192.168.16.90:8888/caoke/nanhang-preflight-ai/-/blob/1f9ca2c00aacd0bc1b6b62bca0c49570f4f80372/src/preflight_ai/platform/sop_v07_runtime.py#L67
[src-sender]: http://192.168.16.90:8888/caoke/nanhang-preflight-ai/-/blob/1f9ca2c00aacd0bc1b6b62bca0c49570f4f80372/src/preflight_ai/app/v08_sender.py#L19
