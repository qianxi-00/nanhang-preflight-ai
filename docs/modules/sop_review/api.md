# 静态 SOP 接口说明（V0.7 评审稿）

本说明面向业务后端联调。完整字段定义、中文说明和示例收录在 [OpenAPI 3.1 JSON](openapi.json)。可在 Apifox 的「项目设置 → 导入数据 → OpenAPI/Swagger」选择该文件。见 [Apifox 导入文档](https://docs.apifox.com/import-openapi-swagger)。

业务后端提供本场规则、录音转写后的确认分句和会议元信息，负责页面展示和业务归档。算法冻结规则快照，交付带原文证据的 SOP 覆盖结果和结构化纪要。示例均为合成数据。

## 调用顺序

所有路径以 `/api/v1/sop` 开头。服务间使用 HTTPS、UTF-8 JSON 和 Bearer 凭证。服务凭证由业务后端持有。

| 操作 | 方法和路径 | 返回 |
|---|---|---|
| 一键进会 | `POST /api/v1/sop/meetings/start` | 同步冻结快照，`ready=true` 后可推送转写 |
| 主会或补录收稿 | `POST /api/v1/sop/transcripts` | 同步持久化回执，补录另带异步识别任务 ID |
| 主会结束 | `POST /api/v1/sop/meetings/{meeting_id}/main/end` | `202` 受理主会末检，轮询取得完整覆盖结果和遗漏清单 |
| 生成纪要 | `POST /api/v1/sop/meetings/{meeting_id}/minutes/generate` | `202` 受理整场复核与纪要任务，支持跳过补录 |
| 查询任务 | `GET /api/v1/sop/tasks/{task_id}` | 按任务 ID 获取补录、主会末检或纪要状态与结果 |

| 页面 | 首次取数 | 后续刷新 |
|---|---|---|
| 图一 · 可补充事项清单 | 主会末检的 `rules` 和 `omitted_rule_ids` | 补录中轮询 `supplement_review`，按主会原遗漏规则 ID 更新勾选和要点 |
| 图二 · AI 纪要覆盖率 | 无补录用主会末检，有补录用 `phase_final=true` 的补录末检 | 协作纪要任务成功后，用 `final_sop_coverage` 更新比例、规则和逐要点结果 |
| 图三 · 协作纪要详情 | 后端单独发起纪要任务，成功后读取 `minutes` | 正文、问答、案例、补讲和最终遗漏使用同一份复核结果 |

## 1. 一键进会并冻结规则

`POST /api/v1/sop/meetings/start`

- `meeting_id` 由业务后端分配，同一场会议使用同一个 ID。
- `rules` 为本场选中的完整启用基础规则，字段沿用 [静态 SOP 导出](../../静态SOP.json)。`recognitionPoints` 列出识别要点，`recognitionPrompt` 提供语义判定提示，`coverageMode` 指定全部命中 `all` 或任一命中 `any`。覆盖率分母取本场快照中的规则数。
- 算法提交快照后返回 `201`。原样重试返回 `200` 和原快照。相同会议 ID 携带不同规则返回 `409 SNAPSHOT_CONFLICT`。

**请求**

```json
{
  "meeting_id": "demo-meeting-01",
  "rules": [
    {
      "id": "sop-base-01",
      "name": "职业形象与飞行装具检查",
      "sopStage": "协作确认",
      "itemCategory": "协作确认",
      "ruleType": "base",
      "slot": "强制必讲",
      "riskLevel": "中",
      "coverageMode": "any",
      "recognitionPoints": [
        {
          "name": "职业形象检查",
          "description": "确认组员仪容仪表符合出勤标准。"
        },
        {
          "name": "飞行装具检查",
          "description": "确认飞行装具符合要求。"
        }
      ],
      "recognitionPrompt": "识别职业形象和飞行装具检查是否已完成。",
      "source": "附件3.客舱乘务组航前协作会参考话术（2026版）.pdf",
      "schemaVersion": "sop-v3",
      "enabled": true
    },
    {
      "id": "demo-duty",
      "name": "分工确认",
      "sopStage": "协作确认",
      "itemCategory": "协作确认",
      "ruleType": "base",
      "slot": "强制必讲",
      "riskLevel": "中",
      "coverageMode": "any",
      "recognitionPoints": [
        {
          "name": "资料核对分工",
          "description": "明确负责资料核对的岗位。"
        }
      ],
      "recognitionPrompt": "识别会上是否确认分工确认。",
      "source": "附件3.客舱乘务组航前协作会参考话术（2026版）.pdf",
      "schemaVersion": "sop-v3",
      "enabled": true
    }
  ]
}
```

**响应 `201`**

```json
{
  "meeting_id": "demo-meeting-01",
  "snapshot_id": "snap-7fb9d1",
  "state": "main_ready",
  "ready": true,
  "accepted_rule_count": 2
}
```

## 2. 主会、补录统一转写收稿

`POST /api/v1/sop/transcripts`

| 字段 | 中文说明 |
|---|---|
| `meeting_id` | 入会接口已确认的业务会议 ID |
| `phase` | `main` 表示主会，`supplement` 表示补录 |
| `batch_id` | 阶段内稳定批次 ID，网络重试复用原值和原请求 |
| `is_final` | 主会固定为 `false`。补录传 `true` 时永久封口 |
| `segments` | 本次新确认的 ASR 分句，单批最多 20 段。补录尾段已提前提交时，可发 `segments: []` 的最终批 |
| `segments[].segment_id` / `seq` | 分句 ID 在同一会议内唯一。序号在各阶段分别从 1 开始，连续递增 |
| `segments[].text` | 后端确认的分句原文，必须含有效文本 |
| `segments[].audio_start_ms` / `audio_end_ms` | 可选，成对提供，以对应阶段音频起点为零，结束不早于开始 |
| `segments[].speaker_id` | 必传。已识别时使用同场稳定的匿名 ID，无法识别时传 `null`。字段省略或字符串全空白返回 `422` |

数据提交后返回 `200`。后端按阶段串行发送，依据回执的 `through_seq` 和 `next_expected_seq` 更新进度。若超时或连接中断，按同一批次 ID 和相同 JSON 字段值重试。精确重放返回 `ack=duplicate`，沿用首次确认的时间、游标和任务 ID，封口后也可重放。持续缺序时先从 `next_expected_seq` 补齐。

算法侧按新增的已确认段数或最长等待时间触发后台识别，先达到任一条件即开始调度。主会默认 20 段或 180 秒，补录默认 5 段或 30 秒。计时起点是最早未审段的持久化接收时间。单批最多 20 段是 HTTP 收稿限制，业务后端可按实际到稿节奏提交。

### 主会收稿回执

会中轮次在算法侧异步运行，本接口同步返回收稿结果。业务后端在主会结束后查询完整覆盖结果。

**请求**

```json
{
  "meeting_id": "demo-meeting-01",
  "phase": "main",
  "batch_id": "main-batch-0001",
  "is_final": false,
  "segments": [
    {
      "segment_id": "main-0001",
      "seq": 1,
      "text": "大家确认仪容仪表检查已完成。",
      "speaker_id": "speaker-01",
      "audio_start_ms": 0,
      "audio_end_ms": 4200
    },
    {
      "segment_id": "main-0002",
      "seq": 2,
      "text": "资料核对这项由二号位负责。",
      "speaker_id": null
    }
  ]
}
```

**响应 `200`**

```json
{
  "meeting_id": "demo-meeting-01",
  "phase": "main",
  "batch_id": "main-batch-0001",
  "ack": "accepted",
  "received_count": 2,
  "through_seq": 2,
  "next_expected_seq": 3,
  "accepted_at": "2026-11-24T09:10:01Z",
  "review_task_id": null,
  "review_state": "not_scheduled"
}
```

### 补录收稿并异步识别

主会末检成功且仍有遗漏时，第一批补录自动开启该阶段。回执的 `review_task_id` 可立即用于轮询。任务在达到段数或等待阈值前为 `queued`。连续批次可合并进同一个待执行任务并共享 ID，开始执行后固定其输入末序号。下例是另一场会议的会中补录。该场完整入会规则、主会分句和末检结果见 [OpenAPI 场景示例](openapi.json)。

**请求**

```json
{
  "meeting_id": "demo-meeting-02",
  "phase": "supplement",
  "batch_id": "supplement-batch-0001",
  "is_final": false,
  "segments": [
    {
      "segment_id": "sup-0001",
      "seq": 1,
      "text": "现在确认装备已经交接。",
      "speaker_id": "speaker-02"
    }
  ]
}
```

**响应 `200`**

```json
{
  "meeting_id": "demo-meeting-02",
  "phase": "supplement",
  "batch_id": "supplement-batch-0001",
  "ack": "accepted",
  "received_count": 1,
  "through_seq": 1,
  "next_expected_seq": 2,
  "accepted_at": "2026-11-24T10:22:01Z",
  "review_task_id": "task-sup-live-02",
  "review_state": "queued"
}
```

结束补录前先收齐尾段。尾段可以随 `is_final=true` 的批次提交，或在尾段已确认后发送空最终批。最终批一经收稿即封口，并立即安排独立的末检任务。已向后端返回 ID 的会中任务提前执行并结算，末检随后按封口序号完成；会中任务失败时，末检仍按上次成功的累计状态和完整原文复核剩余要点。

<details>
<summary>展开空最终批请求</summary>

```json
{
  "meeting_id": "demo-meeting-02",
  "phase": "supplement",
  "batch_id": "supplement-batch-0002",
  "is_final": true,
  "segments": []
}
```

</details>

<details>
<summary>展开最终批回执</summary>

```json
{
  "meeting_id": "demo-meeting-02",
  "phase": "supplement",
  "batch_id": "supplement-batch-0002",
  "ack": "accepted",
  "received_count": 0,
  "through_seq": 1,
  "next_expected_seq": 2,
  "accepted_at": "2026-11-24T10:22:27Z",
  "review_task_id": "task-sup-end-02",
  "review_state": "queued"
}
```

</details>

后端按补录结果的 `through_seq` 应用累计覆盖，同一序号优先使用 `phase_final=true` 的末检结果。任务执行失败时保留上一份已校验结果。补录已封口的场次仍可发起纪要独立复核。

## 3. 结束主会并计算完整覆盖率

`POST /api/v1/sop/meetings/{meeting_id}/main/end`

路径参数 `meeting_id` 为业务会议 ID。等 ASR 尾段和全部主会批次收到持久化回执后，提交最终 `last_seq`。它必须等于算法已收主会游标。核对成功后封口并异步安排末检。算法继承会中已经验证的逐点结果，用封口后的全部主会原文复核剩余要点。覆盖率为 `已覆盖规则数 / 本场快照规则数`，每条规则计一次。

**请求**

```json
{
  "last_seq": 2
}
```

**响应 `202`**

```json
{
  "meeting_id": "demo-meeting-01",
  "task_id": "task-main-01",
  "kind": "main_final_review",
  "status": "queued",
  "poll_after_ms": 1000
}
```

使用 `task_id` 轮询。成功时返回全部规则和逐要点结果。图一根据 `omitted_rule_ids` 展示遗漏，业务后端决定是否发起补录。图二在无补录场次复用这份覆盖结果。主会若没有可用文本，提交 `last_seq=0` 会收到 `422 EMPTY_MAIN_TRANSCRIPT`。

## 4. 生成纪要并复核整场

`POST /api/v1/sop/meetings/{meeting_id}/minutes/generate`

路径参数 `meeting_id` 为主会末检已成功的会议 ID。请求体的 `meeting_info` 包含以下字段。

| 字段 | 中文说明 |
|---|---|
| `flight_no`、`flight_date` | 必填，航班号和航班日期 |
| `supplement_used` | 必填。实际发起补录时为 `true`，补录最终批须已回执。从未提交补录批时为 `false` |
| `departure`、`arrival`、`aircraft_type` | 可选，出发地、目的地和机型 |
| `crew_leader_name`、`crew_leader_employee_no`、`department` | 可选，乘务长姓名、员工号和部门 |
| `duration_seconds` | 可选，业务后端计算的有效会议时长，单位为秒 |

算法从收稿记录读取全文。首次受理时锁定输入并关闭补录入口。任务独立复核全部规则，抽取正文、问答、案例和补讲。业务后端通常在补录末检成功后发起纪要。补录已封口且末检重试耗尽时，也可直接发起独立复核，期间图二显示对应处理状态。

后端以纪要任务 ID 幂等保存详情和正式覆盖。成功后同时刷新图二和图三，即使覆盖率数值相同，也更新规则及要点。图二采用终审结果后，历史任务和晚到的主会、补录结果仍可查。纪要任务失败时，图二维持已有覆盖或处理状态。

**请求**

```json
{
  "meeting_info": {
    "flight_no": "DEMO01",
    "flight_date": "2026-11-24",
    "departure": "北京首都",
    "arrival": "上海浦东",
    "aircraft_type": "B737-800",
    "crew_leader_name": "示例乘务长",
    "crew_leader_employee_no": "DEMO-001",
    "department": "乘务一部",
    "duration_seconds": 1680,
    "supplement_used": false
  }
}
```

**响应 `202`**

```json
{
  "meeting_id": "demo-meeting-01",
  "task_id": "task-minutes-01",
  "kind": "minutes_generate",
  "status": "queued",
  "poll_after_ms": 1500
}
```

## 5. 查询任务进度和结果

`GET /api/v1/sop/tasks/{task_id}`

路径参数 `task_id` 取自收稿回执的 `review_task_id` 或异步操作回执的 `task_id`。GET 无请求体。`poll_after_ms` 是异步操作回执建议的首次轮询等待时间，单位为毫秒。

所有响应包含 `meeting_id`、`task_id`、`kind`、`status`。其余字段按状态返回。

| `status` | 附加字段 | 后端处理 |
|---|---|---|
| `queued` / `running` | 无 | 保持处理中并继续轮询 |
| `succeeded` | `result`、`processing_duration_ms` | 主会 `main_final_review` 和补录 `supplement_review` 返回全规则逐点累计结果。纪要 `minutes_generate` 返回正式覆盖与结构化纪要 |
| `failed` | `error_code`、`retryable`、`processing_duration_ms` | 根据错误码和重试标记处理。主会末检、纪要可按约定重提原操作，补录任务由算法内部重试 |

`processing_duration_ms` 从本次执行开始计到终态，包含执行中的模型重试。排队和等待 ASR 尾段的时间另计。

### 排队或运行中 `200`

首次轮询可能收到以下排队回执。进入执行后 `status` 变为 `running`，字段相同。

```json
{
  "meeting_id": "demo-meeting-01",
  "task_id": "task-main-01",
  "kind": "main_final_review",
  "status": "queued"
}
```

### 主会末检成功 `200`

主会末检、补录会中、补录末检和纪要中的 `final_sop_coverage` 共用 `CoverageResult`。

| 字段 | 取值与用法 |
|---|---|
| `covered_rule_count`、`total_rule_count`、`coverage_rate` | 已覆盖规则数、快照规则数、两者相除的比例。每条规则计一次，比例为 0 到 1 |
| `rules[]` | 每条快照规则恰好一项，包含规则状态、`coverage_mode`、覆盖来源、判定依据及证据 |
| `rules[].point_results[]` | 本规则全部要点的名称、`point_description`、状态和证据分句 ID |
| `rules[].missing_points` | 本规则全部未命中要点名称，包含已覆盖 `any` 规则内的未命中要点 |
| `omitted_rule_ids` | 当前 `uncovered` 规则 ID。图一依据这些 ID 展示遗漏及未覆盖要点，图三从正式结果生成最终遗漏 |
| `phase_scope`、`through_seq`、`phase_final` | 范围、当前范围已审末序号、是否已审至封口。`main_and_supplement` 使用补录序号，`final` 取最后启用阶段的序号 |

按快照的 `coverageMode` 聚合。`any` 命中一个要点即可覆盖，其他未覆盖要点继续参加后续同阶段审查。`all` 需要全部要点，主会与补录的有效证据可联合满足。“已讨论”或证据不足的要点保持 `uncovered`。示例中仪容仪表已覆盖，飞行装具要点未覆盖，该规则仍按 `any` 计为覆盖。

```json
{
  "meeting_id": "demo-meeting-01",
  "task_id": "task-main-01",
  "kind": "main_final_review",
  "status": "succeeded",
  "processing_duration_ms": 17300,
  "result": {
    "phase_scope": "main",
    "through_seq": 2,
    "phase_final": true,
    "covered_rule_count": 1,
    "total_rule_count": 2,
    "coverage_rate": 0.5,
    "rules": [
      {
        "rule_id": "sop-base-01",
        "rule_name": "职业形象与飞行装具检查",
        "sop_stage": "协作确认",
        "risk_level": "中",
        "coverage_mode": "any",
        "status": "covered",
        "covered_by": "main",
        "explanation": "any 模式下，已确认仪容仪表检查即可满足规则。",
        "point_results": [
          {
            "point_name": "职业形象检查",
            "point_description": "确认组员仪容仪表符合出勤标准。",
            "status": "covered",
            "evidence_segment_ids": [
              "main-0001"
            ]
          },
          {
            "point_name": "飞行装具检查",
            "point_description": "确认飞行装具符合要求。",
            "status": "uncovered",
            "evidence_segment_ids": []
          }
        ],
        "missing_points": [
          "飞行装具检查"
        ],
        "evidence": [
          {
            "phase": "main",
            "segment_id": "main-0001",
            "seq": 1,
            "quote": "大家确认仪容仪表检查已完成。",
            "audio_start_ms": 0,
            "audio_end_ms": 4200
          }
        ]
      },
      {
        "rule_id": "demo-duty",
        "rule_name": "分工确认",
        "sop_stage": "协作确认",
        "risk_level": "中",
        "coverage_mode": "any",
        "status": "uncovered",
        "covered_by": null,
        "explanation": "本轮未识别到资料核对分工的有效证据。",
        "point_results": [
          {
            "point_name": "资料核对分工",
            "point_description": "明确负责资料核对的岗位。",
            "status": "uncovered",
            "evidence_segment_ids": []
          }
        ],
        "missing_points": [
          "资料核对分工"
        ],
        "evidence": []
      }
    ],
    "omitted_rule_ids": [
      "demo-duty"
    ]
  }
}
```

### 补录会中成功 `200`

后端以 `review_task_id` 轮询。示例中 `phase_final=false`，算法使用主会的清单核对证据和补录的交接证据，更新 `all` 规则。页面在接到该结果时就可打钩。

<details>
<summary>展开会中累计覆盖响应</summary>

```json
{
  "meeting_id": "demo-meeting-02",
  "task_id": "task-sup-live-02",
  "kind": "supplement_review",
  "status": "succeeded",
  "processing_duration_ms": 2800,
  "result": {
    "phase_scope": "main_and_supplement",
    "through_seq": 1,
    "phase_final": false,
    "covered_rule_count": 1,
    "total_rule_count": 3,
    "coverage_rate": 0.3333333333333333,
    "rules": [
      {
        "rule_id": "demo-equipment",
        "rule_name": "交接检查",
        "sop_stage": "协作确认",
        "risk_level": "中",
        "coverage_mode": "all",
        "status": "covered",
        "covered_by": "supplement",
        "explanation": "主会确认清单，补录确认装备交接，两项均满足。",
        "point_results": [
          {
            "point_name": "清单核对",
            "point_description": "确认清单已核对。",
            "status": "covered",
            "evidence_segment_ids": [
              "main-0001"
            ]
          },
          {
            "point_name": "交接确认",
            "point_description": "确认装备已完成交接。",
            "status": "covered",
            "evidence_segment_ids": [
              "sup-0001"
            ]
          }
        ],
        "missing_points": [],
        "evidence": [
          {
            "phase": "main",
            "segment_id": "main-0001",
            "seq": 1,
            "quote": "会前清单已经核对。"
          },
          {
            "phase": "supplement",
            "segment_id": "sup-0001",
            "seq": 1,
            "quote": "现在确认装备已经交接。"
          }
        ]
      },
      {
        "rule_id": "demo-duty",
        "rule_name": "分工确认",
        "sop_stage": "协作确认",
        "risk_level": "中",
        "coverage_mode": "any",
        "status": "uncovered",
        "covered_by": null,
        "explanation": "本轮未识别到资料核对分工的有效证据。",
        "point_results": [
          {
            "point_name": "资料核对分工",
            "point_description": "明确负责资料核对的岗位。",
            "status": "uncovered",
            "evidence_segment_ids": []
          }
        ],
        "missing_points": [
          "资料核对分工"
        ],
        "evidence": []
      },
      {
        "rule_id": "demo-records",
        "rule_name": "记录归档确认",
        "sop_stage": "协作确认",
        "risk_level": "中",
        "coverage_mode": "any",
        "status": "uncovered",
        "covered_by": null,
        "explanation": "完整转写未找到记录已归档的确认。",
        "point_results": [
          {
            "point_name": "确认归档",
            "point_description": "确认记录已归档。",
            "status": "uncovered",
            "evidence_segment_ids": []
          }
        ],
        "missing_points": [
          "确认归档"
        ],
        "evidence": []
      }
    ],
    "omitted_rule_ids": [
      "demo-duty",
      "demo-records"
    ]
  }
}
```

</details>

### 补录末检成功 `200`

补录任务返回相同的规则结构。`through_seq` 为补录已审末序号，`phase_final=true` 表示已审至补录封口。`covered_by` 指示覆盖来源，`null` 表示规则未覆盖。下例对应最终批的 `task-sup-end-02`。该版本可先显示在图二。

```json
{
  "meeting_id": "demo-meeting-02",
  "task_id": "task-sup-end-02",
  "kind": "supplement_review",
  "status": "succeeded",
  "processing_duration_ms": 1000,
  "result": {
    "phase_scope": "main_and_supplement",
    "through_seq": 1,
    "phase_final": true,
    "covered_rule_count": 1,
    "total_rule_count": 3,
    "coverage_rate": 0.3333333333333333,
    "rules": [
      {
        "rule_id": "demo-equipment",
        "rule_name": "交接检查",
        "sop_stage": "协作确认",
        "risk_level": "中",
        "coverage_mode": "all",
        "status": "covered",
        "covered_by": "supplement",
        "explanation": "主会确认清单，补录确认装备交接，两项均满足。",
        "point_results": [
          {
            "point_name": "清单核对",
            "point_description": "确认清单已核对。",
            "status": "covered",
            "evidence_segment_ids": [
              "main-0001"
            ]
          },
          {
            "point_name": "交接确认",
            "point_description": "确认装备已完成交接。",
            "status": "covered",
            "evidence_segment_ids": [
              "sup-0001"
            ]
          }
        ],
        "missing_points": [],
        "evidence": [
          {
            "phase": "main",
            "segment_id": "main-0001",
            "seq": 1,
            "quote": "会前清单已经核对。"
          },
          {
            "phase": "supplement",
            "segment_id": "sup-0001",
            "seq": 1,
            "quote": "现在确认装备已经交接。"
          }
        ]
      },
      {
        "rule_id": "demo-duty",
        "rule_name": "分工确认",
        "sop_stage": "协作确认",
        "risk_level": "中",
        "coverage_mode": "any",
        "status": "uncovered",
        "covered_by": null,
        "explanation": "本轮未识别到资料核对分工的有效证据。",
        "point_results": [
          {
            "point_name": "资料核对分工",
            "point_description": "明确负责资料核对的岗位。",
            "status": "uncovered",
            "evidence_segment_ids": []
          }
        ],
        "missing_points": [
          "资料核对分工"
        ],
        "evidence": []
      },
      {
        "rule_id": "demo-records",
        "rule_name": "记录归档确认",
        "sop_stage": "协作确认",
        "risk_level": "中",
        "coverage_mode": "any",
        "status": "uncovered",
        "covered_by": null,
        "explanation": "完整转写未找到记录已归档的确认。",
        "point_results": [
          {
            "point_name": "确认归档",
            "point_description": "确认记录已归档。",
            "status": "uncovered",
            "evidence_segment_ids": []
          }
        ],
        "missing_points": [
          "确认归档"
        ],
        "evidence": []
      }
    ],
    "omitted_rule_ids": [
      "demo-duty",
      "demo-records"
    ]
  }
}
```

### 纪要生成成功 `200`

`main_omitted_rule_ids` 保留首份遗漏清单，`final_sop_coverage` 刷新图二。图三按以下结构展示。

| 字段 | 内容 |
|---|---|
| `minutes.sections[]` | 主会内容，每个 `sop_stage` 归为一组。确有原文依据的非 SOP 事项归入「其他会议事项」 |
| `topics[]` | 每组包含一个或多个议题。`rule_id` 对应快照规则，非 SOP 事项为 `null`。`topic` 是议题标题，`blocks[]` 是按原文顺序组织的内容 |
| `blocks[]` 的 `paragraph` | 通报、安排或分工的摘要 `text`，附原文证据 |
| `blocks[]` 的 `qa` | `title`、有序 `turns` 及逐轮证据。`source_mode=dialogue` 代表会上真实互动，`summarized` 代表按有证据的发言归纳。真实互动只有提问时只返回 Q |
| `blocks[]` 的 `case` | `title`、原文证据，以及案例正文 `text` 或按发言整理的 `turns`，二者也可同时提供。只提及的案例可注明未展开 |
| `minutes.supplement_sections[]` | 同样按阶段和议题归组。只包含主会原遗漏中确需补录证据才覆盖的规则及实际补讲。无相应补讲时为空，页面隐藏该区域 |
| 最终遗漏 | 从 `final_sop_coverage.rules` 取 `uncovered` 规则及未覆盖要点和原因，直接用于图三底部 |

主会纪要引用主会分句，补录纪要引用补录分句。整场覆盖结果可同时引用两个阶段以说明规则是如何补齐的。

下例无补录。图二起初复用主会覆盖率 `0.5`，纪要查回主会原文，纠正分工漏判并返回 `1.0`。

```json
{
  "meeting_id": "demo-meeting-01",
  "task_id": "task-minutes-01",
  "kind": "minutes_generate",
  "status": "succeeded",
  "processing_duration_ms": 23100,
  "result": {
    "main_omitted_rule_ids": [
      "demo-duty"
    ],
    "final_sop_coverage": {
      "phase_scope": "final",
      "through_seq": 2,
      "phase_final": true,
      "covered_rule_count": 2,
      "total_rule_count": 2,
      "coverage_rate": 1.0,
      "rules": [
        {
          "rule_id": "sop-base-01",
          "rule_name": "职业形象与飞行装具检查",
          "sop_stage": "协作确认",
          "risk_level": "中",
          "coverage_mode": "any",
          "status": "covered",
          "covered_by": "main",
          "explanation": "any 模式下，已确认仪容仪表检查即可满足规则。",
          "point_results": [
            {
              "point_name": "职业形象检查",
              "point_description": "确认组员仪容仪表符合出勤标准。",
              "status": "covered",
              "evidence_segment_ids": [
                "main-0001"
              ]
            },
            {
              "point_name": "飞行装具检查",
              "point_description": "确认飞行装具符合要求。",
              "status": "uncovered",
              "evidence_segment_ids": []
            }
          ],
          "missing_points": [
            "飞行装具检查"
          ],
          "evidence": [
            {
              "phase": "main",
              "segment_id": "main-0001",
              "seq": 1,
              "quote": "大家确认仪容仪表检查已完成。",
              "audio_start_ms": 0,
              "audio_end_ms": 4200
            }
          ]
        },
        {
          "rule_id": "demo-duty",
          "rule_name": "分工确认",
          "sop_stage": "协作确认",
          "risk_level": "中",
          "coverage_mode": "any",
          "status": "covered",
          "covered_by": "main",
          "explanation": "主会原文明确资料核对由二号位负责，终审纠正末检漏判。",
          "point_results": [
            {
              "point_name": "资料核对分工",
              "point_description": "明确负责资料核对的岗位。",
              "status": "covered",
              "evidence_segment_ids": [
                "main-0002"
              ]
            }
          ],
          "missing_points": [],
          "evidence": [
            {
              "phase": "main",
              "segment_id": "main-0002",
              "seq": 2,
              "quote": "资料核对这项由二号位负责。"
            }
          ]
        }
      ],
      "omitted_rule_ids": []
    },
    "minutes": {
      "title": "DEMO01 航前协作会议纪要",
      "generated_at": "2026-11-24T09:21:24Z",
      "meeting_info": {
        "flight_no": "DEMO01",
        "flight_date": "2026-11-24",
        "departure": "北京首都",
        "arrival": "上海浦东",
        "aircraft_type": "B737-800",
        "crew_leader_name": "示例乘务长",
        "crew_leader_employee_no": "DEMO-001",
        "department": "乘务一部",
        "duration_seconds": 1680,
        "supplement_used": false
      },
      "sections": [
        {
          "sop_stage": "协作确认",
          "topics": [
            {
              "rule_id": "sop-base-01",
              "topic": "职业形象与飞行装具检查",
              "blocks": [
                {
                  "kind": "paragraph",
                  "text": "乘务组确认仪容仪表检查已完成。",
                  "evidence": [
                    {
                      "phase": "main",
                      "segment_id": "main-0001",
                      "seq": 1,
                      "quote": "大家确认仪容仪表检查已完成。",
                      "audio_start_ms": 0,
                      "audio_end_ms": 4200
                    }
                  ]
                }
              ]
            },
            {
              "rule_id": "demo-duty",
              "topic": "分工确认",
              "blocks": [
                {
                  "kind": "paragraph",
                  "text": "资料核对由二号位负责。",
                  "evidence": [
                    {
                      "phase": "main",
                      "segment_id": "main-0002",
                      "seq": 2,
                      "quote": "资料核对这项由二号位负责。"
                    }
                  ]
                }
              ]
            }
          ]
        }
      ],
      "supplement_sections": []
    }
  }
}
```

有补录场次先用补录末检的 `1/3`，纪要复核后更新为 `2/3`。交接检查仍来自补录，分工恢复到主会正文，记录归档确认继续列为最终遗漏。

<details>
<summary>展开含补讲、实际问答、归纳问答和案例的纪要响应</summary>

```json
{
  "meeting_id": "demo-meeting-02",
  "task_id": "task-minutes-02",
  "kind": "minutes_generate",
  "status": "succeeded",
  "processing_duration_ms": 67800,
  "result": {
    "main_omitted_rule_ids": [
      "demo-equipment",
      "demo-duty",
      "demo-records"
    ],
    "final_sop_coverage": {
      "phase_scope": "final",
      "through_seq": 1,
      "phase_final": true,
      "covered_rule_count": 2,
      "total_rule_count": 3,
      "coverage_rate": 0.6666666666666666,
      "rules": [
        {
          "rule_id": "demo-equipment",
          "rule_name": "交接检查",
          "sop_stage": "协作确认",
          "risk_level": "中",
          "coverage_mode": "all",
          "status": "covered",
          "covered_by": "supplement",
          "explanation": "主会确认清单，补录确认装备交接，两项均满足。",
          "point_results": [
            {
              "point_name": "清单核对",
              "point_description": "确认清单已核对。",
              "status": "covered",
              "evidence_segment_ids": [
                "main-0001"
              ]
            },
            {
              "point_name": "交接确认",
              "point_description": "确认装备已完成交接。",
              "status": "covered",
              "evidence_segment_ids": [
                "sup-0001"
              ]
            }
          ],
          "missing_points": [],
          "evidence": [
            {
              "phase": "main",
              "segment_id": "main-0001",
              "seq": 1,
              "quote": "会前清单已经核对。"
            },
            {
              "phase": "supplement",
              "segment_id": "sup-0001",
              "seq": 1,
              "quote": "现在确认装备已经交接。"
            }
          ]
        },
        {
          "rule_id": "demo-duty",
          "rule_name": "分工确认",
          "sop_stage": "协作确认",
          "risk_level": "中",
          "coverage_mode": "any",
          "status": "covered",
          "covered_by": "main",
          "explanation": "主会原文和问答确认二号位负责资料核对。",
          "point_results": [
            {
              "point_name": "资料核对分工",
              "point_description": "明确负责资料核对的岗位。",
              "status": "covered",
              "evidence_segment_ids": [
                "main-0001"
              ]
            }
          ],
          "missing_points": [],
          "evidence": [
            {
              "phase": "main",
              "segment_id": "main-0001",
              "seq": 1,
              "quote": "资料核对由二号位负责。"
            }
          ]
        },
        {
          "rule_id": "demo-records",
          "rule_name": "记录归档确认",
          "sop_stage": "协作确认",
          "risk_level": "中",
          "coverage_mode": "any",
          "status": "uncovered",
          "covered_by": null,
          "explanation": "完整转写未找到记录已归档的确认。",
          "point_results": [
            {
              "point_name": "确认归档",
              "point_description": "确认记录已归档。",
              "status": "uncovered",
              "evidence_segment_ids": []
            }
          ],
          "missing_points": [
            "确认归档"
          ],
          "evidence": []
        }
      ],
      "omitted_rule_ids": [
        "demo-records"
      ]
    },
    "minutes": {
      "title": "DEMO02 航前协作会议纪要",
      "generated_at": "2026-11-24T10:24:10Z",
      "meeting_info": {
        "flight_no": "DEMO02",
        "flight_date": "2026-11-24",
        "departure": "北京首都",
        "arrival": "上海浦东",
        "aircraft_type": "B737-800",
        "crew_leader_name": "示例乘务长",
        "crew_leader_employee_no": "DEMO-001",
        "department": "乘务一部",
        "duration_seconds": 1680,
        "supplement_used": true
      },
      "sections": [
        {
          "sop_stage": "协作确认",
          "topics": [
            {
              "rule_id": "demo-equipment",
              "topic": "交接检查",
              "blocks": [
                {
                  "kind": "paragraph",
                  "text": "会前清单已核对。",
                  "evidence": [
                    {
                      "phase": "main",
                      "segment_id": "main-0001",
                      "seq": 1,
                      "quote": "会前清单已经核对。"
                    }
                  ]
                }
              ]
            },
            {
              "rule_id": "demo-duty",
              "topic": "分工确认",
              "blocks": [
                {
                  "kind": "qa",
                  "source_mode": "dialogue",
                  "turns": [
                    {
                      "role": "question",
                      "text": "哪一号位负责资料核对？",
                      "evidence": [
                        {
                          "phase": "main",
                          "segment_id": "main-0002",
                          "seq": 2,
                          "quote": "资料由哪个岗位核对？"
                        }
                      ]
                    },
                    {
                      "role": "answer",
                      "text": "二号位负责。",
                      "evidence": [
                        {
                          "phase": "main",
                          "segment_id": "main-0003",
                          "seq": 3,
                          "quote": "二号位负责核对。"
                        }
                      ]
                    },
                    {
                      "role": "answer",
                      "text": "另一条发言也确认由二号位负责。",
                      "evidence": [
                        {
                          "phase": "main",
                          "segment_id": "main-0004",
                          "seq": 4,
                          "quote": "我也确认是二号位。"
                        }
                      ]
                    }
                  ],
                  "evidence": [
                    {
                      "phase": "main",
                      "segment_id": "main-0002",
                      "seq": 2,
                      "quote": "资料由哪个岗位核对？"
                    },
                    {
                      "phase": "main",
                      "segment_id": "main-0003",
                      "seq": 3,
                      "quote": "二号位负责核对。"
                    },
                    {
                      "phase": "main",
                      "segment_id": "main-0004",
                      "seq": 4,
                      "quote": "我也确认是二号位。"
                    }
                  ],
                  "title": "资料核对的责任号位"
                },
                {
                  "kind": "qa",
                  "source_mode": "dialogue",
                  "turns": [
                    {
                      "role": "question",
                      "text": "核对结束后什么时候汇报？",
                      "evidence": [
                        {
                          "phase": "main",
                          "segment_id": "main-0005",
                          "seq": 5,
                          "quote": "资料核对结束后什么时候汇报？"
                        }
                      ]
                    }
                  ],
                  "evidence": [
                    {
                      "phase": "main",
                      "segment_id": "main-0005",
                      "seq": 5,
                      "quote": "资料核对结束后什么时候汇报？"
                    }
                  ],
                  "title": "资料核对后的汇报时间"
                },
                {
                  "kind": "qa",
                  "source_mode": "summarized",
                  "turns": [
                    {
                      "role": "question",
                      "text": "本次资料核对如何分工？",
                      "evidence": [
                        {
                          "phase": "main",
                          "segment_id": "main-0001",
                          "seq": 1,
                          "quote": "资料核对由二号位负责。"
                        }
                      ]
                    },
                    {
                      "role": "answer",
                      "text": "由二号位负责。",
                      "evidence": [
                        {
                          "phase": "main",
                          "segment_id": "main-0001",
                          "seq": 1,
                          "quote": "资料核对由二号位负责。"
                        }
                      ]
                    }
                  ],
                  "evidence": [
                    {
                      "phase": "main",
                      "segment_id": "main-0001",
                      "seq": 1,
                      "quote": "资料核对由二号位负责。"
                    }
                  ],
                  "title": "资料核对分工确认"
                },
                {
                  "kind": "case",
                  "title": "资料标签混用案例",
                  "text": "会上提到曾发生两套资料标签混用，核对发现后分开存放。",
                  "evidence": [
                    {
                      "phase": "main",
                      "segment_id": "main-0006",
                      "seq": 6,
                      "quote": "举个例子，上次两套资料标签混用了，核对时发现问题，后来分开放置。"
                    }
                  ]
                }
              ]
            }
          ]
        }
      ],
      "supplement_sections": [
        {
          "sop_stage": "协作确认",
          "topics": [
            {
              "rule_id": "demo-equipment",
              "topic": "交接检查",
              "blocks": [
                {
                  "kind": "paragraph",
                  "text": "补录确认装备已经交接。",
                  "evidence": [
                    {
                      "phase": "supplement",
                      "segment_id": "sup-0001",
                      "seq": 1,
                      "quote": "现在确认装备已经交接。"
                    }
                  ]
                }
              ]
            }
          ]
        }
      ]
    }
  }
}
```

</details>

### 任务失败 `200`

查询成功时返回 HTTP `200`。示例为纪要任务模型超时，任务状态为 `failed`。出错时图二保留此前成功版本。

```json
{
  "meeting_id": "demo-meeting-01",
  "task_id": "task-minutes-failed-01",
  "kind": "minutes_generate",
  "status": "failed",
  "processing_duration_ms": 45000,
  "error_code": "MODEL_TIMEOUT",
  "retryable": true
}
```

## 回执未知和失败重试

| 情形 | 处理方式 |
|---|---|
| 收稿请求超时或 `503` | 保留并重传原请求。根据原批次回执更新进度 |
| `409 SEGMENT_GAP` / `SEGMENT_OVERLAP` / `BATCH_ID_CONFLICT` | 对照已确认游标补齐缺口。已经接受的批次始终对应原请求内容 |
| 主会最终序号不符 | 大于收稿游标为 `409 SEGMENT_GAP`，小于游标为 `409 LAST_SEQ_MISMATCH`，响应都给出下一期望序号 |
| 阶段条件未满足 | `409`。已封口或纪要受理后拒收新分句 `PHASE_FINALIZED`。主会结果未就绪 `MAIN_RESULT_NOT_READY`、补录不开放 `SUPPLEMENT_NOT_ALLOWED`、补录未封口 `SUPPLEMENT_NOT_FINALIZED`、补录标记与实际状态不一致 `SUPPLEMENT_STATE_MISMATCH` |
| 重复触发主会结束或纪要 | 原参数重提时，活跃任务返回 `202` 和原 ID，成功或不可重试失败返回 `200` 和原 ID。可重试失败时创建一个新尝试并返回新 ID，历史任务可继续查询。参数变化返回 `409 OPERATION_INPUT_CONFLICT` |
| 其他请求错误 | `401` 核对服务凭证，`404` 核对会议或任务 ID，`413` 整批拒收后拆小并使用新批次 ID，`422` 修正参数后提交 |

例如收稿发现缺序时返回 `409`。

```json
{
  "code": "SEGMENT_GAP",
  "message": "分句序号存在缺口，请从 next_expected_seq 继续发送。",
  "meeting_id": "demo-meeting-01",
  "request_id": "req-01JDC7F6",
  "next_expected_seq": 5
}
```

算法侧保留规则、确认分句、收稿回执和任务结果。Demo 运维说明提供测试地址、证书和合成联调命令。[V0.7 算法方案](design.md) · [Demo 联调与运维](demo-runbook.md)
