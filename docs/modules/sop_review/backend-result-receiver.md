# 业务后端需实现的 SOP 结果接收接口（0.8.0 评审版）

**结论：后端只需提供 1 个固定接收 URL；算法主动推送 4 类业务事件。** 四类事件各有独立触发条件和样例，但共用同一请求模型、鉴权、去重、响应、outbox 重试。为四类分别建 URL 会重复这些横切逻辑，也增加联调和路由配置负担。若后端已有统一事件接收器，可以把路径映射到现有设施；算法端仍按本契约发送。

> **重要版本边界：** 这是新契约 0.8.0 的后端评审稿。18117 已于 2026-11-26 切换到 0.8.0，2026-11-27 起把结果推送到业务测试服务；切换前创建的会议仍按旧协议收尾。目标 URL、TLS 证书、端到端延迟预算、回执持久化承诺和接收鉴权密钥需要双方联调确认。算法端只使用按环境固定配置的一个目标 URL，不接受入会/分句请求传入 URL，禁止重定向。

## 后端需提供的一个接收端

| 配置项 | 契约 |
|---|---|
| 方法 / 路径 | `POST /api/v1/sop-provider/task-results`（推荐名，若需纳入后端既有统一接收前缀，在双方评审后约定一个确定路径） |
| 请求格式 | `application/json; charset=utf-8`，契约见 [OpenAPI `TaskResultEvent`](openapi.json) |
| 鉴权 | 为「算法 → 后端」单独签发专用 Bearer。它与「后端 → 算法」的 service bearer 不同，不能在 Apifox/前端/业务日志暴露 |
| 成功响应 | `204 No Content`（或 `2xx`）；只有事件去重记录和业务更新已可靠持久化后才能回 204。重复或已判定更旧的事件推荐回 204；发送端默认仅将 `2xx` 视为确认（避免保序接收端跳号 `409` 被静默确认），若后端显式约定以 `409` 表示幂等重复，需在发送端配置 `SOP_RESULT_SUCCESS_CODES=200,204,409` |
| 重试 | 同一 `event_id`、同一 `event_seq`、同一 `task`，不可将旧事件改写后重发。接收侧先持久化事件和投影更新，再回 204；超时/断连可能造成至少一次投递。遇到不可恢复 4xx 被隔离（`quarantined`）时仅隔离该事件并记告警，不再永久阻塞同会议后续事件 |

算法在终态任务的持久化事务里同时建立 outbox 事件，事务提交后立即唤醒发送器；发送不阻塞 API 收稿或已提交识别结果。网络推送是近实时但不可能承诺物理零延迟。失败的回调重投不重新运行模型。**主会末检（`main.final`，时限 `120` 秒）、补录末检（`supplement.final`，时限 `300` 秒）与纪要（`minutes.final`，时限 `600` 秒）**遇到可重试失败时，算法均先用同一任务在内部重跑一次（期间 `status` 会由 `running` 回到 `queued` 且不推送事件），仍失败才发布 `failed` 终态；若 `main.final` 最终仍以 `failed` 且 `retryable=true` 失败且尚无主会基线，后端重放主会最终批即可触发新 `MAIN_FINAL` 任务自动恢复（无需新增接口）。`processing_duration_ms` 仅计量**最后一次执行尝试（final attempt）**的耗时（毫秒）。最终任务仍可经 `GET /api/v1/sop/tasks/{task_id}` 补查；正常页面不依赖定时轮询。

## 四类业务事件

### 1. 主会末检完成：`event_type=main.final`

- **触发：** 主会最终 ASR 批已按连续游标持久化并封口，主会剩余要点末检完成（或已确认该阶段无待判要点）；不是普通主会中间预检。
- **携带：** `task.kind=main_final_review`，终态 `succeeded` 时含 `result`：快照全部规则、每条规则的 `any/all` 聚合、全部要点状态和原文证据、全部尚未达标规则 ID，以及按规则总数计算的 `coverage_rate`。`failed` 时无 `result`，事件仍为 `main.final`。主会末检时限 `120` 秒、默认保留 `1` 次内部重跑（期间 `status` 暂时由 `running` 回到 `queued`），重跑耗尽后发布 `failed` 终态；若 `retryable=true`，业务后端可按原最终批重放自动恢复；`processing_duration_ms` 计最后一次执行耗时。
- **后端动作：** 首先显示主会最终覆盖和未覆盖规则，用户可决定是否进入补录。若全快照规则都达标，算法在同一阶段任务成功事务内自动创建纪要任务；主会事件含 `next_minutes_task_id`。不要再调用纪要生成接口。

### 2. 补录会中实时刷新：`event_type=supplement.live`

- **触发：** 算法完成一轮补录增量识别后，或补录封口吸收了尚未执行完成的已公开补录排队轮时。不是每收一条分句都推；达到配置批量/时间触发并完成真实任务，或被补录封口吸收（按 OpenAPI 0.8.0 `TaskFailed` 契约推送 `status="failed"`、`error_code="SUPERSEDED_BY_FINAL"`、`retryable=false`）时推送终态事件。
- **携带：** `task.kind=supplement_review`，结果是当前补录阶段的累计快照，保留主会证据归属并新增补录已命中的证据；覆盖率字段**省略**，不表示 0。错误终态保留事件类型但没有 `result`。
- **后端动作：** 只刷新补录页面中主会原未达标规则的勾选、要点和证据。已在主会达标的 `any` 规则中残留未覆盖要点不成为补录候选；主会与补录采用分阶段传入的 ASR，算法不向补录判定调用发送主会全文。

### 3. 补录末检完成：`event_type=supplement.final`

- **触发：** 补录 `is_final=true` 封口，所有补录文本末检完成。
- **携带：** 全规则累计覆盖、全部要点、遗漏和按全快照规则数计算的最终补录阶段覆盖率；即使游标与最后一次 `supplement.live` 相同，`phase_final=true` 的末检仍是独立终态事件。`failed` 终态也发送，保留已知阶段语义（补录末检遇可重试失败会先内部重跑一次，`status` 暂时由 `running` 回到 `queued`）。
- **后端动作：** 更新补录末检总览和遗漏。末检成功后算法**自动启动整场协作纪要与终审**，即使仍有未覆盖的规则也会启动；不需后端再调用 `minutes/generate`。成功的补录终态包含 `next_minutes_task_id`。

### 4. 整场终审与纪要完成：`event_type=minutes.final`

- **何时推送：** 整场纪要任务进入成功或失败终态时才推，不是在排队时推。该任务有三种发起方式：主会末检全覆盖时自动发起；主会有遗漏但用户明确跳过补录时由后端请求生成；补录封口末检成功后自动发起。
- **携带：** 终态 `minutes_generate`。成功时同一结果同时带完整结构化 `minutes` 与整场 `final_sop_coverage`（可不同于阶段末检，因为会对完整阶段文本再审查），最终覆盖率按快照规则数计算；失败只含标准错误，不含虚构或部分正式结果。
- **后端动作：** 成功后以纪要任务终态原子刷新 AI 纪要页覆盖率、规则细节、主会正文、真实补录内容和最终遗漏。失败显示生成失败，保留此前有效展示；可补查，算法推送失败前已内部重跑过（期间状态可能由 `running` 回到 `queued`），不用推送服务重调模型。

### 纪要块（`MinutesBlock`）与证据（`evidence.quote`）说明

- **`evidence.quote`**：由程序按 `(phase, seq)` 从锁定原文确定性回绑：长度不超过 260 字且非跨议题共享段时返回**完整已呈现 VAD 分句原文**，超过 260 字或跨议题共享段时返回包含锚点的精准自然句/句窗摘录（最长 260 字）。对于 `qa` 块和纯 `turns` 的 `case` 块，块级 `evidence` 等于各轮 `turn.evidence` 的有序并集。
- **`qa` 轮次（`turns`）**：支持多轮 `Q -> A -> Q -> A...`，末尾的 `role="question"` 可表示乘务长总结或要求收口；`source_mode="dialogue"` 下单条 `[Q]` 表示会上提问但未作答的真实问题（不编造回答）。
- **`case` 轮次（`turns`）**：使用双轮 `turns` 时，`question` 描述事件背景、`answer` 描述防控或处置要求；仅简短提及而未展开讲述的案例，使用单条 `question` 轮次或 `text` 明确写明“未展开讲述”。

<details><summary>纪要块扩展样例：多轮 QA（Q → A → Q 收口）与双轮 Case（合成非 PII 数据）</summary>

```json
[
  {
    "kind": "qa",
    "title": "应急灭火瓶复核与要求收口",
    "source_mode": "dialogue",
    "turns": [
      {
        "role": "question",
        "text": "请确认客舱前部手提式灭火瓶的存放位置和检查要点。",
        "evidence": [
          {
            "phase": "main",
            "segment_id": "demo-seg-010",
            "seq": 10,
            "quote": "请大家再确认一下客舱前部手提式灭火瓶的存放位置和检查要点。"
          }
        ]
      },
      {
        "role": "answer",
        "text": "一号位确认前服务间右侧存放具，压力指针在绿区、铅封完好。",
        "evidence": [
          {
            "phase": "main",
            "segment_id": "demo-seg-011",
            "seq": 11,
            "quote": "前服务间右侧有一个，压力指针在绿区，铅封也确认完好。"
          }
        ]
      },
      {
        "role": "question",
        "text": "登机后各号位再次核对本区域灭火瓶铅封及防烟面罩位置，做好应急处置准备。",
        "evidence": [
          {
            "phase": "main",
            "segment_id": "demo-seg-012",
            "seq": 12,
            "quote": "好，登机后各号位再把本区域灭火瓶铅封和防烟面罩位置核对一遍，做好准备。"
          }
        ]
      }
    ],
    "evidence": [
      {
        "phase": "main",
        "segment_id": "demo-seg-010",
        "seq": 10,
        "quote": "请大家再确认一下客舱前部手提式灭火瓶的存放位置和检查要点。"
      },
      {
        "phase": "main",
        "segment_id": "demo-seg-011",
        "seq": 11,
        "quote": "前服务间右侧有一个，压力指针在绿区，铅封也确认完好。"
      },
      {
        "phase": "main",
        "segment_id": "demo-seg-012",
        "seq": 12,
        "quote": "好，登机后各号位再把本区域灭火瓶铅封和防烟面罩位置核对一遍，做好准备。"
      }
    ]
  },
  {
    "kind": "case",
    "title": "便携式电子设备冒烟处置案例",
    "turns": [
      {
        "role": "question",
        "text": "巡航阶段曾发生旅客便携式电子设备在座椅夹缝内受压冒烟事件，乘务组控制火情后航班安全落地。",
        "evidence": [
          {
            "phase": "main",
            "segment_id": "demo-seg-013",
            "seq": 13,
            "quote": "结合近期一例案例，巡航时旅客设备掉进座椅夹缝受压冒烟，机组及时控制后安全落地。"
          }
        ]
      },
      {
        "role": "answer",
        "text": "发现设备冒烟立即启动三人灭火小组并切断电源、隔离降温，同时提醒旅客勿擅自移动卡滞座椅。",
        "evidence": [
          {
            "phase": "main",
            "segment_id": "demo-seg-014",
            "seq": 14,
            "quote": "遇到这种情况要立刻启动三人灭火小组，隔离降温并提醒旅客不要自己调座椅。"
          }
        ]
      }
    ],
    "evidence": [
      {
        "phase": "main",
        "segment_id": "demo-seg-013",
        "seq": 13,
        "quote": "结合近期一例案例，巡航时旅客设备掉进座椅夹缝受压冒烟，机组及时控制后安全落地。"
      },
      {
        "phase": "main",
        "segment_id": "demo-seg-014",
        "seq": 14,
        "quote": "遇到这种情况要立刻启动三人灭火小组，隔离降温并提醒旅客不要自己调座椅。"
      }
    ]
  }
]
```

</details>

## 通用 JSON 请求示例

下列四类成功通知以及失败示例均使用**一个** `POST` 接收 URL 和专用 Bearer。`event_type` 是路由信号；`event_id` 是投递幂等键；`event_seq` 是算法同一 meeting 的发布序号，和 ASR 分句 `seq/through_seq` 是两个不同游标；`task` 是与任务 GET 终态逐字段一致的对象。

<details><summary>主会末检成功 · main.final</summary>

```json
{
  "schema_version": "1",
  "event_id": "evt-demo-meeting-01-1",
  "event_seq": 1,
  "task": {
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
  },
  "event_type": "main.final"
}
```

</details>

<details><summary>补录实时成功（不含覆盖率） · supplement.live</summary>

```json
{
  "schema_version": "1",
  "event_id": "evt-demo-meeting-02-2",
  "event_seq": 2,
  "task": {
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
  },
  "event_type": "supplement.live"
}
```

</details>

<details><summary>补录末检成功 · supplement.final</summary>

```json
{
  "schema_version": "1",
  "event_id": "evt-demo-meeting-02-3",
  "event_seq": 3,
  "task": {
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
  },
  "event_type": "supplement.final"
}
```

</details>

<details><summary>纪要与终审成功 · minutes.final</summary>

```json
{
  "schema_version": "1",
  "event_id": "evt-demo-meeting-02-4",
  "event_seq": 4,
  "task": {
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
  },
  "event_type": "minutes.final"
}
```

</details>

<details><summary>补录末检失败（无 result，仍可路由） · supplement.final</summary>

```json
{
  "schema_version": "1",
  "event_type": "supplement.final",
  "event_id": "evt-supplementFinalFailed",
  "event_seq": 14,
  "task": {
    "meeting_id": "demo-meeting-01",
    "task_id": "task-supplementFinalFailed",
    "kind": "supplement_review",
    "status": "failed",
    "processing_duration_ms": 45000,
    "error_code": "MODEL_TIMEOUT",
    "retryable": true
  }
}
```

</details>

## 接收侧去重、乱序和页面优先级

1. 用 `(meeting_id,event_id)` 唯一约束持久化外层事件。若唯一键冲突且 body hash 相同，作为已处理重放回 `204`；同 ID 不同内容应告警并拒绝，不可悄悄覆盖。
2. 校验 `event_type` 与 `task.kind`、`task.status`、成功时的 `phase_scope/phase_final` 一致。失败没有 `result`，必须依赖 envelope 的 `event_type` 分流，不能用 `task.kind=supplement_review` 猜实时或末检。
3. 乱序到达不以到达时间判新旧。按 `(meeting_id,event_seq)` 保存；同一阶段中低 `through_seq` 不得覆盖高游标，补录末检优先于相同游标实时快照，纪要 `minutes.final` 的整场终审优先级最高。较早的主会/补录事件可以进入审计历史，但不能使最终页面回退。
4. 任务处理状态、当前覆盖投影、纪要正文和去重事件记录应在后端一个本地事务中更新后再返回 204。收到失败任务事件只更新任务状态和错误显示；不可清空最近一次已成功的覆盖或纪要。
5. 投递失败：超时、连接断开、408、429、5xx 以相同内容回退重试；400/401/403 持久告警和隔离，修复后可重放。后端返回 204 前必须保证已持久化。双方联调确认最大重试期、告警渠道、事件保留期、人工重放方式及负载上限（完整逐点结果和纪要会使 payload 较大）。

## 三条必验流程及后端确认项

- **主会全覆盖：** 主会末批 → `main.final` → 自动纪要 → `minutes.final`；后端不得再触发纪要，也不应出现补录推送。
- **主会未全覆盖且跳过：** `main.final` → 后端根据用户选择 POST `{ "supplement_used": false }` → `minutes.final`；同一命令重试不得建重复纪要。
- **主会未全覆盖且补录：** 反复收到零到多条 `supplement.live` → 最终批封口 → `supplement.final` → 自动纪要 → `minutes.final`；只允许基于主会漏项及其缺失要点刷新。
- 测试重复投递、乱序、失败/超时、接收端临时停机及恢复、写库失败不回 204、鉴权失败、失败结果不覆盖旧成功、最终纪要先到导致后到阶段结果不能回退。

**待后端评审确认：** 接收 URL、TLS/网络、专用 Bearer 发放与轮换、`event_id` 唯一键范围、投影事务、204 持久化承诺、event_seq 缺口处理、HTTP 负载上限、重试保留及告警责任。算法推送只在该协议双方确认后开放。
