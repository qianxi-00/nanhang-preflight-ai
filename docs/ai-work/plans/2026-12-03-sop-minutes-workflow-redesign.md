# SOP 审查、协作纪要与模型编排中间层改造优化方案

> **状态**：设计评审稿（2026-12-03）  
> **适用范围**：`sop_review`（SOP 识别与阶段终审）、`meeting_minutes`（协作纪要生成）及模型编排网关层（`platform/`）。`qa` 本轮保持现有能力与网关接口兼容；`risk_interpretation` 仅在网关路由层预留能力槽位。

---

## 1. 文档定位、需求基线与硬约束

### 1.1 需求基线（以 `dev` 最新 V0.7 为准）

本方案以当前 `dev` 工作区最新版需求规格说明书（`docs/需求文档/航前协作需求规格说明书V0.7.docx`）为唯一业务准绳，核心业务与时效要求如下：

| 业务环节 | V0.7 核心需求锚点 | 本方案对应指标/约束 |
|---|---|---|
| **主会末检** | 乘务长结束主会议且尾部转写收齐后，原则上约 30 秒内输出遗漏事项清单 | **硬红线：端到端 E2E ≤ 60 秒（P95）**，目标 P50 **15–25 秒**、P95 **≤ 38 秒** |
| **主会预检** | 主会后台增量识别不面向 iPad 展示，用于提前消化文本、缩短会后等待 | 低频大窗预检 + 封口抢占取消，消除对末检的队头阻塞 |
| **会议补充** | 仅针对主会遗漏规则；实时打钩更新；新增 **1 小时补录时效**（超时未开始补录由业务侧默认触发纪要生成） | 单次实时增量端到端 **8–18 秒**（P95 ≤ 25 秒）；**严禁向补录识别模型提供任何主会转写原文** |
| **纪要生成** | 主会全覆盖自动入队，或补录封口 / 跳过补录触发；须读取主会与补录全文做独立终审并纠正主会误判；按三色（蓝主会含纠错、绿补录、红最终遗漏）输出；支持一次协作会关联多航班 | 端到端 **70–140 秒**稳定交付（≤ 180 秒上线），成功率 **100%**，彻底消灭 `TASK_DEADLINE` / `MODEL_OUTPUT_LIMIT` |
| **未来演进** | 预留动态风险 SOP 规则快照与 AI 风险解读（16 项固定单因子 + 组合规则） | 网关通过能力路由表预留 `wf_risk_interpret` 等独立能力槽位 |

### 1.2 代码基线与工程红线

- **代码基线**：候选集成树 `agent/abc-dev-integration-20261202`（HEAD `0730156`，含 `e589aea` 有界修复预算/独立步骤并行、以及 `13e0d11` 纪要扫描按 4 条规则拆批）。
- **不可突破的红线**：
  1. **逐字连续引文强校验不变**：所有覆盖判断与纪要正文的 `evidence` 必须携带真实 `phase / segment_id / seq` 与原文连续子串，严禁编造、拼接或跨阶段伪造来源。
  2. **业务结果与技术失败严格分离**：语义不足/含糊归为 `uncovered`，超时、输出截断、格式错误归为任务失败，不得用 `uncovered` 掩盖技术故障。
  3. **事务与一致性边界不变**：沿用 PostgreSQL 行锁、租约心跳、`FencedSaver` 断点恢复与 Outbox 按 `event_seq` 有序投递。
  4. **验收口径不变**：不通过修改金标、放宽评分器或削弱校验规则换取测试通过。

---

## 2. 现状卡点量化诊断

### 2.1 真实主会 1 倍速回放定量汇总

以下数据均来自本地回放产物（同一素材：156 段主会已确认 ASR + 24 段合成补录、13 条规则 / 43 要点、`deepseek/deepseek-flash`、64KB 输入预算 / 32,768 输出上限、单次 180 秒、纪要 600/1200 秒 deadline）：

| 回放实验 | 代码版本与配置 | 主会末检 `main_final_review` | 补录实时 `supplement.live` | 纪要生成 `minutes_generate` | 最终结果与核心失败点 |
|---|---|---|---|---|---|
| `abc-replay-openai-reliability` | `e589aea` / OpenAI / `reruns=1` / 600s | 排队 **76.6s** + 执行 **39.1s** = **115.8s**（7 次调用，输出 25,356，reasoning 22,476 占 **88.6%**） | 6 个任务中 2 个 `MODEL_INVALID_OUTPUT`，端到端 35.7–108.9s | 48 次调用，执行 419.9s（排队 630.1s）；`aligned-3/rerun/1/scan/0/0` 消耗 29,777 reasoning token 触顶 32,768 | `passed=false`（`MODEL_OUTPUT_LIMIT`） |
| `abc-replay-dify-reliability` | `e589aea` / Dify / `reruns=1` / 600s | 排队 **33.6s** + 执行 **151.5s** = **185.1s**（6 次调用，均耗 53.6s + 回读 41.4s） | 6 个全部成功，端到端 63.0–107.2s | `final-evidence:point` 19 次（719.4s）+ 扫描 3 次（2 次 180s 超时 + 1 次 173.2s `length` 截断） | `passed=false`（`MODEL_OUTPUT_LIMIT`） |
| `abc-replay-openai-reliability-3` | `13e0d11` / OpenAI / `reruns=3` / 600s | 排队 **0.1s** + 执行 **38.7s** = **38.8s**（未撞车在途 `main_live`） | 7 个任务中 1 个 `MODEL_INVALID_OUTPUT`，端到端 63.1–107.7s | **65 次调用**，输入 435,381 / 输出 372,868，其中 **338,930（90.9%）为 reasoning token**；4 轮累计仍超时，第 4 轮刚进 `draft` 仅剩 ~22s | `passed=false`（`TASK_DEADLINE`） |
| `abc-replay-openai-reliability-4` | `13e0d11` / OpenAI / `reruns=2` / 1200s | 正常运行 | — | 在 1,508.6s 时因网关/连接断流 `RemoteProtocolError` 中止（55 次调用） | `completed=false`（无任务结论） |

`abc-replay-openai-reliability-3` 中纪要任务 65 次调用的步级耗时拆分：

| 调用步骤 | 调用次数 | 累计模型时间 | 输出 Token | Reasoning Token | 主要问题 |
|---|---:|---:|---:|---:|---|
| `sop-review` 终审初扫 | 6 | 518.5s（均 86.4s） | 60,242 | 54,838 | 按 `sopStage` 拆 5–6 组重复读全文 |
| `sop-review` 终审回读（含 split） | 8 | 250.3s | 32,004 | 28,056 | 强制对全部正例二次回读 |
| `final-evidence:main-search` + `repair` | 15 | 521.9s | 58,017 | 52,927 | 1 次主会补查 + 14 次 repair |
| `final-evidence:point` 逐点裁决 | 23 | 948.5s（均 41.2s） | 104,505 | 98,238 | 轻微引文偏移触发 23 点逐一裁决 |
| `minutes/.../scan`（每批 ≤ 4 规则） | 9 | 1,196.7s（均 133.0s） | 115,658 | 102,774 | `align_final_evidence=True` 时强行串行执行 |
| `minutes/.../draft` | 3 | 65.8s（均超时） | 0 | 0 | 剩余预算不足 22s 全部被掐断 |

### 2.2 四大根因与源码定位

#### 卡点 A：隐形推理炸弹（~90% 时延与 Token 消耗在 Reasoning）
- **实测证据**：无论直连还是 Dify，输出 token 中约 **88.6%–90.9%** 为 `reasoning_tokens`。在 `13e0d11` 将纪要扫描拆到每批 ≤ 4 条规则后，单批仍需 **130–180 秒** 与 **20,000–30,000 reasoning token**，证明推理开销主要随“提示词复杂度 + 文本长度”而非规则数量线性下降。
- **代码卡死**：`src/preflight_ai/platform/dify_model.py:90` 硬性禁止设置 `v07_model_thinking`（`settings.v07_model_thinking is not None` 直接判为 `MODEL_NOT_CONFIGURED`），且当前单 Workflow 只能绑死一个推理模型，无法针对不同子任务关闭 thinking 或切换非推理快模型。

#### 卡点 B：主会末检突破 1 分钟红线的四重叠加
1. **在途 `main_live` 队头阻塞（33–77 秒）**：`src/preflight_ai/modules/sop_review/v07_service.py:195-202` 仅将 `status == 'queued'` 的主会增量轮标为 `absorbed`；对于已处于 `running` 的主会内部任务，同一会议任务链严格串行，导致 `main_final_review` 必须干等正在跑模型的前序 `main_live` 彻底结束。
2. **高频全历史重扫放大撞车**：`src/preflight_ai/platform/config.py:24-25` 默认 `main_review_min_segments=20`、`main_review_max_wait_seconds=180`。156 段主会触发了 **7 次** `main_live`（共约 40 次模型调用），每次向模型重传从第 1 段到 `target_seq` 的全部历史原文，导致末批封口极高概率撞上在途任务。
3. **按 `sopStage` 强制拆 5 组，全文重复发 5 遍**：`src/preflight_ai/modules/sop_review/v07_review.py:595-599` 无视总字节数是否超预算，直接按 `sopStage` 把候选规则分成 5 组；156 段主会原文远低于上下文上限，却仍被重复发送 5 份。再叠加 `src/preflight_ai/platform/parallel.py:4`（`limit=3`）与 `v07_model_per_meeting=3`，5 组只能分 2 波（3 + 2）串行完成，Dify 端执行耗时长达 **151.5 秒**。
4. **Dify 走 `json_mode` 拼大 Schema**：`src/preflight_ai/platform/dify_model.py:267` 仅使用 `json_mode`，把完整 JSON Schema 文本拼进 System Prompt，既增加输入长度与推理负担，又提高字段改写与 Schema 回显风险。

#### 卡点 C：纪要生成 65 次微调用风暴与 4 遍全文重扫
同一段主会/补录原文，在一次 `minutes_generate` 任务中被反复送给大模型多达 4 轮：
1. **全量正例无差别二次回读**：`src/preflight_ai/modules/sop_review/v07_review.py:729` 在 `phase == 'final'` 时，只要有 `positives` 就无条件再次发起逐点 `reread`（即使初扫结果清晰且无任何反证或 `needs_context`）。
2. **冲突分级缺失导致逐点裁决爆炸**：`src/preflight_ai/modules/sop_review/v08_final_evidence.py:428-438` 中，只要阶段基线与独立终审在段址或引文切片上不完全重合，哪怕两者都稳定判 `covered` 且都来自 `main`，也被视为冲突，进而在单场会议炸出 **19–23 个冲突点**，触发 `main-search` + **11–14 次 `repair`** + **19–23 次逐点 `_decide`**。
3. **纪要扫描强制串行执行**：`src/preflight_ai/modules/meeting_minutes/v07.py:578-587` 为追踪是否用掉一轮 `scan_repair_used`，在 `align_final_evidence=True` 时用一个阻塞 `for` 循环逐个串行执行 `items`（4 批 × 133 秒 ≈ **532 秒**），几乎直接吃光 600 秒任务预算。
4. **扫描与起草割裂重读**：`minutes/scan` 丢弃了终审已经定位好的规则证据，向每个片段附加大量 `clause_ends` 字符偏移数组（`v07.py:57`）重扫全文；随后 `draft` 再按 13 条规则 + 其他事项逐条发起 14 次独立的 `_draft_topic` 请求。

#### 卡点 D：现行设计对“类 Dify 编排平台”的五重架构错配

| 错配维度 | 现行实现 | 类 Dify Workflow/Agent 平台真实特性 | 后果 |
|---|---|---|---|
| **1. 调用粒度** | 把平台当作单节点 `Start → LLM → End` 透传代理，单次纪要发起 65 次微调用 | 编排平台每次运行都有鉴权、图编译、节点调度、日志落盘与网关建连固定开销 | 65 次微调用把平台开销放大 10 倍以上，远慢于粗粒度能力调用 |
| **2. Schema 契约** | `v07_review.py:139` 运行时 `create_model`；`v08_final_evidence.py:98` 用动态 `group_id` 作为 JSON 对象 key | 平台原生 Structured Output 需要预配置静态 JSON Schema，不支持动态字典键 | 被迫退回 `json_mode` 拼大段 Schema 文本，高频出现 Schema 回显与改写 `point_name` |
| **3. 模型分层** | 单一 `dify_workflow_id` 固定绑定 1 个 LLM 节点与参数 | 平台最擅长按业务节点/场景绑定不同模型（如快模型 vs 推理模型 vs 写作模型） | 简单任务被迫用慢推理模型，长文成文受限于推理输出上限 |
| **4. 传输模式** | `response_mode: blocking` 单次同步死等 130–180 秒 | 企业网关普遍有 60–120 秒 HTTP 空闲断连；平台端超时不会因客户端断连而中止 | 1200s 实验在 1508.6s 报 `RemoteProtocolError`；重试引发平台侧并发重算 |
| **5. 编排边界** | 平台只做最薄 LLM 透传，业务重试/合批逻辑全在 Python 内以高频率微调用循环 | 若全搬进平台又会丢失 PG 锁、租约与逐字强校验，且平台迁移成本极高 | 既没享受到编排平台的节点优化红利，又承受了跨网络代理延迟 |

---

## 3. 核心架构选型：单 Workflow vs 多 Workflow 深度对比与黄金分层

### 3.1 三种架构拓扑对比

| 维度 | 方案 A：单通用透传 Workflow（现状） | 方案 B：全流程巨型业务 Workflow（全部搬入平台） | 方案 C（推荐）：按“业务域 × 推理画像”拆分多专用能力 Workflow + 平台无关网关 |
|---|---|---|---|
| **平台迁移性** | 高（仅 1 条透传链） | **极差**：深度绑定特定平台循环/条件/数据库插件，换平台等于全部重写 | **极高**：平台侧仅托管标准化的纯语义能力 Workflow，更换平台只需换 Adapter |
| **模型与 Thinking 分层** | **不支持**：全业务被迫共用一个模型与思考配置 | 支持，但巨型图调试与版本回滚困难 | **原生支持**：快审用非推理快模型，冲突裁决用推理模型，成文用长文写作模型 |
| **原生 Structured Output** | **不支持**：输入 Schema 随请求动态变化 | 部分支持，但与状态控制耦合 | **全面支持**：每个专用 Workflow 固化静态 Schema，彻底告别 `json_mode` 拼装 |
| **逐字校验与事务一致性** | 由 Python 侧保证 | **极难保证**：无法与算法 PG 行锁、租约及 Outbox 同事务提交 | **完全保留**：状态机、并发控制、租约与逐字引文校验全部留在 Python 控制面 |
| **可观测与效果调优** | 65 次调用混在一个 `workflow_id`，Prompt 无法在平台独立迭代 | 单次黑盒运行，局部失败难断点续跑 | 按能力 ID 独立观测耗时/Token/成功率，各能力可独立调优 Prompt 与模型 |

### 3.2 黄金分层架构

```mermaid
flowchart TB
    subgraph CP["确定性控制面（Python FastAPI / Worker / PostgreSQL）"]
        API["入站收稿与封口：meetings/start, transcripts, minutes/generate"]
        STATE["状态机与隔离：PG 行锁、租约心跳、FencedSaver 断点、Outbox"]
        SCHED["任务调度：封口抢占取消、预算合批、短码 ID 映射（P01..P43）"]
        VER["确定性核验：逐字连续引文校验、规则 any/all 聚合、L0 自动对账、三色拼装"]
    end

    subgraph GW["平台无关能力网关（WorkflowGateway + CapabilityRouter）"]
        ROUTER["CapabilityRouter：按 capability_id 路由（支持灰度合并映射）"]
        ADAPTERS["Adapter 层：OpenAIAdapter / DifyWorkflowAdapter / GenericWorkflowAdapter"]
        TRANS["传输保活：SSE Streaming 首选 / Async Submit+Poll 备选 / 断连感知"]
    end

    subgraph SP["语义能力面（类 Dify Workflow / Agent 编排平台）"]
        WF1["wf_sop_stage_review：SOP 阶段快审（非推理快模型 / 静态 Schema）"]
        WF2["wf_sop_adjudicate：SOP 冲突精审（有界推理模型 / 静态列表 Schema）"]
        WF3["wf_minutes_compose：纪要阶段成文（长文写作模型 / 静态 Schema）"]
        WFR["预留槽位：wf_qa_answer / wf_risk_interpret"]
    end

    API --> STATE --> SCHED
    SCHED --> ROUTER --> ADAPTERS --> TRANS
    TRANS --> WF1
    TRANS --> WF2
    TRANS --> WF3
    TRANS -.-> WFR
    WF1 --> VER
    WF2 --> VER
    WF3 --> VER
    VER --> STATE
```

### 3.3 多 Workflow 能力矩阵（3 条核心专用 + 2 条预留）

| 能力 ID（`capability_id`） | 服务场景 | 推荐模型画像 | Thinking 开关 | 单次目标耗时 | 契约特征与节点职责 |
|---|---|---|---|---|---|
| **`wf_sop_stage_review`** | 主会预检、主会末检、补录实时、补录末检、终审初扫 | 非推理高速指令遵循模型（如非思考模式 deepseek-flash / 同级快模型） | **关闭**（`disabled`） | **8–18s** | 输入短码映射的要点字典 + 标号分段文本；输出静态列表 `[{point_code, status, explanation, evidence_refs, counter_refs}]` |
| **`wf_sop_adjudicate`** | 仅用于终审 **L1 实质冲突点**裁决 & 主会局部定向消歧 | 中高推理能力模型（有界 `max_tokens` 与 `reasoning_effort`） | **有界开启** | **15–35s** | 仅输入 1–6 个真正存在状态反转/正反证冲突的要点与局部上下文；输出静态列表裁决项，废弃动态 dict key |
| **`wf_minutes_compose`** | 纪要扫描候选提取（P0）或直接按 SOP 阶段归并成文（P1） | 长上下文稳定结构化写作模型 | **关闭**（`disabled`） | **12–25s** | 输入本阶段/批次规则 + 终审锚点 + 锁定分段文本；输出结构化纪要块（`paragraph`/`qa`/`case`）与原始 `seg_seq` |
| *`wf_qa_answer`*（预留） | 智能问答 FAQ 同义匹配、查询改写、文档生成 | 低延迟快模型 + 严谨引文模型 | 按需/关闭 | 2–10s | 暂保持现有直连与通用网关兼容，不纳入本轮强制改造 |
| *`wf_risk_interpret`*（预留） | V0.7 AI 风险解读（已触发因子展示文案 + 宣讲要点） | 结构化摘要/行业知识模型 | 关闭 | 3–8s | 接收固定单因子源数据、关联知识与配置提示词，输出展示内容与宣讲要点 |

### 3.4 灰度与零改造兼容机制

在目标编排平台尚未把 3 条专用 Workflow 全部配置上线前，**代码侧始终只面向 `capability_id` 编程**，通过网关配置文件即可实现平滑过渡：
- **单链过渡模式**：配置 `wf_sop_stage_review`、`wf_sop_adjudicate`、`wf_minutes_compose` 暂指向同一个通用 `workflow_id`，由入口变量 `task_profile`（如 `fast_review` / `adjudicate` / `minutes_compose`）在平台侧走 `IF/ELSE` 分流节点或共用默认 LLM 节点。
- **逐项切流模式**：当平台团队就绪某一条专用 Workflow 后，仅更新配置中的对应 `workflow_id` 与 `profile_id` 即可生效，无需改动 Python 业务代码。

---

## 4. 面向未来“非 Dify 类编排平台”的平台无关网关设计

因为后续可能切换至非 Dify 的同类 Workflow/Agent 编排平台，网关层必须彻底解除与 Dify 私有路径（`/workflows/{id}/run`）和响应格式的强耦合。

### 4.1 统一抽象接口

将当前 `platform/dify_model.py` 演进为平台无关包（如 `platform/workflow_gateway.py`），向上仅暴露统一协议：

- **`CapabilityRouter`**：维护 `capability_id -> RouteSpec(backend_type, endpoint, auth, workflow_id, profile_id, transport_mode, timeout_s, max_output_tokens)`。Worker 认领任务时把本任务用到的各能力 `RouteSpec`（非敏感指纹）一并冻结进任务 `plan`，确保租约恢复与重跑期间不跨配置漂移。
- **`WorkflowGateway.invoke(capability_id, request_envelope, deadline, quota)`**：
  - 标准输入信封（`WorkflowRequest`）：`capability_id`、`contract_version`、`system_prompt`、`user_payload`、`schema_id`、`output_tokens`、`idempotency_key`。
  - 标准输出信封（`WorkflowResponse`）：`raw_text`、`parsed_json`、`finish_reason`（归一化为 `stop | length | content_filter | error`）、`usage`（精确区分 `prompt_tokens` / `completion_tokens` / `reasoning_tokens`，未知为 `None`）、`platform_run_id`、`contract_version`、`profile_id`。

### 4.2 三类可插拔 Adapter

| Adapter 类型 | 适用场景 | 核心职责 |
|---|---|---|
| **`OpenAIAdapter`** | 直连 OpenAI 兼容模型网关（如 DeepSeek、内部 vLLM） | 保留当前每请求独立可取消异步客户端（`AsyncClient` + `asyncio.wait_for`），按能力路由直连不同 `model` 与 `thinking` 参数 |
| **`DifyWorkflowAdapter`** | 本地/测试期 Dify 1.20.0+ 实例 | 适配 Dify `/info`、`/parameters` 探测及 `/workflows/{id}/run`，支持 `blocking` 与 **`streaming`（SSE）** 双模式 |
| **`GenericWorkflowAdapter`** | 未来企业自研或第三方类 Dify 编排平台 | **配置驱动适配**：通过声明式映射配置请求 URL 模板、鉴权 Header、入参字段打包位置、响应 JSON Path（文本/状态/结束原因/用量/profile_id）及 SSE 事件解析规则，支持新平台在 1 天内零业务代码改写完成接入 |

### 4.3 传输层升级：SSE Streaming 优先 + 异步轮询兜底

1. **首选 SSE Streaming（保活 + 可立即取消）**：
   - 解决 `abc-replay-openai-reliability-4` 暴露的长连接空闲被企业反代掐断（`RemoteProtocolError`）的问题：只要平台节点在流式吐出 heartbeat、node progress 或 token chunk，TCP 连接即持续保活。
   - 当 Python 侧因封口抢占或 `TASK_DEADLINE` 到期需要取消调用时，客户端立即关闭 SSE HTTP 流，避免继续傻等至 180 秒。
2. **异步 `submit + poll`（超长单步兜底）**：
   - 若未来目标平台的单步推理超过网关 HTTP 长连接上限，支持 `POST submit -> run_id` + 间隔轮询 `GET status`，轮询间隔受控于 `TaskRuntime.remaining()`。
3. **重算与重试单一归属**：
   - 平台侧所有 Workflow **严禁开启节点级自动重试**；传输错误与有界修复预算全部由 Python 侧控制面统一管控与审计。

---

## 5. SOP 审查改造方案：死守“主会结束后 ≤ 60 秒”

V0.7 明确主会结束后“原则上应在约 30 秒内生成遗漏事项清单”，本项目将其设为 **端到端 ≤ 60 秒** 的硬性门禁。改造前实测高达 115.8s–185.1s，改造后目标压降至 **15–38 秒**。

### 5.1 消除 33–77 秒队头阻塞：主会低频预检 + 封口抢占取消

1. **调整主会预检默认节奏（对齐 V0.7 §2.2.2）**：
   - 将 `main_review_min_segments` 从 `20` 调高至 **`50`–`60`**（或按时长 `main_review_max_wait_seconds=300`~`480`，支持按环境调优），使一场约 20 分钟、150–180 段的主会仅触发 **2–3 次**后台预检，而非 7 次全量重扫；大幅降低模型费用与封口撞车概率。
2. **封口协作式抢占取消（Preemptive Cancellation）**：
   - 在 `v07_service.py` 收到主会 `is_final=true` 时，对当前仍处于 `running` 状态的 `main_live_review` 任务写入数据库取消标记（或递增主会代次），并向 Worker 发出唤醒信号；
   - Worker 的 `heartbeat` 线程一旦检测到任务已被封口抢占，立即触发正在执行的异步/SSE 模型请求取消事件（Cancel Event），释放数据库连接与模型槽位，将原 `main_live` 结算为 `absorbed`，让紧随其后的 `main_final_review` 在 **< 2 秒**内立即被认领执行。

### 5.2 取消按 `sopStage` 强拆 5 组，改按上下文预算动态合批

- 现状（`v07_review.py:595-599`）把 13 条规则按 `sopStage` 强拆成 5 组，导致 156 段原文被复制发送 5 次，且受 `per_meeting=3` 限制被迫排队两波。
- **改造**：保留规则内部的 `sopStage` 属性用于结果展示排序，但在构造扫描计划 `_scan_plan` 时，按上下文预算（以及单批输出安全上限，例如每批 **15–25 个未覆盖要点**）动态装箱：
  - 主会末检时前序预检已覆盖一半以上要点，剩余待检要点通常仅 **15–25 个**；156 段主会全文约 12–18 KB，完全可以打包为 **1 批（或至多 2 批并行）** 一次完成，彻底消除 5 倍重复输入与两波排队。

### 5.3 短编码 ID 映射 + 静态扁平 Schema（根除 `MODEL_INVALID_OUTPUT`）

- **问题根源**：现有回放中模型频繁把长中文 `point_name` 改写或丢失一两个字，导致 `actual != expected` 触发 `MODEL_INVALID_OUTPUT`。
- **改造**：
  1. **确定性短码映射**：Python 侧在进入模型前为本次请求的每个 `(rule_id, point_name)` 生成唯一短码（如 `P01`, `P02`, ..., `P43`）及 `S001..S156` 段映射；
  2. **静态 Schema 契约**：`wf_sop_stage_review` 的输出 Schema 固化为静态结构（平台可直接开启原生 JSON Schema Structured Output）：
     ```json
     {
       "findings": [
         {
           "point_code": "P01",
           "status": "covered | uncovered | needs_context",
           "explanation": "简短中文判定依据",
           "evidence": [{"phase": "main", "seq": 12, "quote": "原文连续子串"}],
           "counterevidence": []
         }
       ]
     }
     ```
  3. **程序还原与同强度核验**：模型返回后，Python 侧查表把 `point_code` 还原为精确的 `(rule_id, point_name)`、把 `(phase, seq)` 补齐为完整 `segment_id` 和时间范围，再执行**完全不变的逐字连续引文校验**。模型再无机会拼错规则 ID 或要点名称，也无需在 Prompt 中拼接冗长动态 JSON Schema。

### 5.4 主会末检新时序与 60 秒预算账本

```mermaid
sequenceDiagram
    participant B as 业务后端
    participant A as FastAPI / PG
    participant W as SOP Worker
    participant G as wf_sop_stage_review (非推理快模型)

    Note over B,W: 会中低频预检已覆盖 ~50% 要点并持久化 baseline
    B->>A: POST /transcripts (phase=main, is_final=true)
    A->>A: 同事务标 queued/running 的 main_live 为 absorbed，创建 main_final_review
    A-->>B: 202 Accepted (< 0.2s)
    W->>W: 心跳检测抢占标志，秒级中断在途 main_live (< 2s)
    W->>A: 认领 main_final_review，读取基线与剩余 15~25 个待检点
    W->>G: 1~2 批并行快审（短码 + 静态 Schema + SSE 保活，无 thinking）
    G-->>W: 返回全部剩余要点判断与逐字引文 (10~18s)
    opt 极少数 needs_context / 正反证冲突
        W->>G: 批量合并一次回读确认 (5~8s)
    end
    W->>A: 逐字核验、按规则重算 coverage_rate、同事务写 Outbox (main.final)
    A->>B: Sender POST /task-results (E2E 总计 15~38s <= 60s)
```

| 阶段 | 现状耗时（OpenAI / Dify） | 改造后目标耗时（P50 / P95） | 关键优化手段 |
|---|---:|---:|---|
| 封口后排队等待 | 33.6s – 76.6s | **0.5s – 2.0s** | 抢占式取消在途 `main_live` |
| 主会末检全文扫描 | 32.5s – 130.0s | **10s – 18s** | 取消按 stage 拆 5 组，切 `wf_sop_stage_review` 关 thinking |
| 定向回读（仅冲突/疑义） | 2.1s – 41.4s | **0s – 8s** | 无冲突不触发；有冲突合并单次静态批回读 |
| 校验、落库与回调发送 | 0.5s – 1.5s | **0.5s – 1.5s** | 维持现有高效 PG 事务与 Outbox signal |
| **主会末检端到端总计** | **115.8s – 185.1s** | **15s – 25s（P95 ≤ 38s，远低于 60s 红线）** | — |

### 5.5 补录实时与 1 小时补录时效对齐

- **补录实时打钩**：全部切至 `wf_sop_stage_review` + 短码静态 Schema，单次实时打钩从 35–108 秒压缩至 **8–18 秒**（P95 ≤ 25 秒），彻底消除 `point_name` 改写导致的 `MODEL_INVALID_OUTPUT`。仍严格维持“仅传补录原文 + 主会结构化缺项说明，严禁传主会转写”的边界。
- **V0.7 补录 1 小时时效对接**：该 1 小时倒计时及到期自动跳过补录触发纪要属于业务流转规则（业务端倒计时到期后调用 `POST /api/v1/sop/meetings/{meeting_id}/minutes/generate` 带 `{"supplement_used": false}`）。算法端应确保不阻塞该入口，且若此前主会末检仍意外异常，在补齐可靠重跑后能稳定提供触发前提。

---

## 6. 协作纪要生成改造方案：终结 65 次调用风暴，70–140 秒稳定交付

当前纪要任务失败（65 次调用、37 万输出 token、600s 超时）的根本原因不是“任务本身有这么大”，而是**独立终审过度校验 + 扫描强制串行 + 重复重扫 4 遍全文**。

### 6.1 第一段重构：独立终审分层对账（51 次调用 → 3–8 次）

1. **终审全量初扫走快审合批**：
   - 保留“读取主会+补录全文、独立重查全部 13 条规则 / 43 要点、纠正主会误判”的业务红线，但通过 `wf_sop_stage_review` + 短码静态 Schema，将全文 156+24 段与 43 要点打包为 **2 批并行**初扫（预计 **15–22 秒**完成）。
2. **取消对无争议正例的强制二次回读**：
   - 改写 `v07_review.py:729`：移除无条件的 `or (phase == 'final' and positives)`。只有初扫明确返回 `needs_context`，或同时存在 `positives` 与 `counterevidence` 时，才执行定向回读。
3. **重构 `v08_final_evidence.py` 冲突分级对账（核心减负）**：
   - **L0 级（零模型调用自动和解）**：当某点满足“阶段基线判 `covered` 且独立终审初扫也判 `covered`，两者均无 `counterevidence`，且不违反主会优先规则（即非主会降级为仅补录）”时，即使具体引文句段略有偏移，程序直接保留规范化的充分引文链（优先保留独立主会引文），**0 次模型调用**。同理，阶段基线与终审均明确判 `uncovered` 且无新正证/无正反证冲突时，直接保留 `uncovered`，**0 次模型调用**。
   - **L1 级（仅对实质业务分歧发起精审）**：仅当出现以下真正分歧时，才进入 `wf_sop_adjudicate`：
     - 状态反转（如阶段 `uncovered` → 终审发现主会其实讲过 `covered`，即“蓝色纠错”）；
     - 误判撤销（阶段 `covered` → 终审无充分正证或出现更正反证）；
     - 来源降级（原本主会独立覆盖，终审变为依赖补录）；
     - 共享段多点归属冲突（同一段被同规则多个要点共用且候选数不足）。
   - **批量静态裁决 Schema**：实际会议中 L1 分歧点通常仅 **0–6 个**。将 `v08_final_evidence.py:98` 按动态 `group_id` 建类的 `_decision_schema` 改为静态扁平列表结构，由 `wf_sop_adjudicate` 并行或小批裁决（**1–3 次调用，20–35 秒**）。

### 6.2 第二段重构：纪要扫描与成文（两步走策略）

#### P0 止血重构（立即可做、改动最小、收益立竿见影）
1. **解除纪要扫描串行锁死**：修复 `meeting_minutes/v07.py:578-587`——取消 `align_final_evidence=True` 时的逐批串行阻塞，改为**全扫描批次并行执行**，待所有窗口返回后再统一在预算内做定点修复校验。
2. **切用非推理写作 Workflow `wf_minutes_compose`**：纪要扫描和起草本身属于信息抽取与忠实整理，不需要深层链式推理；关闭 thinking 后单批耗时从 133 秒降至 **12–20 秒**，且不再被 reasoning 吃满 32,768 token 上限。
3. **移除膨胀的 `clause_ends` 数组**：不在 JSON 请求体中为每段文本附带标点偏移数组，模型直接返回 `seg_seq`（或分句编号）+ 原文连续摘录，由 Python 侧在本地确定性定位与校验，载荷缩小约 30%。
4. **跳过空规则起草 + 适度提高会内并发**：对于无任何候选项且无 `review_anchors` 的规则直接跳过（0 次调用）；将 `v07_model_per_meeting` 从 `3` 提至 `6`（`v07_model_global` 按服务容量配置为 `12`），使 10 余个议题可在 **2 波（约 25–35 秒）** 内完成起草。

#### P1 契合 Workflow 平台的阶段级成文（中期架构终态）
当前 P0 仍需要“扫描（4 批）+ 起草（10+ 规则批）”共约 15 次调用。进入 P1 后，进一步契合多节点编排平台：
- **直接复用终审证据锚点**：独立终审已经完成了“13 条规则 × 全场原文”的精准语义映射与引文定位。纪要生成不再重跑盲扫全文，而是直接以 `final_sop_coverage` 的规则证据、上下文邻段与主会/补录全文分 **SOP 阶段（4–5 组）+ 其他事项（1 组）** 并行调用 `wf_minutes_compose`：
  - 每个调用一次性完成该 SOP 阶段下所有规则的“议题归并 + 主会蓝色块/QA/案例起草 + 补录绿色块起草”；
  - 红色遗漏区 **100% 由 Python 程序从 `final_sop_coverage.omitted_rule_ids` 确定性拼装**，不占用大模型输出；
  - Python 控制面做全局逐字引文校验、必需锚点覆盖检查与至多 1 轮局部定点修复。

### 6.3 纪要生成改造前后定量对比

| 指标 | 现状（`13e0d11` / `reruns=3`） | P0 止血重构后 | P1 阶段级成文后 |
|---|---:|---:|---:|
| **终审阶段模型调用数** | 51 次（含补查+逐点裁决） | **3–8 次** | **3–8 次** |
| **纪要扫描+成文调用数** | 14+ 次（且扫描强行串行） | **12–16 次**（全并行） | **5–7 次**（按阶段并行） |
| **单任务总模型调用数** | **65+ 次**（600s 仍未完成） | **15–24 次** | **8–15 次** |
| **总输出 Token（估算）** | **~373,000**（91% 为 reasoning） | **~45,000–65,000** | **~25,000–40,000** |
| **端到端耗时（估算）** | **> 600s（超时失败）** | **80–140s（一次通过）** | **55–95s（一次通过）** |
| **是否需要多次 rerun** | 需 3–4 轮仍超时 | **1 轮即完成**（保留 `reruns=1` 兜底） | **1 轮即完成** |

---

## 7. 中间层调用模式下的效果调优与验收体系

### 7.1 能力维度模型参数与调优矩阵

| 参数项 | `wf_sop_stage_review`（快审） | `wf_sop_adjudicate`（精审） | `wf_minutes_compose`（成文） |
|---|---|---|---|
| **推荐模型类型** | 高速非推理指令模型 | 深度推理模型（仅处理少量难例） | 长文本结构化生成模型（非推理） |
| **Thinking / 推理预算** | **关闭** | **开启（严控上限 ≤ 8,192 reasoning tokens）** | **关闭** |
| **Temperature** | `0`（确定性） | `0`（确定性） | `0` 或 `0.1`（防重复） |
| **Max Output Tokens** | `8,192–16,384` | `16,384` | `16,384–32,768` |
| **单次调用 Timeout** | `45s` | `60s` | `60s` |
| **Python 侧传输重试** | 最多 2 次（含抖动退避） | 最多 2 次 | 最多 2 次 |
| **平台侧结构化输出** | **开启原生静态 Schema** | **开启原生静态 Schema** | **开启原生静态 Schema** |

### 7.2 平台侧与代码侧的 Prompt 协同边界

- **必须由 Python 代码侧注入（不可托管于平台黑盒）**：
  - 冻结的本场规则快照（规则 ID/短码映射、要点定义、`coverageMode`、专属业务判定边界如 `sop-base-07` 人的因素与 `sop-base-01` 装具双证据要求）；
  - 本次可见的锁定原文切片（保证“补录不传主会原文”与“不可信会议文本防注入隔离”）。
- **适合放在编排平台侧调优与版本化的内容（通过 `profile_id` 强绑定）**：
  - 针对不同底层模型的输出引导语、格式约束微调、Few-shot 示例（例如纠正模型不爱逐字引用、或习惯合并不同发言人问答的倾向）；
  - 模型供应商切换、思考开关、`max_tokens` 与参数模板调优；
  - 每次调整平台侧参数或系统引导词，必须升级 `gateway_profile_id` 并通过成对回归才允许进入生产路由。

### 7.3 效果防回归与性能验收门槛

改造落地必须同时满足以下 **质量 + 时效 + 工程** 三重门槛，缺一不可：

1. **时效与稳定性硬指标（真实主会 1 倍速回放，OpenAI & 编排平台双后端）**：
   - `main_final_review` 端到端：**P95 ≤ 60 秒**（目标 P50 ≤ 25 秒）；
   - `supplement.live` 端到端：**P95 ≤ 25 秒**，且 `MODEL_INVALID_OUTPUT` 率降至 **0%**（或单次修复内 100% 收敛）；
   - `minutes_generate` 端到端：**100% 成功完成，总耗时 ≤ 180 秒**（目标 70–140 秒），`TASK_DEADLINE` 与 `MODEL_OUTPUT_LIMIT` 为 **0**。
2. **质量与合规红线（对照 `0abd922` 直连基线及经裁决金标）**：
   - 规则覆盖准确率与要点证据召回不低于原直连深度推理基线；若快审模型在个别隐晦语义点出现漏检，应通过 L1 分歧触发 `wf_sop_adjudicate` 补回，而非盲目放宽；
   - 100% 通过逐字连续引文校验、跨阶段隔离校验（补录零主会原文泄漏）及三色纪要关键事实评分；
   - 保留双后端同条件成对重复评测（`--repeats >= 3`），禁止用单次绿灯替代。
3. **工程基线回归**：
   - 全仓单元测试 + 一次性 PostgreSQL + 补丁版 WeKnora PDF 全仓通过；
   - 正式 Dockerfile + 隔离 Compose 五场景双后端全通过；
   - 保持候选工作树干净，不留调试旁路。

---

## 8. 分阶段落地计划与待用户拍板事项

### 8.1 分阶段实施路线（预计 9–14 个工作日）

| 阶段 | 周期 | 核心工作内容 | 阶段交付物与退出标准 |
|---|---|---|---|
| **Phase 0：模型画像基准验证** | 1–2 天 | 在本地环境对比 `deepseek-flash` 关闭 thinking / 非推理模型 vs 当前默认模式，在主会末检、补录、纪要扫描/起草样本上的耗时、reasoning token 占比与准确率 | 形成《模型画像与思考开关基准对比表》，确认快审与成文可用非推理配置且质量不降级 |
| **Phase 1：控制面止血与红线达成** | 3–4 天 | ① `v07_service` 主会低频预检配置 + 封口抢占取消在途 `main_live`；② `v07_review` 取消按 stage 强拆 5 组 + 短码静态扁平 Schema + 取消终审全正例强制回读；③ `v08_final_evidence` L0/L1 分层对账 + 静态裁决列表；④ `meeting_minutes/v07.py` 修复扫描串行并发 + 去掉 `clause_ends` | 在现有直连 + 本地 Dify 1.20.0 双后端跑通真实主会 1 倍速回放：**主会末检 ≤ 60s**、**纪要一次通过（≤ 180s）** |
| **Phase 2：平台无关网关与多 Workflow 落地** | 3–5 天 | ① 抽象 `WorkflowGateway`、`CapabilityRouter` 与 `GenericWorkflowAdapter`；② 实装 SSE Streaming 保活传输；③ 交付 3 条专用 Workflow DSL 样板与配置路由（含单链灰度映射）；④ 预留 `wf_risk_interpret` 与 `wf_qa_answer` 路由位 | 3 条专用 Workflow 在本地 Dify 1.20.0 验证通过，SSE 长连接无 `RemoteProtocolError`，正式 Compose 五场景与全仓通过 |
| **Phase 3：P1 阶段级成文与集成发布** | 2–3 天 | ① 纪要生成升级为复用终审锚点的阶段级并行成文（5–7 次调用）；② 补全 PG/PDF 全仓与双后端重复质量评测；③ 与现有 `agent/abc-dev-integration-20261202` 合并晋级 `dev` 并按规程部署 `192.168.16.69` | 全门槛绿灯，提交合并 `dev` 评审与测试环境上线清单 |

### 8.2 需用户拍板的 5 项关键决策

在正式动工修改代码前，请确认以下 5 个边界问题：

1. **目标编排平台的协议能力**：后续正式替换 Dify 的企业级 Workflow/Agent 编排平台，是否支持 **SSE Streaming 流式输出** 与 **节点级原生静态 JSON Schema Structured Output**？（决定 Phase 2 传输层首选 SSE 还是 `submit+poll` 异步轮询）
2. **模型分层与关闭 Thinking 的权限**：是否允许在业务模型侧为“SOP 快审（`wf_sop_stage_review`）”和“纪要成文（`wf_minutes_compose`）”配置 **非推理模型或关闭 thinking**，仅保留极少数 L1 冲突点（`wf_sop_adjudicate`）走推理模型？
3. **主会后台预检频率偏好**：是否同意将主会内部增量触发默认调优为 **每 50–60 段或 5–8 分钟** 触发一次（大幅减少会中重复扫描与抢占损耗），还是希望保留较高频率的会中预检？
4. **近期推进节奏选择**：您希望接下来先从 **Phase 0/1（先在现有代码线上跑通关闭 thinking 与并发/抢占提速，把真实主会末检压进 60 秒、纪要跑通）** 开始，还是同步在本地 Docker（Dify 1.20.0）搭建并验证 **3 条专用 Workflow** 样板？
5. **分支与基线整理方式**：当前根目录 `dev` 工作树有未提交的 `V0.7.docx` 文档变更（以及旧 `V0.2.docx` 删除），而最新集成代码在 `agent/abc-dev-integration-20261202`（`0730156`）。下一步开发新改造分支时，是先把 `dev` 上的 `V0.7.docx` 整理提交后再从最新集成分支切出新开发分支，还是直接在候选分支侧切新分支推进？
