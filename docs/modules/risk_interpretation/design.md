# AI 风险解读设计与实现规划（契约 0.1.0）

> **文档定位**　对应规划模块 `risk_interpretation` 的正式架构与接口设计基线（`0.1.0` 契约定稿，待与业务后端评审后进入代码实现）。业务需求依据最新版[航前协作需求规格说明书 V0.7](../../需求文档/航前协作需求规格说明书V0.7.docx)、《风险因子详情-20261204.xlsx》与前后台原型（[iPad 原型](../../原型/ipad端.html) · [后台原型](../../原型/后台.html)）；对外契约见[接口说明](api.md)与 [OpenAPI 3.1](openapi.json)；设计交付记录见[设计任务记录](../../ai-work/tasks/risk-interpretation-design-20261207.md)。

---

## 1. 组件与职责边界

「AI 风险解读」围绕航前协作一页纸中已触发的风险规则，结合本航班最新有效源数据与规则关联知识，生成面向乘务组阅读的**风险展示内容**（`risk_summary`）与**建议宣讲要点**（`briefing_points`），供乘务长及乘务员在会前准备与会中风险提示使用。

```mermaid
flowchart LR
    UI["iPad 一页纸 / 重新生成"] <-->|"状态、结果、手动刷新"| B["业务后端（触发判断、缓存与落库）"]
    B -->|"并发单条 POST /api/v1/risk/interpret"| API["FastAPI /api/v1/risk（无状态）"]
    API -->|"1. 契约校验 + 32k 预算控制"| BUD["事实保留区 + 知识边界裁剪"]
    BUD -->|"2. capability=risk_interpretation, thinking=disabled"| HG["HiAgent 2.6 统一非思考工作流"]
    HG -->|"3. 结构与 4 级反幻觉核验"| VAL{"核验通过？"}
    VAL -->|"是"| OK["HTTP 200 · risk_summary + briefing_points + references"]
    VAL -->|"否（剩余时限 ≥ 5s，≤ 1 次）"| HG
    VAL -->|"重试仍失败"| ERR["HTTP 502 VALIDATION_FAILED (retryable=true)"]
    OK --> B
    ERR --> B
```

### 1.1 算法与业务后端分工

| 归属方 | 职责范围 | 不负责 / 禁止事项 |
|---|---|---|
| **业务后端** | ① 维护后台三分页（运营风险规则 / AI 风险解读规则 / 服务风险规则）与动态风险因子规则配置；<br>② 定时同步或前台手动刷新第三方航班/排班/旅客/故障数据，保存本轮源数据与数据时点；<br>③ 按单因子及 `AND` / `OR` 组合条件全量判定本航班已触发风险清单，比对源数据哈希决定复用缓存、新增、变更或移除；<br>④ 针对待生成的**单条已触发规则**并发调用算法接口，持久化「生成中 / 已生成 / 生成失败」状态并向 iPad 与后台提供展示数据。 | 不直接拼接非受控提示词直连大模型。 |
| **算法模块（`risk_interpretation`）** | ① 提供无状态同步 `POST /api/v1/risk/interpret` 接口，挂载于 `sop_primary` 统一入口；<br>② 校验入参并在 **32k** 上下文窗口内装配事实与关联知识；<br>③ 经 HiAgent 2.6 非思考工作流调用获准模型；<br>④ 执行 4 级反幻觉事实核验与单次定向纠错重试，拒绝吐出缺项或未核验结果。 | ① **不建任务表、无 Worker、无回调推送**；<br>② **不拉取第三方航班/排班接口**，也不代替后端判断因子是否触发；<br>③ **不检索 `qa` 文档库**（与知识问答严格解耦）；<br>④ 不存储业务正式风险清单与历史版本。 |

> **同步单条无状态的依据**：统一非思考模型单条风险解读通常耗时 `2–5` 秒，且业务后端已承担状态机、缓存复用与落库职责。采用无状态同步直返后，业务后端可对同一航班多条已触发规则并发发起调用，前端按“每完成 1 条立即渲染 1 条”展示，用户点击「重新生成」时直接重发同一接口即可，彻底省去任务表状态对账与出站回调复杂度。

---

## 2. 风险因子通用建模与覆盖范围

### 2.1 Schema 无关的通用载荷设计

为保证后台任意增删改风险规则、组合新因子或未来扩展二期因子时**算法接口零改动**，请求采用 **`flight` + `rule` + `factors[]`** 通用包络：

- **剔除展示冗余字段**：后台「运营/AI解读/服务」三分页标签、前台 8 项分类标签（`协作确认`、`党员身份`、`航班信息`、`号位职责`、`风险雷达`、`服务地图`、`旅客画像`、`特情预警`）、`因子更新频率`（纯人工展示标记）及 `启用状态` 均不参与模型推理，不要求传入接口。
- **`factor_code` 设为选填**：`factors[].factor_code` 仅作为可选的日志与观测聚合标识，算法不依赖固定编码表，也不在代码层硬编码封闭枚举；业务库有编码则顺手传入，无编码可直接省略，避免维护额外前后端枚举映射表。
- **`factors[].source_data` 接受任意非空对象或数组**：不同因子在触发人数、阈值对象或故障工单列表上结构差异极大，采用自由 JSON（`object` 或 `array`）与中文/自解释键名即可无损表达所有单因子与组合规则。

### 2.2 对照《风险因子详情-20261204.xlsx》的覆盖映射

Excel 共梳理 `18` 个单因子，其中 `14` 个为一期有效因子，`4` 个橙色底标注（`#4`、`#13`、`#17`、`#18`）一期暂不做、后续按需启用。所有因子按数据结构均可归入以下 **3 种通用形态**，本契约已全部覆盖：

| 数据形态 | 覆盖因子（含 Excel 编号与暂缓状态） | `factors[].source_data` 组织方式 |
|---|---|---|
| **① 单值 / 阈值对比类** | `#1` 环境风险提示、`#2` 出发地与目的地预计温差准备、`#3` 高客流提醒、`#9` 预计存在颠簸风险、`#12` 驻外停留与当地安全准备 | 扁平 JSON 对象，包含实际触发指标、对比阈值、起止地点/时段等关键背景。 |
| **② 多人 / 多记录列表类** | `#5` 距上次执飞本航线时间、`#6` 上次操作当前舱门时间、`#7` 上次执飞当前机型、`#8` 是否新入职、`#10` 锂电池设备携带、`#11` 舱门操作双人协作、`#14` 客舱设备故障与使用限制、`#15` 特殊标记旅客、`#16` 特殊服务协助旅客；<br>以及橙色暂缓 4 项（`#4` 健康与身心状态、`#13` 高关注公众人物、`#17` 高关注旅客标识、`#18` 历史服务态度关注记录） | JSON 数组（或包含摘要与列表的对象），按“同一因子涉及多人或多条记录时保留全部命中记录”的需求原样列出全部达标成员/工单。 |
| **③ 多因子 `AND` / `OR` 组合规则** | 后台规则配置中跨单因子组合的任意规则（如“高客流提醒 `AND` 客舱设备故障与使用限制”） | `rule.combination_logic` 标明 `AND`/`OR`，`factors` 数组放入本规则实际命中的全部因子对象（`OR` 规则只传本轮命中的因子），使模型一次性识别叠加复合风险。 |

### 2.3 `source_data` 源数据组织规范

1. **只传已确认事实，不传原始全表与晦涩缩写**：业务后端应将第三方原始字段（如 `stcInd`、`bsctind`、`segType="Y"`）转换为明确的中文键名或自解释英文键名（如 `"类型": "无陪儿童"`、`"国际航段": true`），不要透传整张未触发旅客清单、冗余 `false` 布尔位或大段图片 URL 列表（`pictureList`），以免误导模型或挤占 32k 窗口。
2. **禁止与未触发项混淆**：`OR` 组合规则仅传入本次实际满足条件的因子；多记录因子仅保留达到触发条件或与当前风险直接相关的记录。

---

## 3. 模型网关与 32k 上下文预算控制

### 3.1 统一 HiAgent 2.6 接入

本模块沿用仓库统一模型中间层（`Platform / StructuredModel`），生产环境走 **HiAgent 2.6 Workflow**，本地与测试环境经独立 `hiagent_mock_proxy.py` 转发，具体调用约定：

- 新增能力标识：`capability = "risk_interpretation"`；
- 思考模式开关：强制 `thinking = "disabled"`，直接复用现有统一非思考工作流模板（[生产导入-航前协作统一非思考工作流.yaml](../../生产HiAgentDSL/生产导入-航前协作统一非思考工作流.yaml)），**无需在 HiAgent 平台另建独立工作流**；
- 结构化输出：优先采用 `StructuredModel`（支持 `json_schema` / `json_mode` 自动探测与严谨 JSON 提取）。

### 3.2 32k 上下文精细配额与裁剪规则

模型窗口按 **32,768 tokens** 保守规划，采用本仓通用的 UTF-8 字节保守预算（中文 + JSON 环境下按 ≤ 2 字节/token 最保守口径控窗，杜绝 tokenizer 差异导致 400 溢窗）：

| 预算分段 | 估算配额 | 管控与超限策略 |
|---|---|---|
| 系统提示词 + JSON Schema + 单次纠错反馈预留 | ~2,500 tokens | 固定精简指令，禁止冗长示例污染推理 |
| 模型生成输出上限（`output_tokens`） | `2,048` tokens | 足够承载 100–300 字风险正文、1–8 条要点与引用数组 |
|tokenizer 符号/波动安全余量 | ~4,200 tokens | — |
| **请求输入总预算** | **~24,000 tokens（上限 `48,000` UTF-8 字节）** | 请求组装后统一校验总序列化字节数 |
| ├─ **强制保留区**：`flight` + `rule`（不含知识）+ `factors` | 最高优先级，**绝对禁止截断**（上限 `44,000` UTF-8 字节） | 保证至少为指令与最小知识留足空间；事实源数据自身超限直接返回 **`422 INPUT_TOO_LARGE`**，绝不静默截断故障/旅客明细而引发漏报风险 |
| └─ **弹性知识区**：`rule.knowledge_content` | 占剩余可用预算（单字段软上限默认 `24,000` UTF-8 字节，约 8,000–12,000 汉字） | 超出剩余配额时，优先按段落换行 `\n`，其次按中文句号/分号（`。`/`；`）安全截断保留整句完整语义，并在响应中返回 **`knowledge_truncated: true`** |

---

## 4. 输出结构、4 级反幻觉核验与单次纠错重试

需求明确要求：「生成失败、输出缺项或内容无法对应源数据时，不发布该项未完成的结果，显示失败状态并允许重试。」为此在模型输出与 HTTP 200 返回之间设立硬门禁核验流水线：

```mermaid
flowchart TD
    M["HiAgent 非思考模型输出 JSON"] --> V1{"1. 结构与非空核验"}
    V1 -->|"缺项/类型错误"| R{"剩余时间 ≥ 5s 且未重试过？"}
    V1 -->|"通过"| V2{"2. 防模板与提示词泄露"}
    V2 -->|"含占位符/照抄指令"| R
    V2 -->|"通过"| V3{"3. 知识条款溯源核验"}
    V3 -->|"无知识却编造章节号 / 引用越界"| R
    V3 -->|"通过"| V4{"4. 关键事实锚点核验"}
    V4 -->|"编造座位/号位/舱门/数值"| R
    V4 -->|"通过"| OK["HTTP 200 返回核验后结果"]
    R -->|"是"| RE["携带 previous_output 与违规原因定向重试 1 次"]
    RE --> M
    R -->|"否"| FAIL["HTTP 502 VALIDATION_FAILED (retryable=true)"]
```

### 4.1 4 级硬校验细则

1. **结构与非空核验**：
   - 必须是合法 JSON 对象；`risk_summary` 去除空白后非空；`briefing_points` 为 `1–8` 条非空字符串列表；`references` 为去重保序的字符串数组（缺省为空数组 `[]`）。
2. **防提示词与模板泄露核验**：
   - 严禁包含未渲染模板占位符（正则 `\{\{.*?\}\}`）；
   - 严禁直接复述 `rule.ai_prompt` 的指令性语句或出现“风险解读要求：”“建议宣讲要点：”“示例（模拟）”等样板标签。
3. **知识条款溯源核验（与 QA 严格解耦的关键门禁）**：
   - 当 `rule.knowledge_content` 为空或未传时：`references` 强制必须为空数组 `[]`，且 `risk_summary` 与 `briefing_points` 中禁止出现多级手册章节编号（如 `3.3.1.5`、`7.3.6` 等），杜绝模型凭训练记忆胡编《客舱乘务员手册》条款；
   - 当 `rule.knowledge_content` 非空时：输出的 `references` 每项以及正文中明确引用的多级数字条款号，必须能在裁剪后实际喂给模型的 `knowledge_content` 原文中检索到依据。
4. **关键事实锚点核验**：
   - 提取 `risk_summary` 与 `briefing_points` 中的高区分度事实锚点——显式座位号（如 `51A`、`61C`）、舱门编号（如 `L4`、`R2`）、号位代号（如 `AT3`、`HA2`、`C03`）及关键数值+单位（温度、降雨量、天数、时长、百分比）——在 `flight` 与 `factors` 序列化文本中逐一比对存在性（允许常见数值格式归一化），拦截张冠李戴或凭空编造的实体事实。

### 4.2 定向纠错重试与失败语义

- 任意 1 级核验失败且距本次 HTTP 请求截止时间仍有 **`≥ 5` 秒**余量时，自动发起 **1 次**定向纠错重试（传入 `previous_output` 与具体违规原因列表）；
- 重试仍失败或剩余预算不足时，立即失败返回 **`HTTP 502 VALIDATION_FAILED`**（`retryable: true`），**绝不返回未完成或存在幻觉的降级文本**；业务后端收到非 200 后将该项状态标记为「生成失败」，由用户点击前台「重新生成」按钮触发下一次调用。

---

## 5. 同步并发控制、鉴权与隐私脱敏红线

- **入站鉴权**：`Authorization: Bearer <token>`（`AlgorithmBearer`）。支持在 `.env` 配置 `RISK_SERVICE_TOKEN`：留空时自动回退使用 `SERVICE_TOKEN`，也允许显式设为与 `SERVICE_TOKEN` 同值以便联调；若设为独立值，则携带其他模块凭证（`SERVICE_TOKEN` / `QA_SERVICE_TOKEN`）访问返回 `403 FORBIDDEN`。仅当 `RISK_SERVICE_TOKEN` 与 `SERVICE_TOKEN` 均为空时返回 `503 SERVICE_UNAVAILABLE`；凭证缺失或无效返回 `401 UNAUTHENTICATED`。
- **同步超时与并发保护**：
  - 单条请求总时限默认 `30` 秒（`risk_interpretation.timeout_seconds=30`），在首轮调用与纠错重试间统一扣除已耗时间；超时返回 `504 MODEL_TIMEOUT`。
  - 算法进程内设置异步并发保护信号量（默认 `max_concurrency=10`，带短等待队列 `queue_wait_seconds=3`），突发洪峰满槽位时快速返回 `429 RATE_LIMITED`（`retryable: true`），保护 HiAgent 网关不被瞬时刷新风暴打垮。
- **隐私与日志脱敏红线**：
  - 访问日志、异常日志与调用追踪**仅记录** `request_id`、`flight_id` / `flight_no`、`rule_id`、耗时 `duration_ms`、知识裁剪标记 `knowledge_truncated`、`HTTP/error_code` 及异常类名；
  - **严禁记录** `source_data` 中的旅客座位与特服详情、乘务员姓名与健康自述详情、`knowledge_content` 原文或完整模型响应正文。

---

## 6. 配置项与第二阶段代码落地规划

契约文档与业务后端评审通过后，第二阶段代码按现有分层结构落地（不破坏 `sop_review` 与 `qa` 模块）：

### 6.1 `config.yaml` 与 `.env` 新增配置规划

- `config.yaml`：
  - `model.capabilities.risk_interpretation`：`thinking: disabled`（可覆盖独立 `workflow_id` / `model_name`）
  - `risk_interpretation` 配置节：`enabled: false`（默认关闭，须在 `config.yaml` 显式开启）、`record_history: true`（联调/测试调用留痕开关，开启时以最佳努力非阻断方式写入 `risk_interpretation_runs` 供测试台回看与报错重试，生产可设为 `false` 关闭）、`timeout_seconds: 30`、`context_budget_bytes: 48000`、`fact_max_bytes: 44000`、`knowledge_max_bytes: 24000`、`output_tokens: 2048`、`max_concurrency: 10`、`queue_wait_seconds: 3`、`validation_retries: 1`、`request_max_bytes: 262144`
- `.env`：可选 `RISK_SERVICE_TOKEN`（留空回退 `SERVICE_TOKEN`，可设为同值联调或设为独立值隔离）；可选 `HIAGENT_RISK_INTERPRETATION_API_KEY`（未设时回退 `HIAGENT_API_KEY`）

### 6.2 规划代码落点

| 目录 / 文件 | 职责 |
|---|---|
| `src/preflight_ai/contracts/risk_interpretation.py` | `RiskInterpretRequest` / `FlightContext` / `RiskRuleInput` / `TriggeredFactor` / `RiskInterpretResponse` / `Problem` 严格 Pydantic 契约（`extra='forbid'`） |
| `src/preflight_ai/modules/risk_interpretation/` | 32k 预算装配与知识段句边界裁剪、系统与纠错提示词、4 级反幻觉事实核验器、单次定向重试编排 |
| `src/preflight_ai/app/risk_api.py` | FastAPI `/api/v1/risk` 路由、鉴权、异步并发保护与错误映射（按配置开关挂载于 `v07_api.py` / `sop_primary`） |
| `tests/test_risk_interpretation_*.py` | 契约与示例覆盖测试、14+4 因子形态与超限裁剪单测、4 级核验与单次重试测试、模拟并发与网关测试 |
