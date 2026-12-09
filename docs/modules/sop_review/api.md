# 航前协作 · SOP 识别与协作纪要接口（契约 0.8.0）

**后端接入要点：普通批只确认收稿，最后一批同时收稿和封口；识别结果由算法推给业务后端。** 契约版本升级不改变 URL 的 `/api/v1` 前缀。[OpenAPI 3.1](openapi.json) 含双方接口、字段中文说明、错误和完整合成示例；[算法方案](design.md)描述如何判定；[业务后端结果接收接口](backend-result-receiver.md)描述如何可靠投递。后端联调使用 `192.168.16.69:18117` 和原入站令牌，同一端口接受 `http://` 和 `https://`，HTTPS 使用测试 CA。新会议使用本版契约，切换前已创建的会议按原协议收尾。`18128` 候选实例和 `18129` 测试回调接收器已于 2026-12-01 停用。[运行与凭证说明](demo-runbook.md) · [统一集成验收记录](../../ai-work/tasks/unified-dev-integration.md)。

## 一次会议的调用顺序

| 提供方 | 接口 | 成功意味着什么 |
|---|---|---|
| 算法 | `POST /api/v1/sop/meetings/start` | `201` 冻结会议元信息及规则快照；原样重试 `200` |
| 算法 | `POST /api/v1/sop/transcripts` | `200` 表示本批已持久化；两阶段均以 `is_final=true` 封口并安排末检，不同步等待模型 |
| 算法 | `POST /api/v1/sop/meetings/{meeting_id}/minutes/generate` | **仅主会有漏项且用户选择不补录时**发起；首次 `202`。不为自动路径再发一次 |
| **业务后端** | `POST /api/v1/sop-provider/task-results` | 算法发结果，业务后端写入成功才回 `204`。前端通过业务后端获得更新 |
| 算法 | `GET /api/v1/sop/tasks/{task_id}` | 漏送排查、断线补查或灰度核对；不是正常业务的刷新机制 |

| 主会末检结果及用户决定 | 后端下一步 | 谁发起纪要、用哪些稿件 |
|---|---|---|
| 主会全部**规则**达标 | 展示主会最终结果；不再开补录、不调用纪要接口 | 算法自动发起，只读主会全文 |
| 主会仍有漏项；用户跳过补录 | 明确调用一次 `minutes/generate` | 手动决定后算法执行，只读主会全文 |
| 主会仍有漏项；用户补录 | 继续往同一转写接口发 `phase=supplement`，末批封口 | 补录末检成功后算法自动发起，无论是否尚有漏项，读主会和补录全文 |

算法不能从沉默或超时推断用户跳过了补录。主会有漏项后，在业务做出分支选择前保留会议状态。传输协议按环境配置，18117 测试环境同一端口接受 HTTP 和 HTTPS；算法入站凭证与业务接收推送的凭证分开。

`meeting_id`（含路径参数）、`batch_id`、`segment_id` 必须为非空白字符串，最长 256 个 Unicode 字符（按码点计数，不按 UTF-8 字节数或 UTF-16 代码单元计数）。此限制同时适用于 V0.7、V0.8 入站请求，超长返回 `422`；错误响应不回显超长 ID 或业务原文，会议 ID 超长时响应的 `meeting_id` 为 `null`。

## 1. 一键进会：先准备后续自动生成所需的信息

`POST /api/v1/sop/meetings/start`。`meeting_id` 是业务侧稳定 ID；`rules` 是本场**完整**、非空的启用规则快照（含基础规则及开会时已命中风险点的动态风险覆盖规则），采用[静态 SOP 字段](../../静态SOP.json)。`meeting_info` 前移到开会请求：至少有 `flight_no`、`flight_date`，其余可选字段以实际已知值为准。不要在此预测是否补录、填假时长或用模型补造元信息；`supplement_used` 是结果中按封存输入形成的事实。`ready=true` 后可以发送首批。相同会议 ID 的精确重放复用快照；篡改已冻结的规则或元信息返回冲突。

**withoutSupplement · 未补录会议的规则快照**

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
  ],
  "meeting_info": {
    "flight_no": "DEMO01",
    "flight_date": "2026-11-24",
    "departure": "北京首都",
    "arrival": "上海浦东",
    "aircraft_type": "B737-800",
    "crew_leader_name": "示例乘务长",
    "crew_leader_employee_no": "DEMO-001",
    "department": "乘务一部"
  }
}
```

**201 · 首次入会，新快照**

```json
{
  "meeting_id": "demo-meeting-01",
  "snapshot_id": "snap-7fb9d1",
  "state": "main_ready",
  "ready": true,
  "accepted_rule_count": 2
}
```

**重复开会安全重试 · 示例**

```json
{
  "meeting_id": "demo-meeting-01",
  "snapshot_id": "snap-7fb9d1",
  "state": "main_ready",
  "ready": true,
  "accepted_rule_count": 2
}
```

**mainAllCovered · 主会全覆盖自动纪要的入会快照**

```json
{
  "meeting_id": "demo-meeting-03",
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
    }
  ],
  "meeting_info": {
    "flight_no": "DEMO03",
    "flight_date": "2026-11-24",
    "departure": "北京首都",
    "arrival": "上海浦东",
    "aircraft_type": "B737-800",
    "crew_leader_name": "示例乘务长",
    "crew_leader_employee_no": "DEMO-001",
    "department": "乘务一部"
  }
}
```

**全覆盖场次快照 · 已冻结一条演示规则**

```json
{
  "meeting_id": "demo-meeting-03",
  "snapshot_id": "snap-demo-03",
  "state": "main_ready",
  "ready": true,
  "accepted_rule_count": 1
}
```


## 2. 同一转写接口完成收稿和阶段末检

`POST /api/v1/sop/transcripts`。传的是**已确认 ASR 文本**和可选音频定位，不上传音频文件。按阶段连续序号发送，业务侧只在确认 ASR 尾句已到齐时才标记最后一批。

| 字段 | 调用约定 |
|---|---|
| `meeting_id` / `phase` | 同一场会议；`main`、`supplement` 各自从 `seq=1` 开始 |
| `batch_id` | 在本会议本阶段唯一；超时按同 ID、同内容、同 `is_final` 重传 |
| `is_final` | **两阶段含义相同**：`false` 仍可追加；`true` 表示本批是本阶段最后一批。收齐并验序后永久封口。批内有多段时，最后一条为阶段尾段，不在每条分句上另加结束标志 |
| `segments` | 新到的确认分句，每批最多 20 条。可把尾句放在最终批；如果末句已经确认收妥，可用新 `batch_id` 发空数组和 `is_final=true`。不允许用空阶段完成末检 |
| `segment_id` / `seq` / `text` | 同场唯一分句 ID、本阶段连续序号和非空确认原文；证据始终回指原句 |
| `speaker_id` / `audio_start_ms` / `audio_end_ms` | 匿名说话人字段必传，无法辨别时传 `null`；时间可选、成对传入，相对本阶段起点 |

校验顺序：先识别批次精确重放，再校验阶段状态和连续性。缺序拒绝**整批**，不推进游标、不封口；按返回的 `next_expected_seq` 补齐后重发。封口后不得追加；最终批重放仍返回首次受理的时间、游标和 `review_task_id`（`ack` 改为 `duplicate`），不重复安排末检或纪要。同一批次 ID 不可从普通批“改写”为最终批。算法能识别序号缺口，但不能发现后端从未发送也未声明的未来尾句。

| 入站批次 | `200` 回执 | 算法完成识别后的对外动作 |
|---|---|---|
| 主会普通批 | 收稿游标，不提供内部预检任务 | 主会内部维护逐点命中及证据；不推送、不算覆盖率 |
| 主会最终批 | 稳定的主会末检任务 ID | 推全部规则、逐要点、遗漏与规则覆盖率；是否自动发起纪要按上表 |
| 补录普通批 | 关联的实时审查任务 ID；允许待执行批次合并 | 每当一个实时审查实际完成，推当前累计快照和游标；**没有 `coverage_rate`**，不能把缺省解释为 0% |
| 补录最终批 | 独立的补录末检任务 ID，即使与上一实时轮次游标相同 | 推含覆盖率的累计完整结果，并自动发起纪要；两个任务、两个通知，不让页面等待纪要 |

“完整”指**本阶段文本齐备、对外结果齐备**，不代表再问模型一遍所有规则。主会末检用主会完整转写检查尚未覆盖的要点。补录的候选仅为主会末检未达标规则中仍缺的要点：继承结构化状态和证据引用，**绝不把主会转写发给补录判定模型**。已达标 `any` 规则下残留的未覆盖要点仍如实列出，但不进补录候选。若没有候选，直接合成结果，不制造模型调用。收稿批大小不同于识别节奏，默认主会 50 段或 300 秒（超限尾窗回退重叠 10 段）、补录 5 段或 30 秒（超限尾窗回退重叠 2 段），封口不等定时器。

**mainBatch · 主会收稿**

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

**mainReceipt · 只确认主会收稿**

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
  "review_state": "not_scheduled",
  "is_final": false
}
```

**mainFinal · 已有主会分句后的独立封口批**

```json
{
  "meeting_id": "demo-meeting-01",
  "phase": "main",
  "batch_id": "main-batch-0002",
  "is_final": true,
  "segments": []
}
```

**mainFinalReceipt · 主会封口，立即受理主会末检**

```json
{
  "meeting_id": "demo-meeting-01",
  "phase": "main",
  "batch_id": "main-batch-0002",
  "ack": "accepted",
  "received_count": 0,
  "through_seq": 2,
  "next_expected_seq": 3,
  "accepted_at": "2026-11-24T09:10:02Z",
  "review_task_id": "task-main-01",
  "review_state": "queued",
  "is_final": true
}
```

**finalBatch replay · 主会最终批响应丢失后原样重放**

```json
{
  "meeting_id": "demo-meeting-01",
  "phase": "main",
  "batch_id": "main-batch-0002",
  "ack": "duplicate",
  "received_count": 0,
  "through_seq": 2,
  "next_expected_seq": 3,
  "accepted_at": "2026-11-24T09:10:02Z",
  "review_task_id": "task-main-01",
  "review_state": "queued",
  "is_final": true
}
```

**supplementLive · 补录会中新确认分句**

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

**supplementLiveReceipt · 会中回执和识别任务**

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
  "review_state": "queued",
  "is_final": false
}
```

**supplementFinal · 尾段已收齐后的空最终批**

```json
{
  "meeting_id": "demo-meeting-02",
  "phase": "supplement",
  "batch_id": "supplement-batch-0002",
  "is_final": true,
  "segments": []
}
```

**supplementFinalReceipt · 最终批回执和末检任务**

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
  "review_state": "queued",
  "is_final": true
}
```

**allCoveredMainFinal · 主会最终批直接携带尾段**

```json
{
  "meeting_id": "demo-meeting-03",
  "phase": "main",
  "batch_id": "main-batch-0001",
  "is_final": true,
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

**allCoveredMainFinalReceipt · 收妥尾段并安排主会末检**

```json
{
  "meeting_id": "demo-meeting-03",
  "phase": "main",
  "batch_id": "main-batch-0001",
  "ack": "accepted",
  "received_count": 2,
  "through_seq": 2,
  "next_expected_seq": 3,
  "accepted_at": "2026-11-24T09:10:01Z",
  "review_task_id": "task-main-03",
  "review_state": "queued",
  "is_final": true
}
```


## 3. 手动纪要：只用于明确跳过补录

`POST /api/v1/sop/meetings/{meeting_id}/minutes/generate`。`meeting_id` 在路径中；请求明确表示跳过，不再重新传会议元信息、规则或转写。只有主会末检成功、存在遗漏且补录尚未开始时才能首次走这条路径；补录已开始，不能用它“抢跑”。跳过与补录首批并发，用一次原子状态切换决定胜方；拒绝另一请求，不能丢弃已接受的补录。

自动、手动共用一条纪要流水线：锁定快照与各已选阶段最终游标，按本场**全部选定转写和完整规则**独立复核，保留原覆盖/遗漏、阶段归属与可追溯证据。一次发布 `minutes` 和 `final_sop_coverage`；独立复核允许纠正阶段结论，不覆盖主会/补录历史。业务后端收到通知后同时刷新覆盖概览与纪要详情。不要为了重试推送重新调用模型。

**skipSupplement · 用户选择跳过补录**

```json
{
  "supplement_used": false
}
```

**skipSupplement受理 · 明确跳过补录后受理纪要**

```json
{
  "meeting_id": "demo-meeting-01",
  "task_id": "task-minutes-01",
  "kind": "minutes_generate",
  "status": "queued"
}
```

**skipSupplementReplay · 重复跳过请求已成功，返回原纪要任务**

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


## 4. 结果主动推送：业务后端实现接收端

`POST /api/v1/sop-provider/task-results` 是**算法 → 业务后端**，不是算法提供的第 5 个入站路由。双方约定每环境的固定接收地址和专用 Bearer；不用在入会或分句中传任意回调 URL。请求信封 `{schema_version, event_type, event_id, event_seq, task}`：`event_id` 去重；`event_seq` 是同场发布序号（不是 ASR `seq`）；`task` 和任务 GET 的终态对象一致。`204` 无正文，只在结果及去重记录已持久化后返回。首次投递由提交后通知立即唤醒；网络延迟不可能为零，是否成功不能靠一次发包来推断。

| 哪种结果 | 业务后端消费方式 |
|---|---|
| 主会末检 | 显示全部规则和要点，按 `omitted_rule_ids` 构建可补充事项；`next_minutes_task_id` 表示已自动受理后续纪要，可用于补查 |
| 补录实时 | 更新主会原遗漏规则的勾选和证据；不显示实时覆盖率，不用轮询 |
| 补录末检 | 即使与最后实时结果 `through_seq` 相等，也以末检为准；以全场规则为分母，展示累计覆盖和遗漏 |
| 纪要成功 | 两阶段结束后最终权威版本。可先于迟到的阶段通知到达；收到后不让旧事件回退界面 |
| 对外任务失败 | 推失败终态及错误码，仅改变任务状态；不把“检测失败”当成“全部未覆盖”，不抹掉上轮成功结果 |

成功结果含 `phase_scope`、阶段 `through_seq` 和 `phase_final`（纪要中在 `final_sop_coverage` 内）。`rules[]` 逐条含规则状态、`covered_by`、快照 `coverage_mode`、每个要点状态/缺项及逐句证据；证据用 `phase`、`segment_id`、`seq`、`quote` 锁定原文，有时间时保留。主会证据已足够时归 `main`，需要补录才能满足时归 `supplement`，未达标为 `null`；`all` 规则允许用结构化结果组合两阶段不同要点的合法证据。不论主会还是补录，**末检覆盖率 = 已覆盖规则数 / 本场冻结规则总数**，不按要点数、不按补录候选数。终审也用同一分母。

四种 `event_type`（`main.final`、`supplement.live`、`supplement.final`、`minutes.final`）的完整请求、失败样例、去重及接收代码责任，见[业务后端需实现的结果接收接口](backend-result-receiver.md)。

## 5. 查询任务进度和结果

`GET /api/v1/sop/tasks/{task_id}` 保留，用于已知任务的补查。正常页面不必设置轮询定时器。普通主会批没有公开预检 ID；阶段末检 ID 来自最终批收稿回执；手动纪要 ID 来自受理回执；自动纪要 ID 来自阶段末检成功终态的 `next_minutes_task_id`，也在纪要本身的推送中出现。若连主会末检通知也漏收，可从原最终批回执开始补查，而非猜测 task ID。

| `status` | 任务字段（除 `meeting_id`、`task_id`、`kind`、`status`） |
|---|---|
| `queued` / `running` | 尚无结果或失败字段，只在补查接口出现 |
| `succeeded` | `processing_duration_ms`、`result`；自动受理纪要的阶段末检另带 `next_minutes_task_id` |
| `failed` | `processing_duration_ms`、`error_code`、`retryable`，不带虚构结果 |

主会末检（`MAIN_FINAL`，时限 `120` 秒）、补录末检（`SUPPLEMENT_FINAL`，时限 `300` 秒）与纪要（`minutes_generate`，时限 `600` 秒）遇到可重试失败时（`TASK_LEASE_EXHAUSTED` 除外），算法默认均用同一 `task_id` 在内部重跑一次：任务状态 `status` 会从 `running` 回到 `queued`，短暂退避后重新执行，期间不推送。重跑仍失败才推送 `failed` 终态，已推送的失败不再自动重算（其中 `MAIN_FINAL` 以 `retryable=true` 失败且尚无主会基线时，后端重放主会最终批可自动新建 `MAIN_FINAL` 任务恢复）；实时任务失败不重跑。

`processing_duration_ms` 仅计量**最后一次执行尝试（final attempt）**从开始运行到终态的处理耗时（毫秒），不含排队时间或此前失败重跑尝试的耗时。`MinutesDocument` 按 `sop_stage → topics → blocks` 组织 `paragraph`、`qa` 与 `case`：
- **`qa` 轮次（`turns`）**：支持多轮 `Q -> A -> Q -> A...`，其中末尾的 `role="question"` 可表示乘务长总结/要求收口；`source_mode="dialogue"` 下单条 `[Q]` 表示会上真实提问但未作答（不补造回答）。
- **`case` 轮次（`turns`）**：使用双轮 `turns` 时，`question` 描述事件背景、`answer` 描述防控或处置要求；仅简短提及而未展开讲述的案例，使用单条 `question` 轮次或 `text` 明确写明“未展开讲述”。
- **`evidence.quote`**：由程序按 `(phase, seq)` 从锁定 VAD 原文确定性回绑：长度不超过 260 字且非跨议题共享段时返回完整分句原文，超过 260 字或跨议题共享段时返回包含锚点的精准自然句/句窗摘录（最长 260 字）；`qa` 与纯 `turns` 的 `case` 公开 `evidence` 为各轮 `turn.evidence` 并集。

主会正文、实际补讲和终审遗漏分开展示。下列示例为任务对象，也是相应推送信封的 `task`；均可在 [IDL](openapi.json) 中定位。

**mainResult · 主会末检，未补录场景**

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

**mainResultWithOmissions · 有补录场景的主会遗漏**

```json
{
  "meeting_id": "demo-meeting-02",
  "task_id": "task-main-02",
  "kind": "main_final_review",
  "status": "succeeded",
  "processing_duration_ms": 16100,
  "result": {
    "phase_scope": "main",
    "through_seq": 6,
    "phase_final": true,
    "covered_rule_count": 0,
    "total_rule_count": 3,
    "coverage_rate": 0.0,
    "rules": [
      {
        "rule_id": "demo-equipment",
        "rule_name": "交接检查",
        "sop_stage": "协作确认",
        "risk_level": "中",
        "coverage_mode": "all",
        "status": "uncovered",
        "covered_by": null,
        "explanation": "清单已核对，主会未提及交接完成。",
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
            "status": "uncovered",
            "evidence_segment_ids": []
          }
        ],
        "missing_points": [
          "交接确认"
        ],
        "evidence": [
          {
            "phase": "main",
            "segment_id": "main-0001",
            "seq": 1,
            "quote": "会前清单已经核对。"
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
      "demo-equipment",
      "demo-duty",
      "demo-records"
    ]
  }
}
```

**supplementLiveResult · 补录会中更新，供实时打钩**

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

**supplementResult · 补录末检，图二初始覆盖**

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
  },
  "next_minutes_task_id": "task-minutes-02"
}
```

**minutesResult · 未补录会议纪要，复核后刷新图二**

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

**minutesWithSupplement · 有补录会议纪要与修正后的图二覆盖**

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

**minutesFailed · 纪要失败，图二保留旧结果**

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

**mainAllCovered · 主会规则全部达标，自动纪要任务已建立**

```json
{
  "meeting_id": "demo-meeting-03",
  "task_id": "task-main-03",
  "kind": "main_final_review",
  "status": "succeeded",
  "processing_duration_ms": 17300,
  "result": {
    "phase_scope": "main",
    "through_seq": 2,
    "phase_final": true,
    "covered_rule_count": 1,
    "total_rule_count": 1,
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
      }
    ],
    "omitted_rule_ids": []
  },
  "next_minutes_task_id": "task-minutes-03"
}
```

**minutesAutoMain · 未补录，主会全覆盖后自动生成纪要**

```json
{
  "meeting_id": "demo-meeting-03",
  "task_id": "task-minutes-03",
  "kind": "minutes_generate",
  "status": "succeeded",
  "processing_duration_ms": 23100,
  "result": {
    "main_omitted_rule_ids": [],
    "final_sop_coverage": {
      "phase_scope": "final",
      "through_seq": 2,
      "phase_final": true,
      "covered_rule_count": 1,
      "total_rule_count": 1,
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
        }
      ],
      "omitted_rule_ids": []
    },
    "minutes": {
      "title": "DEMO03 航前协作会议纪要",
      "generated_at": "2026-11-24T09:21:24Z",
      "meeting_info": {
        "flight_no": "DEMO03",
        "flight_date": "2026-11-24",
        "departure": "北京首都",
        "arrival": "上海浦东",
        "aircraft_type": "B737-800",
        "crew_leader_name": "示例乘务长",
        "crew_leader_employee_no": "DEMO-001",
        "department": "乘务一部",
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
            }
          ]
        }
      ],
      "supplement_sections": []
    }
  }
}
```


## 迁移、重放和错误处理

- **移除旧 `POST /api/v1/sop/meetings/{meeting_id}/main/end`（Apifox 540860898）。** 它原有的“尾段齐备、封口、创建末检任务”全部转给主会最终批。新版不保留第二种封口命令；不要一边发最终批一边再调用旧接口。新后端不能对未升级的 Demo 使用这套流程。
- 先在独立环境验证双方版本、接收 URL、凭证和证书，再启用回调；按会议固定协议版本，已有旧会话按旧协议走完。验证主会全覆盖、主会漏项跳过、主会漏项补录三条完整路径，以及末批重发和失败投递。现有按 `/main/end` 和常态 GET 轮询编排的 Apifox 场景只适用于旧版本。
- 受理回执未知：只重放同一请求。`401` 检查方向及凭证；`404` 检查 ID；`409` 根据缺序游标或阶段冲突恢复；`413` 未接受的大批拆小重发；`422` 修复非法字段或空阶段。失败的模型任务和已生成但尚未送达的通知是两类不同的故障，见[可靠投递](push-draft.md)。
- 联调验收见[验收清单](acceptance.md)。历史部署命令见 [V0.7 Demo 运维说明](demo-runbook.md)；这些命令不是 V0.8 已部署的证明。
