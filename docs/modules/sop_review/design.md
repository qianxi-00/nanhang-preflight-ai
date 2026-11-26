# V0.8.0 分阶段 SOP 识别与协作纪要设计

> **设计契约草案，非当前实现说明。** 本次变更定义 0.8.0 目标；配套接口说明、OpenAPI 与契约检查描述该目标，不改变现行运行时代码或已部署接口行为。现有 Demo/运行基线仍是 V0.7；实施完成前不得把本稿描述成已上线能力。业务后端负责规则快照、已确认 ASR、会议元数据及正式归档；算法只消费冻结输入并产生可溯源判定。录音、ASR、权限和业务数据入库不在本算法仓职责内。

## 1. 来源、效力与变更边界

### 1.1 需求来源与优先级

| 来源 | 相关锚点 | 本稿采用方式 |
|---|---|---|
| [V0.2 需求](../../需求文档/航前协作需求规格说明书V0.2.docx) | §2.2.1 原图（DOCX 第 10 页）；§2.2.2 轮次、输入输出与异常表（第 11–14 页） | 采用“冻结快照—主会识别—补录识别—会末完整复核”的业务骨架，并保留尾段等待、短主会直接最终校验、失败重试固定范围、校验失败与未覆盖分离、超模型上下文容量不得截断等边界。第 10 页原图还画有主会 10 分钟后台预检、结束时末检、补录轮转及全量最终输出；其 10 分钟是原图/示例建议，不是本次 20/180、5/30 的触发配置。 |
| 根仓库指定 [V0.7 需求原件](C:/Users/15146/Job%20Coding/NanHang/docs/%E9%9C%80%E6%B1%82%E6%96%87%E6%A1%A3/%E8%88%AA%E5%89%8D%E5%8D%8F%E4%BD%9C%E9%9C%80%E6%B1%82%E8%A7%84%E6%A0%BC%E8%AF%B4%E6%98%8EV0.7.docx) | §2.2.2 第 3–5 项及“模型调用的触发、输入和输出”表；§2.3.2 第 1、4–7 项；§3.1.3.3–3.1.3.4；§3.2.3.1–3.2.3.3 | §3.1.3.3(5–6) 主会全覆盖进纪要、否则展示原遗漏，补录更新勾选；§3.1.3.4 按风险、事项类别、配置顺序排原遗漏；§3.2.3.1–3 的分母为规则数，纪要有实际问答/纠错、原遗漏一规则一行。§2.3.2 区分主会纠错 A（蓝）、补录实讲 B（绿）、仍遗漏 C（红）。旧 §2.2.2 示例允许“相关主会发言”进入补录模型，此项在 0.8.0 禁止；“汇总整理”读全部转写则保留，并明确仅独立的全场纪要终审可跨阶段重审所有规则。 |
| [iPad V3 会中与补录页](<../../原型/ipad端V3(1).html#L56431>)、[遗漏行/补录展示](<../../原型/ipad端V3(1).html#L62020>)、[AI 纪要入口](<../../原型/ipad端V3(1).html#L61864>)；[后台 V6 规则配置](<../../原型/后台V6(1).html#L2283>) | 原型组件与交互 | 用于说明 UI 的主会结束、遗漏清单、规则字段与纪要入口，不是覆盖语义、回调或模型输入的判定依据。原型文件与用户指定的根仓库 `C:/Users/15146/Job Coding/NanHang/docs/原型/ipad端V3(1).html`、`后台V6(1).html` SHA256 分别相同：`804a078944e5079514f6467975b35ba746f141b951653459490bcb7af03d2142`、`f7b215445ff8db5559b09312f16524acd37512e8e82531766e264473362f8497`。 |
| [已确认项目边界](../../ai-work/memory/sop-boundaries.md#L3-L6)、[静态规则快照](../../静态SOP.json) | 全文会后复核；权威输入与保留边界 | 整场纪要必须独立重审主会与补录，不以阶段结论代替原文。当前导出有 13 条启用规则、43 个识别点、`coverageMode=any`；这些只是当前规则数据，不限制接口支持其他规则模式。 |
| 当前 V0.7 代码 | [转写契约](../../../src/preflight_ai/contracts/sop_v07.py#L71-L89)、[路由](../../../src/preflight_ai/app/v07_api.py#L117-L140)、[阶段审查](../../../src/preflight_ai/modules/sop_review/v07_review.py#L660-L704)、[Worker](../../../src/preflight_ai/app/v07_worker.py#L79-L92)、[任务结算](../../../src/preflight_ai/modules/sop_review/v07_queue.py#L96-L127) | 仅作为“现状差异”证据，详见 §1.2。V0.8.0 行为尚未实现。 |

指定的 V0.7 原件 SHA256 为 `d9b438d5f104fd5b39be8491182e7d1dd7e7653e0c64372b16c90fe887be9bd4`；工作树内旧文件 `docs/航前协作需求规格说明书V0.7.docx` SHA256 为 `92a113746cf0ca78aec7c6ae4e328e0d9b72eea20967103858b1c9b9dd376d4f`，两者不同。引用与核对以用户指定的根仓库 `C:/Users/15146/Job Coding/NanHang/docs/需求文档/航前协作需求规格说明书V0.7.docx` 为准，不把工作树副本误称为原件。V0.2 §2.2.1 的图已直接查看原页图；不能只凭 DOCX 文本转换推定流程图内容。

### 1.2 0.8.0 相对原需求和现行运行时的明确变更

| 主题 | V0.2 / V0.7 需求或现行 V0.7 运行时 | 0.8.0 设计合同 |
|---|---|---|
| 主会封口 | 当前 `TranscriptBatch` 只允许补录批次 `is_final=true`；主会由独立 `POST /meetings/{meeting_id}/main/end` 封口。 | 主会与补录统一由 `POST /transcripts` 上的 `is_final=true` 封口。尾段数据可在该批中；已收到文本后也允许空 `segments: []` 最终标记。删除 `/main/end` 路由。 |
| 主会实时结果与覆盖率 | 当前存在 `MAIN_LIVE` 后台识别任务，但 `GET` 状态对该类任务返回 `404 TASK_NOT_FOUND`（[任务状态过滤](../../../src/preflight_ai/modules/sop_review/v07_service.py#L250-L254)）；不过现行 `_assemble` 对普通 live 也计算 `coverage_rate`（[覆盖率组装](../../../src/preflight_ai/modules/sop_review/v07_review.py#L412-L448)），补录 live 任务也可查询；V0.7 旧需求只明确不展示主会预检给 iPad。 | 主会实时识别严格内部使用：不供前端/业务结果页读取、不回调、不产生或输出覆盖率/百分比；补录 live 仅给当前原遗漏范围逐点勾选状态，`coverage_rate` 只在 `phase_final=true` 时存在。 |
| 阶段末检 | 当前 `review(phase='final')` 走全文终审语义并允许全规则。 | 主会末检和补录末检只读取各自阶段全部已确认 ASR，并只识别该阶段仍缺的候选要点；封口不授权重判已覆盖点。补录识别严格受主会原遗漏限制。 |
| 补录输入 | V0.7 示例表允许补录模型读相关主会发言。 | 模型输入只有补录阶段全部已确认 ASR、冻结规则范围、结构化累计基线和继承证据引用；严禁把任何主会转写原文喂给补录识别模型。 |
| 全场纪要 | 当前要单独调用 `minutes/generate`；Worker 基于锁定的整场来源运行审查和纪要生成。 | 主会全覆盖（100%，未开补录）成功时自动入队纪要；任何成功的补录封口末检都自动入队，即使仍有遗漏。只有不完整主会下业务后端显式选择跳过补录，才由其手动触发纪要。 |
| 结果投递 | 当前仅有 `GET /tasks/{task_id}` 查询，没有契约化 outbox 回调。 | 4 条入站路由 + 1 条出站回调；终态通过事务 outbox 主动推送。GET 仅用于补偿修复，不做常态轮询。 |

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
    S -->|是：随尾段数据或先前文本后的空标记| F[等待尾段/在途同阶段任务结算，封口该阶段全部文本]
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
    A-->>B: 201：ready + snapshot/task refs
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
- 对某阶段的封口提交：同一 meeting/phase 行锁下核对阶段、`last_seq`、批次和封口状态，原子记录封口及最终审查任务。等待已启动的本阶段普通轮结算；尚未启动的轮次吸收进末检。前轮失败可按冻结范围有界重试；末检只基于同阶段锁定全文和最后成功基线执行，不允许失败状态推进已审游标。主会封口与补录开启互斥，补录只能在主会末检成功且存在 `omitted_rule_ids` 后开启。
- `minutes/generate` 是唯一人工纪要入口，请求体严格为 `{ "supplement_used": false }`，仅用于主会不完整且业务后端明确跳过补录；纪要用的会议元数据已在 `meetings/start` 冻结，不由该请求再次覆盖。所有阶段输入必须封口，正在进行或已封口的补录路径拒绝人工 minutes；已封口补录由算法自动排入 minutes。重放按该操作的幂等键返回同一任务，不得并建纪要任务。
- GET 返回当前指定任务，不是事件订阅接口。正常流程由 HTTP 受理回执和 callback 推进，不以周期 GET 轮询代替 callback。

### 3.3 自动生成决策与并发去重

1. 主会封口末检仅在完整快照全规则覆盖率严格为 `100%` 且补录从未开启时，才和成功末检终态一起自动 enqueue `minutes_generate`。不完整主会不自动 enqueue。业务后端若明确跳过补录，调用 `POST /minutes/generate` 才可继续。
2. 补录封口末检成功时无条件自动 enqueue `minutes_generate`，即使其累计结果还有未覆盖规则；剩余遗漏由全场终审按全量原文形成最终结论。封口任务成功不依赖纪要成功，纪要失败有自己可重试/重提的任务状态。
3. 会议行锁及持久化 disposition 门闩串行化“不补录、手动生成”与“首个补录批次”竞争：先成功提交者确立分支。若 skip/manual 先提交，状态标记 `supplement_skipped`，后到补录批次拒绝；若首个补录批次先提交，状态标记 `supplement_open`，手动 minutes 请求拒绝，待唯一补录封口成功后自动入队。所有重试沿用 task idempotency key，会议 + 快照 + 封口输入版本的唯一约束/等效事务门闩禁止双建任务。不得通过“先生成两份、后取消一份”处理竞态。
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
- 超时/连接中断、`408`、`429`、`5xx` 退避重发相同 event id/seq/body；鉴权和永久 schema 错误进入告警/人工修复队列，保留足够重放信息。较新 event 不越过同 meeting 未确认的前序事件；不同 meeting 可并行。重发不得重复模型执行。
- 主会普通 live 内部任务不创建任何业务可见 callback 事件；主会只有封口末检终态可推。补录普通已完成增量可回调不带 `coverage_rate` / percentage 的累计全规则/逐点快照，业务只更新主会原遗漏范围勾选状态；`CoverageResult.coverage_rate` 仅在 `phase_final=true` 时出现，所有阶段封口及全场纪要结果均为 `phase_final=true`。每个成功主会全覆盖封口（无遗漏）或成功补录封口事件携带 `next_minutes_task_id`；未自动创建下游纪要任务时省略。minutes 自身成功/失败也是终态事件。
- callback 不可达不影响 worker 完成后续任务、纪要生成或成功结果；HTTP 回调 `204` 表示后端持久接收，不是算法完成任务的前置条件。GET 只对已知 task id 做补偿查询/核对，不能作为持续轮询流量。

## 4. 轮次调度、阶段性识别和 LangGraph 执行

### 4.1 普通增量调度默认值

| 轮次 | 最小未审新段 | 首个未审段最大等待 | 是否对业务显示 |
|---|---:|---:|---|
| 主会普通内部轮 | `main_review_min_segments=20` | `main_review_max_wait_seconds=180` | 否：仅内部工作/基线，无 callback、无 rate |
| 补录普通增量轮 | `supplement_review_min_segments=5` | `supplement_review_max_wait_seconds=30` | 仅逐点完成状态可推送/打钩，无覆盖率 |

计时由数据库首次成功接收的未审段 `received_at` 驱动，达到段数 **或** 最早未审段等待到期即触发。到期需可在无新 HTTP 请求时由持久计时扫描唤醒，重启后继续。空闲无新段不创建到期任务；收稿重放不得重置计时。当前 V0.7 整合方案保留此组运行配置，V0.2 图里的 10 分钟只作为来源差异记录，不能与之混为一项阈值。触发值为可配置的运行初值，需用合成/已授权脱敏样本测量并由运行验收签收。

同阶段最多 1 个运行槽和 1 个 coalesced pending 槽。运行时固定 `target_seq`、最后成功 baseline、快照版本、任务预算；后续新段只合并到一个待执行 ID，其时钟从最早段首次持久接收时起算。封口时未开始的普通任务吸收到 seal review；已运行轮先结算。前轮失败/重试耗尽不推进 `reviewed_seq`；新段或封口后按冻结输入重试/末检，不能反复对相同失败范围无界自动新建任务。

### 4.2 LangChain/LangGraph 识别工作流

V0.8.0 继续使用 LangChain 适配获准模型、超时、限流与受约束结构输出，以 LangGraph `StateGraph` 管理固定工作流；不引入 Deep Agents 运行依赖。模型平台、调用配置、数据库及 checkpoint 在 `platform/`，规则/识别逻辑和提示词在 `modules/sop_review/`。单次语义判定先结构化输出，再由程序校验引用来源、候选点与快照；依据提供方支持选择原生 structured output 或 tool schema，API 错误归任务失败。

| 节点 | 持久/临时输入 | 工作及不变量 |
|---|---|---|
| `load_review` | task id、冻结 rules、phase/sealed cursor、阶段文本范围、上一成功基线及引用 | 载入有序已确认原文；为主会只加载主会，对补录模型上下文只提供补录原文、结构化 main baseline 和继承证据引用，不加载主会 transcript text。全场 minutes 工作流另按 §5 装载所有阶段原文。 |
| `plan_review` | 候选点、规则阶段、预算、窗口设置 | 主会 live 选当前缺点；main final 全快照但只选仍缺点；supplement 两种轮次只从 main `omitted_rule_ids` 内仍缺点选。以快照 SOP stage 组块，超限稳定拆分规则/点组。 |
| `review_group` | `Send` 的 group key、窗口、候选点、原文锚点和版本 | 仅处理当前阶段文本。检查问答链、跨段指代、肯定/否定、条件、前后矛盾与更正；返回逐点状态、原因和支持/反证段引用。无候选不调用模型。旧已覆盖点不因阶段封口而被重判。 |
| `counter_review` | 当前轮候选缺点的新增证据/冲突线索及同一阶段原址 | 仅核验当前候选点在本阶段新增文本中的证据一致性，可在该候选集合内修订本轮判定；不为已覆盖点建立 counter work，不回读已覆盖点去撤销其结论。主会/补录封口绝不调度任何已 covered 点，且不全局重扫、不跨阶段借文。 |
| `reduce_review` | 计划清单、每组产物引用、baseline | 校验每项工作键恰好存在一次，段范围正确、引用逐字有效、点完整无多余、来源阶段允许。合并不依赖完成顺序，重算 `any/all`、规则状态和候选覆盖；不完整或冲突即失败，不发布部分组结果。 |
| `publish_review` | 完整结果、输入/基线版本、lease、task | DB 短事务校验租约、阶段和上界仍一致，原子写结果、终态与 reviewed cursor；主会最终写 `omitted_rule_ids`。补录封口在同事务 enqueue minutes（自动）并写 outbox。 |

所有输出保留 source refs；程序根据有效点结果重算规则状态、覆盖率（只用于封口/最终结果）、遗漏 ID 和顺序。主会会中绝不向业务 API 返回率；补录 live 可显示逐点打钩但不产生全局率。主会实时模型结果在内部任务表/累积基线，读取权限只允许算法 Worker 和必要运维。

### 4.3 全历史、切窗与模型负载

- 每次审查的系统提示、冻结规则、候选点、原文和结构 schema 一起计入预算；默认每请求输入上限 `500000`、输出上限 `64000`，分别硬性控制。先缩小规则组，再按阶段及序号连续分窗。相邻窗重叠 `2` 段，记录完整扫描范围和重复原址以供 reducer 去重。窗口组不得因规则阶段/发言顺序错配。
- 单段超过上下文时按稳定字符/句边界切连续片段，保留原 `phase/segment_id/seq` 和内部偏移；证据仍定位到原分句及可验证连续子串。所有锁定文本都要纳入计划清单；不能截断末尾、只摘要代替原文、或将未读窗口当未覆盖。窗口无法完整遍历则任务失败，保留上一有效结果。
- 多窗口支持跨窗回答、远距补答、代词、否定、条件、更正与前后矛盾的原址合并和定向回读；模型提供引用，程序逐字校验并保持原始时间来源。一段可被多个规则使用，同一段在重叠窗口中只按原址计一次。不能确定的语义问题记作 `uncovered`，不能伪造事实。
- 所有节点/纪要模型调用共用每会议并发初值 `3`、服务全局 `6`，通过 worker 共享限流器适用于多进程/多实例；排队、超时和预算指标可观测。以环境配置锁定模型、提示词/结构版本和调用参数，不把未经授权的真实会议转写发送给模型。
- LangGraph checkpointer 使用 task/execution generation 构成 thread_id；checkpoint 只存工作键、游标、预算计数、版本和业务 DB 引用，不写原文全文、完整 prompt、凭证或人员身份。业务暂存按 `(task_id,generation,work_key)` 幂等；lease fencing 防止旧 Worker 发布新结果。重启恢复同一任务/版本，计划变化需新 generation。

## 5. 全场协作纪要与最终覆盖

### 5.1 独立全场复核

纪要不是“阶段结果相加”，也不是只重审红色遗漏。minutes task 在受理/自动入队时冻结规则快照、会议 metadata、所有阶段封口上界及主会/补录文本版本，确认所有 ASR 尾段已结束。全场读取主会和补录的完整确认文本，逐条重查快照中的**所有规则、所有识别点**，包括主会阶段此前已标 covered 和从未列入遗漏的项目。阶段结果与证据仅作为基线和校验对账，不可限制终审候选；终审可改正其状态，但不可改写既有证据的原始来源。

`MeetingInfo` 在创建会议时校验必需字段，元数据来自业务后端的权威记录并随 snapshot/meeting version 冻结；自动 minutes 只引用该冻结值。缺失/非法必需字段在 meeting creation 时失败，不能到终审时补猜或以空字符串替代。对 `meeting_info` 中可选值保留“未知/未提供”，不从原文推断航班、人名或业务数据。

```mermaid
flowchart LR
    A[锁定全快照/必要会议元数据] --> B[等主会及必要补录均封口并可完整读取]
    B --> C[全文分窗扫描：主会 + 补录]
    C --> D[对全部规则/要点重新判定]
    D --> E[整理议题、问答、案例与证据]
    E --> F[核验来源、片段、覆盖逻辑及差异]
    F -->|有效| G[原子发布 minutes + final_sop_coverage；reconciliation 写为内部审计数据]
    F -->|可修复| E
    F -->|不可修复/预算尽| H[失败，旧有效结果保留]
```

### 5.2 图二/图三结果和证据归属

- `final_sop_coverage` 每个规则和点只出现一次，按冻结 SOP stage / 顺序输出。程序重算 `missing_points`、`covered_by`、`omitted_rule_ids`、`coverage_rate`。阶段与全场结果按一个成功版本携带，图二和纪要必须取同一 task 的原子结果。
- 主会蓝色正文只用主会原文；纪要终审发现“主会此前误判遗漏、主会全文已有支持”时可以改为 covered 并归蓝色正文。补录绿色正文只呈现主会原遗漏中由真实补录内容提供有效支持的项目。最终红色遗漏来自终审全规则重算后仍 uncovered 的规则。一个旧遗漏最终由主会纠错、补录新增证据或仍未覆盖，分别归蓝、绿、红；不要把基线遗漏清单原样复制为最终遗漏。
- 逐点证据的 `phase/segment_id/seq/quote/time` 必须能回到锁定原文，`quote` 为原段中非空连续子串；`covered_by=main|supplement` 根据产生必要支持的阶段证据计算，未覆盖为 `null`。跨阶段 `all` 可分别引用主会和补录证据；不改写一方来源。会议整体终审能利用所有阶段文本理解语境，但公布的每条依据仍引用实际原文来源。
- 纪要建议保留业务模板：会议信息、主会正文（蓝）、补录正文（绿，有内容才显示）、最终遗漏（红，有内容才显示）。主文按 SOP 阶段→议题→内容块排序；普通正文、真实问答、归纳问答、案例及其他会议事项各自必须有可定位证据。QA 不得杜撰回答；更正使用更正后的结论并保存正反证脉络；其他事项 `rule_id=null` 且不计覆盖。补录纪要视图沿用主会遗漏 ID 与规则排序，展示补录已命中/仍缺，不另算覆盖率。
- `reconciliation` 对主会基线和补录基线逐点记录 final status/evidence 的差异、原因、来源 task id 和 final 版本。保证纠错可审计，不能仅记录“已更新”或丢弃旧阶段结果。

### 5.3 结构输出、证据核验和修复预算

纪要 agent 节点将不可信会议文本、规则和系统指令分隔。模型输出受约束结构与锁定原文地址；程序从本次已读窗口中抽取逐字引文，不接受模型生成的新事实、人名、回答或时间。结构化内容保留原文中的条件、否定、未确认、计划、要求、已完成等状态。原文仅提问时保留未回答问题，不补造答案；真实 QA、多答、跨段补答和后续更正按来源序列化；案例需标明实际展开与未展开。

每任务尝试最多定向修复 `2` 轮，每轮最多回读 `3` 个原文定位点（含必要邻段）。修复不重放未受影响的已验证工作，但必须重验本轮相关的内容结构、规则/点覆盖、证据片段、phase、规则归属及汇总字段。可选非必要案例/归纳块在不影响业务结论时可丢弃并留原因；全量扫描、所有规则点结论、支持证据、三色归属、关键事实和最终结构为关键校验。预算耗尽、无法完整读取或伪证据属任务失败，先前有效结果保留；语义证据确实不足则成功产出 `uncovered`。

## 6. 持久化、恢复与数据保留

业务 PostgreSQL 是算法服务任务和结果真源。会议快照、确认转写副本、回执、阶段游标/封口、任务与租约、尝试、已验证工作产物、minutes、阶段基线、对账和 callback outbox 按会议版本保存。业务后端仍持有规则/转写权威原件并负责正式业务归档；算法不得反写原始 ASR。

| 场景 | 0.8.0 处理要求 |
|---|---|
| 缺号/尾段未齐 | 不封口不自动生成；按原 batch id 对账补传，确认已持久接收再发 `is_final=true`。已收文本后允许空最终批。 |
| 模型超时、限流、坏结构/引文、上下文超限 | 固定同一任务范围有界重试/修复；完整检查失败时任务失败而非低分或遗漏。保留旧成功状态，不发布部分 reducer 结果。 |
| Worker 重启/lease 过期 | 相同 task/generation 恢复 verified group artifact；租约 fencing 阻止迟到 worker 写入；不复用未经校验的缓存。未知模型调用结果可在预算内重调，幂等工作键防重复发布。 |
| 任务完成事务内崩溃 | task terminal、阶段游标、自动纪要 task（如有）和 outbox 单事务；回滚则都不可见，重入读已提交结果，不重复推模型或 enqueue。 |
| callback 不可达/重复/乱序 | outbox 按 meeting event_seq 重试原事件并串行交付；模型任务可继续。后端先去重、持久更新再 204。任务 GET 作为已知 ID 的补偿/排障读取。 |
| 纪要/覆盖失败 | 不替换当前有效图二图三；错误码与 retryable 单独呈现，业务 `uncovered` 不误报为 API/模型失败。新纪要重试必须使用相同冻结输入或新明确版本。 |
| 数据清理 | 转写、提示/模型消息和业务证据只存于批准的数据边界；日志仅记录 ID、阶段、范围、耗时、token、计数与错误码。授权范围、留存、备份和删除期限上线前由双方确认；清理覆盖 checkpoint、暂存与 outbox 正文副本。 |

## 7. 对外结果字段约束与后续联动

- 补录普通 live 可携带不含 `coverage_rate` / percentage 的累计全规则/逐点快照；业务页面仅更新主会原遗漏范围内的勾选状态。主会 live result 不对外。封口结果才包含其阶段的完整快照规则和点；纪要结果包含整场 `final_sop_coverage` 和 `minutes`；reconciliation 为内部审计数据。
- 成功和失败是任务终态；业务 `uncovered` 是成功识别状态。所有终态含 meeting/task/kind、输入版本、阶段范围与处理耗时等追溯信息。自动封口终态的可选 `next_minutes_task_id` 只表示纪要 task 已在同事务创建，不表示纪要已完成。
- 接收端行为与双方待确认项见[后端结果接收手册](backend-result-receiver.md)；本设计与配套接口说明、[OpenAPI](openapi.json)共同定义 V0.8.0 目标。运行时代码仍需后续实现与验收，本稿不表示该能力已部署。

[0.8.0 设计验收表](acceptance.md) 将文档合同、未来行为测试、当前实现差距与模型/生产验证分开；当前运行代码仍是 V0.7：可查阅源码差异见 §1.2，[V0.7 Demo 运维说明](demo-runbook.md)记录当前运行基线；二者都不能作为 0.8.0 已实现能力的证据。
