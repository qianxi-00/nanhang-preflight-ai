# AI 风险解读接口说明（契约 0.1.0）

本接口面向业务后端，用于在航班风险点触发或用户手动点击「重新生成」时，同步获取单条已触发风险规则的**风险展示内容**与**建议宣讲要点**。算法侧保持**无状态同步直返**，不维护任务队列、数据库状态或回调通知；单条非思考模型常规响应耗时约 `2–5` 秒。[OpenAPI 3.1 文件](openapi.json) · [架构与算法设计](design.md)

联调内网兼容 HTTP 与 HTTPS（UTF-8）。本模块默认关闭（`risk_interpretation.enabled=false`），须在 `config.yaml` 显式开启；入站凭证可通过 `.env` 的 `RISK_SERVICE_TOKEN` 独立配置，留空或与 `SERVICE_TOKEN` 设为同值时默认共用方便联调（当配为独立值时，携带其他模块凭证返回 `403 FORBIDDEN`；均未配置返回 `503 SERVICE_UNAVAILABLE`；缺失或无效返回 `401 UNAUTHENTICATED`）。以下示例全部采用合成航班与模拟数据。

---

## 调用顺序与业务集成

| 场景 | 方向 | 方法与路径 | 响应与耗时 |
|---|---|---|---|
| 单条已触发风险点生成 AI 解读 | 业务后端 → 算法 | `POST /api/v1/risk/interpret` | `200` 同步 JSON（典型 2–5s，上限 30s） |

### 业务后端三类触发链路对接约定

1. **后台定时同步 / 航前一页纸手动刷新 / 切换航班**：
   - 业务后端拉取并保存本轮最新第三方数据后，全量校验该航班全部启用风险规则（无论此前是否触发）；
   - 比对上轮已触发风险点与源数据指纹：无变化则直接复用已有有效结果，不再触发；新增、内容变更或上次生成失败的风险规则，由业务后端按**单条规则粒度并发调用** `POST /api/v1/risk/interpret`；
   - 当多条规则并发生成时，业务后端每收到 1 条 `200` 响应即可落库并向前端更新该条状态，先完成先展示；已触发但未获新结果前可先向前端展示因子名称与“生成中”状态。
2. **单因子源数据变更**（如号位指派变动引起号位/舱门类因子重算）：
   - 业务后端仅重算受影响单因子及包含该因子的组合规则；新触发或内容变化的规则并发调用本接口更新，不再触发的规则由业务后端直接移除展示。
3. **前台单条「重新生成」**：
   - 当某条风险展示状态为生成失败时，业务后端仅针对该规则携带当前最新已确认的 `flight` + `rule` + `factors` 重新调用 `POST /api/v1/risk/interpret`。
   - 算法返回的规则仅对当次请求负责；若某项返回非 `200`（如 `502` / `504`），前端应维持失败状态与「重新生成」入口，**不得展示半成品**。

---

## 生成单项风险解读

`POST /api/v1/risk/interpret` · `Content-Type: application/json` · `Authorization: Bearer <token>`

### 请求字段说明

接口按**精简与扩展兼容**原则设计：不传入后台三分页（运营/AI解读/服务）、前台 8 项分类标签、`因子更新频率`及规则`启用状态`；同一契约同时适配单因子规则、多因子 `AND`/`OR` 组合规则以及后续新扩风险因子。

| 字段 | 类型 | 必填 | 中文说明 |
|---|---|---|---|
| `request_id` | string | 否 | 业务侧请求追踪 ID，非空白且最长 128 字符；未传时由算法自动生成 `req-<uuid>` 并原样回显 |
| `flight` | object | **是** | 航班上下文对象 |
| `flight.flight_no` | string | **是** | 航班号，非空白且最长 32 字符 |
| `flight.flight_date` | string | **是** | 航班日期，格式 `YYYY-MM-DD`，须为合法公历日期 |
| `flight.flight_id` | string | 否 | 业务后端分配的航班唯一标识（最长 128 字符），用于区同天同号不同航段及日志排查 |
| `flight.departure` | string | 否 | 出发地（机场名称或代码），建议仅在已确认时提供 |
| `flight.arrival` | string | 否 | 目的地（机场名称或代码），建议仅在已确认时提供 |
| `flight.aircraft_type` | string | 否 | 执飞机型，建议仅在已确认时提供 |
| `flight.data_as_of` | string \| null | 否 | 本轮同步源数据的时间戳（建议 ISO-8601），原样回显供业务校验版本是否过期 |
| `rule` | object | **是** | 本次命中的单条风险规则配置快照 |
| `rule.rule_id` | string | **是** | 后台风险规则稳定 ID，非空白且最长 128 字符 |
| `rule.rule_name` | string | **是** | 后台维护的规则名称，非空白且最长 100 字符 |
| `rule.combination_logic` | `"AND" \| "OR"` | 否 | 多因子组合逻辑（单因子规则可省） |
| `rule.ai_prompt` | string | **是** | 后台配置的「AI 提示词」表达要求（非空白、≤ 4,000 字符）；只作为加工指导，不原样作为前台正文 |
| `rule.knowledge_content` | string \| null | 否 | 后台维护的「关联知识内容」正文（可选）；未传或空白时不引用任何外部手册，超出 32k 剩余知识预算时按段/句边界安全裁剪 |
| `factors` | array | **是** | 本规则下**已触发**的单因子列表（1–20 项）。`AND` 规则含全部命中因子，`OR` 规则仅传本轮实际满足条件的因子 |
| `factors[].factor_code` | string \| null | 否 | 可选的单因子稳定编码（最长 128 字符），仅用于日志与监控聚合，算法不依赖枚举字典 |
| `factors[].factor_name` | string | **是** | 单因子名称，非空白且最长 100 字符 |
| `factors[].matched_conditions` | array[string] | 否 | 业务侧已判定的命中条件摘要，帮助模型精准陈述触发依据（每项非空白） |
| `factors[].source_data` | object \| array | **是** | 该因子的确认源数据记录，须为非空 JSON 对象（`minProperties: 1`）或非空 JSON 数组（`minItems: 1`） |

#### `factors[].source_data` 组织规范（重要）

1. **用清晰中文键名或自解释英文键名组织关键事实**：请将后台原始接口的内部标志位（如 `stcInd`、`bsctind`、`segType="Y"`）转换为直观语义（如 `"特殊类型": "无陪儿童"`、`"国际航段": true`），降低模型误判概率并节省 32k 上下文。
2. **仅传与本规则命中有直接关系的确认事实**：多人或多条工单触发时，在数组内列出全部达标记录；不要透传未命中的旅客名单、冗余 `false` 标记或长图片 URL 列表（如 `pictureList`）。
3. **事实数据绝不静默截断**：如果 `flight` + `rule`（不含知识）+ `factors` 本身超过 32k 安全预算，接口将直接返回 `422 INPUT_TOO_LARGE` 以防漏报关键风险；请业务端做好无用冗余字段过滤。

---

### 成功响应字段（`200 OK`）

| 字段 | 类型 | 必填 | 中文说明 |
|---|---|---|---|
| `request_id` | string | **是** | 回显请求 `request_id`，未传则返回算法生成的追踪 ID |
| `rule_id` | string | **是** | 回显本次对应的 `rule.rule_id` |
| `flight_no` | string | **是** | 回显 `flight.flight_no` |
| `flight_date` | string | **是** | 回显 `flight.flight_date` |
| `data_as_of` | string \| null | **是** | 原样回显请求传入的 `flight.data_as_of`（未传则为 `null`），供业务防止并发乱序旧响应覆盖新数据 |
| `risk_summary` | string | **是** | 面向 iPad 前台展示的「AI 风险解读」正文，包含实际触发事实、关键指标与业务关注影响 |
| `briefing_points` | array[string] | **是** | 建议宣讲要点列表（1–8 条），按条展示在前端「建议宣讲要点」区块 |
| `references` | array[string] | **是** | 本次宣讲要点所依据的手册或资料条款标识（**仅从 `knowledge_content` 提取**）；当未传关联知识或知识不含条款号时固定为空数组 `[]` |
| `knowledge_truncated` | boolean | **是** | `true` 表示请求 `knowledge_content` 超出 32k 窗口剩余配额并已按段/句边界截断；正常为 `false` |
| `processing_duration_ms` | integer | **是** | 本次请求在算法侧的总处理耗时（毫秒，含必要时的单次纠错重试） |

---

## 合成请求与响应示例

### 示例 1：单因子数值类（环境风险提示，携带关联知识）

**请求**

```json
{
  "request_id": "risk-demo-01",
  "flight": {
    "flight_no": "SYN1203",
    "flight_date": "2026-12-07",
    "flight_id": "FLT-SYN1203-01",
    "departure": "广州白云",
    "arrival": "东京成田",
    "aircraft_type": "A330-300",
    "data_as_of": "2026-12-07T04:00:00Z"
  },
  "rule": {
    "rule_id": "rule-env-rain",
    "rule_name": "环境风险提示",
    "ai_prompt": "写明本班命中的天气异常、记录中的降雨量与登机方式，并说明需要关注的登机防滑、舱门关闭与客舱准备事项。",
    "knowledge_content": "依据《客舱乘务员手册》2.3.3 机组协同准备会、2.3.5 乘务组上机后-飞机起飞前、3.3.1.5 舱门正常打开与关闭（10）-（12）：雨天廊桥或客梯车登机期间，登机门号位需重点检查门区地面防滑并及时清理积水，雨水可能进入客舱时按现场情况及时关闭舱门。"
  },
  "factors": [
    {
      "factor_name": "环境风险提示",
      "matched_conditions": ["降雨量 > 0 mm"],
      "source_data": {
        "天气站点": "广州白云",
        "预报时段": "预计起飞前1小时",
        "降雨量_mm": 4.2,
        "登机方式": "廊桥"
      }
    }
  ]
}
```

**响应（`200`）**

```json
{
  "request_id": "risk-demo-01",
  "rule_id": "rule-env-rain",
  "flight_no": "SYN1203",
  "flight_date": "2026-12-07",
  "data_as_of": "2026-12-07T04:00:00Z",
  "risk_summary": "本班预计起飞前1小时广州白云机场降雨量达 4.2 mm（廊桥登机），需关注雨天登机期间舱门口地面湿滑及雨水溅入客舱风险。",
  "briefing_points": [
    "航前与飞行机组核实广州白云最新降雨变化及廊桥登机安排，向登机门号位交代门区防滑重点。",
    "登机门号位全程关注门区地面状况，发现积水及时清理，旅客经过门区时做好防滑口头提醒；如雨水可能进入客舱，按现场情况及时关闭舱门。"
  ],
  "references": [
    "《客舱乘务员手册》2.3.3 机组协同准备会",
    "《客舱乘务员手册》2.3.5 乘务组上机后-飞机起飞前",
    "《客舱乘务员手册》3.3.1.5 舱门正常打开与关闭（10）-（12）"
  ],
  "knowledge_truncated": false,
  "processing_duration_ms": 2380
}
```

---

### 示例 2：多因子 `AND` 组合规则（高客流 + 客舱设备故障）

**请求**（展示可选 `factor_code` 用法与复合风险组合）

```json
{
  "request_id": "risk-demo-02",
  "flight": {
    "flight_no": "SYN1203",
    "flight_date": "2026-12-07",
    "aircraft_type": "A330-300",
    "data_as_of": "2026-12-07T04:00:00Z"
  },
  "rule": {
    "rule_id": "rule-composite-cabin-baggage",
    "rule_name": "高客流叠加工装受限行李引导",
    "combination_logic": "AND",
    "ai_prompt": "综合说明本班客流订座率与受限设备具体位置，提醒对应舱区号位做好行李分流引导、停用限制及通道畅通确认。",
    "knowledge_content": "参考《客舱乘务员手册》3.5.8.4、3.5.8.7 手提行李存放规定及 6.8.6.1—6.8.6.2 行李架锁扣故障处置：停用行李架内严禁存放行李或未固定的可移动应急设备；过道及应急出口必须保持畅通。"
  },
  "factors": [
    {
      "factor_code": "high_load_factor",
      "factor_name": "高客流提醒",
      "matched_conditions": ["订座率 95.7% > 85%"],
      "source_data": {
        "可售座位": 280,
        "已售座位": 268,
        "订座率_percent": 95.7,
        "分舱情况": "公务舱 28/30，前经济舱 121/128，后经济舱 119/122"
      }
    },
    {
      "factor_code": "cabin_defect",
      "factor_name": "客舱设备故障与使用限制",
      "matched_conditions": ["存在未排除客舱设备故障记录（1条）"],
      "source_data": [
        {
          "故障ID": "SIM-DEF-01",
          "故障分类": "行李架锁扣故障",
          "故障描述": "后经济舱第53排左侧行李架无法锁闭",
          "故障状态": "故障未排除",
          "处理措施": "机务确认该行李架停用，53排旅客行李引导至其他可用处"
        }
      ]
    }
  ]
}
```

**响应（`200`）**

```json
{
  "request_id": "risk-demo-02",
  "rule_id": "rule-composite-cabin-baggage",
  "flight_no": "SYN1203",
  "flight_date": "2026-12-07",
  "data_as_of": "2026-12-07T04:00:00Z",
  "risk_summary": "本班总订座率达 95.7%（后经济舱已售 119/122），同时后经济舱第 53 排左侧行李架锁扣故障已停用，后舱手提行李存放空间进一步受限。",
  "briefing_points": [
    "后舱登机期间提前分流 53 排及周边等待放置行李的旅客，引导至本区其余可用行李架妥善存放。",
    "乘务长核对《客舱设备记录本》停用范围，确认停用行李架内不存放任何行李或未固定可移动应急设备；关门前复核过道与应急出口畅通，无法客舱安放的行李及时联动地服处理。"
  ],
  "references": [
    "《客舱乘务员手册》3.5.8.4",
    "《客舱乘务员手册》3.5.8.7",
    "《客舱乘务员手册》6.8.6.1—6.8.6.2"
  ],
  "knowledge_truncated": false,
  "processing_duration_ms": 3120
}
```

---

### 示例 3：服务多记录类（特殊标记旅客，数组形式 `source_data`）

**请求**

```json
{
  "request_id": "risk-demo-03",
  "flight": {
    "flight_no": "SYN1203",
    "flight_date": "2026-12-07",
    "data_as_of": "2026-12-07T04:30:00Z"
  },
  "rule": {
    "rule_id": "rule-special-pax",
    "rule_name": "特殊标记旅客",
    "ai_prompt": "按本班实际标记写明服务类别、涉及人数、座位与已确认交接要求，并向对应号位交代服务重点与应急协助分工。",
    "knowledge_content": "参考《客舱乘务员手册》3.5.7.2（4）—（5）无人陪伴儿童交接要求，3.5.7.7（7）残疾旅客协助，3.5.7.9 轮椅旅客：无陪儿童需全程保管交接资料并由地服陪同接机核验；轮椅旅客须在起飞前明确紧急撤离时的对应出口与协助分工。"
  },
  "factors": [
    {
      "factor_name": "特殊标记旅客",
      "matched_conditions": ["存在无陪儿童服务", "存在残疾/轮椅旅客服务"],
      "source_data": [
        {
          "座位号": "61C",
          "类别": "无陪儿童",
          "年龄": 9,
          "服务要求": "地服已确认需办理到达交接"
        },
        {
          "座位号": "54C",
          "类别": "轮椅旅客（WCHC）",
          "服务要求": "残疾旅客轮椅服务已确认，到达需地服协助离开客舱"
        }
      ]
    }
  ]
}
```

**响应（`200`）**

```json
{
  "request_id": "risk-demo-03",
  "rule_id": "rule-special-pax",
  "flight_no": "SYN1203",
  "flight_date": "2026-12-07",
  "data_as_of": "2026-12-07T04:30:00Z",
  "risk_summary": "本班共有 2 名特殊标记旅客：61C 为 1 名 9 岁无陪儿童，需办理到达交接；54C 为 1 名轮椅旅客（WCHC），到达需地服协助离开客舱。",
  "briefing_points": [
    "61C 无陪儿童：登机时向地服核对交接文件及接机信息，由乘务长妥善保管资料，落地后与接机人员完成证件行李核对并交由地服陪同下机。",
    "54C 轮椅旅客（WCHC）：航前确认轮椅到位及地面协助接应，起飞前向对应区域号位明确应急撤离时的适用出口、撤离次序及协助分工。"
  ],
  "references": [
    "《客舱乘务员手册》3.5.7.2（4）—（5）",
    "《客舱乘务员手册》3.5.7.7（7）",
    "《客舱乘务员手册》3.5.7.9"
  ],
  "knowledge_truncated": false,
  "processing_duration_ms": 2650
}
```

---

### 示例 4：未配置关联知识内容（`knowledge_content` 省略，仅依据源数据作答）

**请求**

```json
{
  "request_id": "risk-demo-04",
  "flight": {
    "flight_no": "SYN1203",
    "flight_date": "2026-12-07",
    "departure": "广州白云",
    "arrival": "东京成田"
  },
  "rule": {
    "rule_id": "rule-temp-diff",
    "rule_name": "出发地与目的地预计温差准备",
    "ai_prompt": "对照预计起飞与落地时点的两地温度，写明温差与升降方向，并提出对应的航前毛毯准备与旅客到达提醒事项。"
  },
  "factors": [
    {
      "factor_name": "出发地与目的地预计温差准备",
      "matched_conditions": ["两地绝对温差 15℃ > 10℃"],
      "source_data": {
        "出发地温度": "广州白云 12:40（北京时间）预计 23℃",
        "目的地温度": "东京成田 17:40（当地时间）预计 8℃",
        "温差_摄氏度": 15,
        "变化方向": "到达比出发地低 15℃"
      }
    }
  ]
}
```

**响应（`200`）**

```json
{
  "request_id": "risk-demo-04",
  "rule_id": "rule-temp-diff",
  "flight_no": "SYN1203",
  "flight_date": "2026-12-07",
  "data_as_of": null,
  "risk_summary": "本班预计起飞时广州白云为 23℃，落地时东京成田为 8℃，到达温度较出发地低 15℃（温差达 15℃），超出 10℃ 提醒阈值。",
  "briefing_points": [
    "航前对照机上毛毯等保暖客舱用品配置，做好客舱温度调节与跨温差服务准备。",
    "预计着陆前与飞行机组再次核实目的地实际气温与预达时间，向旅客做好下机添衣保暖提示。"
  ],
  "references": [],
  "knowledge_truncated": false,
  "processing_duration_ms": 1940
}
```

---

## HTTP 错误响应与业务重试约定

非 `200` 响应统一返回结构化 Problem JSON（`code`、`message`、`request_id`、`retryable`）：

```json
{
  "code": "VALIDATION_FAILED",
  "message": "模型输出未通过事实锚点核验，请稍后重试或点击重新生成。",
  "request_id": "risk-demo-05",
  "retryable": true
}
```

| HTTP | `code` | `retryable` | 中文说明与业务处理建议 |
|---|---|---|---|
| `401` | `UNAUTHENTICATED` | `false` | 缺少或无效的 Bearer 服务凭证；检查 `RISK_SERVICE_TOKEN`（或共用 `SERVICE_TOKEN`）请求头配置 |
| `403` | `FORBIDDEN` | `false` | 当服务端启用独立 `RISK_SERVICE_TOKEN` 时携带了其他模块凭证；请改用对应的 `RISK_SERVICE_TOKEN` |
| `422` | `INVALID_REQUEST` | `false` | 必填项缺失、空白、`factors` 为空、`flight_date` 非法或含未知顶层字段；修正调用载荷后再发 |
| `422` | `INPUT_TOO_LARGE` | `false` | `flight` + `rule`（不含知识）+ `factors` 的事实内容超过 32k 安全输入上限（`44,000` UTF-8 字节）；请业务后端精简未命中字段或拆分多余上下文 |
| `429` | `RATE_LIMITED` | `true` | 算法并发保护槽位已满；建议业务端按指数退避（例如 1s / 3s）重新投递 |
| `502` | `MODEL_CALL_FAILED` | `true` | HiAgent 上游网关调用失败或返回异常状态；标记该风险项失败，支持后台重试或前台点击「重新生成」 |
| `502` | `VALIDATION_FAILED` | `true` | 模型输出经 1 次定向纠错重试后仍存在缺项、模板占位符泄露或事实/条款越界；禁止发布，标记失败并支持前台「重新生成」 |
| `503` | `SERVICE_UNAVAILABLE` | `true` | 算法服务或模型网关配置暂不可用，或 `RISK_SERVICE_TOKEN` 与 `SERVICE_TOKEN` 均未配置；核对配置后重试 |
| `504` | `MODEL_TIMEOUT` | `true` | 单条解读超过服务端总时限（默认 30s）；标记该项失败并允许用户点击「重新生成」 |
