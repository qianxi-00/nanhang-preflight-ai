# 静态 SOP 后端 HTTP 接口契约（联调评审稿）

**状态：待业务与后端共同评审，尚未实现，不是现有 Demo 的 OpenAPI。** 业务后端负责本场适用规则、会议状态、ASR 确认、页面展示和归档；算法冻结规则、持久化 VAD 分段、异步审查并输出有证据的分阶段结果。审查策略见[三阶段方案](design.md)。

## 1. 对接总览

统一前缀 `/api/v1/sop`。HTTPS、UTF-8 JSON、`Authorization: Bearer <服务令牌>`；只允许后端服务访问，不向 H5 下发凭证。`X-Request-ID` 仅用于诊断，不是幂等键；响应回传该 ID 或服务生成的 ID。API 时间戳使用 UTC RFC 3339；段时间是该阶段相对音频起点的毫秒。算法不接音频、ASR 中间状态、说话人档案或无关个人信息。

| 方法及路径（省略前缀） | 何时调用 | 成功与执行方式 |
|---|---|---|
| `POST /sessions` | H5 首次实际「一键进会」时，一次性提供本场规则 | `201` 或同请求幂等 `200`；同步校验并冻结快照，不调模型 |
| `PUT /sessions/{id}/transcripts/{phase}/batches/{batch_id}` | 主会或补录交付已确认的 VAD 分段批次 | `200`；同步事务落库并回执，审查另行异步调度 |
| `PUT /sessions/{id}/transcripts/{phase}/revisions/{revision_id}` | 纠错、删除、重切等非追加修订（非日常路径） | `200`；校验基线后重建该阶段工作稿 |
| `POST /sessions/{id}/events` | 开始补录、选择终审输入并关闭整场 | `202` 表示受理，审查异步 |
| `GET /sessions/{id}/results?after_version=0&limit=20` | 查询收稿游标、现场结果和正式结果 | `200`，同步分页 |
| `GET /tasks/{id}` | 查询等待、运行、成功或失败原因 | `200`，同步 |
| `POST /tasks/{id}/retry` | 可恢复故障处理后重排仍有效的原任务 | `202`，不更换快照或输入范围 |

收稿回执不等待模型。算法只有在数据库事务提交成功后才返回 `2xx`；后端应把网络超时、连接断开或 `502/503` 看作“回执未知”，使用同一 `batch_id` 和同一内容摘要重传。应用层语义是**至少一次投递、服务端幂等去重**，不是重新实现 TCP。

## 2. 建会与规则快照

`POST /sessions` 接收业务会议稳定 ID `meeting_id` 及本场实际适用的 `rules[]`。后端参考[静态规则导出](../../静态SOP.json)筛选规则，但不把整个后台规则库或原型页面交给算法。每条规则必须满足：`ruleType=base`、`enabled=true`、`id` 在本场唯一、`name` 非空、`coverageMode` 为 `all|any`、`recognitionPoints` 至少一项且点名在本规则内唯一。字段名与静态导出一致：`schemaVersion`、`sopStage`、`itemCategory`、`slot`、`riskLevel`、`recognitionPrompt`、`source` 可选。

```json
{
  "meeting_id": "demo-001",
  "rules": [{
    "id": "demo-check", "name": "签到与异常报告", "schemaVersion": "sop-v3",
    "ruleType": "base", "enabled": true, "coverageMode": "all",
    "recognitionPoints": [
      {"name": "签到", "description": "确认已完成签到"},
      {"name": "异常报告", "description": "说明发现异常后应向乘务长报告"}
    ],
    "recognitionPrompt": "识别签到和异常报告是否均有明确确认。"
  }]
}
```

回执：

```json
{"session_id":"s1","snapshot_id":"sha256:abc","rule_count":1,"state":"main"}
```

算法按规则对象键无序、规则和要点列表有序的规范化内容计算 `snapshot_id`，冻结规则正文及顺序为 `R0`。同一 `meeting_id` 和同一快照重试返回原会话；内容不同返回 `409 SNAPSHOT_CONFLICT`。后续请求不重复传规则，也不传待审规则 ID 清单；会中只传转写和生命周期事件。首次建会失败时，后端保留候选规则和待送批次，使用原请求重试。

## 3. 统一批次收稿接口

### 3.1 批次请求

`phase` 只允许 `main` 或 `supplement`。主会建会成功后即可收稿；补录必须先收到 `supplement_start`。主会和补录的 `seq` 都从 1 开始，`batch_id` 在同一会话和阶段内唯一。普通路径只传**增量段**，不重复累计前缀；一批可以有 1～20 段，后端可按 10 段发送，算法不要求每批都触发模型。

```http
PUT /api/v1/sop/sessions/s1/transcripts/main/batches/main-b0001
Authorization: Bearer <服务令牌>
Content-Type: application/json

{
  "first_seq": 1,
  "last_seq": 2,
  "is_final": false,
  "content_sha256": "sha256:request-body-without-digest",
  "segments": [
    {"phase":"main","seq":1,"segment_id":"m01","start_ms":0,"end_ms":2500,"text":"本组签到已完成。"},
    {"phase":"main","seq":2,"segment_id":"m02","start_ms":2500,"end_ms":6200,"text":"出现异常请报告乘务长。"}
  ]
}
```

服务端校验：`first_seq=last_seq=0` 仅可用于空阶段最终批；非空批次段内 `seq` 必须连续且首尾与外层一致；段的 `segment_id` 非空且在本阶段唯一；`text` 非空白；`start_ms/end_ms` 非负且末时不早于起时。算法按 `seq` 排序，不按音频时间重排，也不要求段间无重叠。`received_at` 由算法生成，不能由音频 `end_ms` 代替网络到达时间。

### 3.2 最终批与回执

`is_final=true` 表示该阶段不再有任何新 VAD 段，当前 `last_seq` 成为不可追加的阶段末序号。算法停止该阶段的普通会中调度，排队主会末检或补录收口；后端仍须轮询任务和结果。最终批不能跳过缺失序号；丢失时只重传原批次，不能换一个新 `batch_id` 硬推进。

成功回执示例：

```json
{
  "ack":"accepted", "session_id":"s1", "phase":"main", "batch_id":"main-b0001",
  "ingest_revision":1,
  "received":{"first_seq":1,"last_seq":2,"count":2},
  "through_seq":2, "next_expected_seq":3, "is_final":false,
  "phase_state":"main", "review":{"scheduled":false,"task_id":null},
  "received_at":"2026-11-23T02:10:01Z"
}
```

算法为每个已接受批次分配单调的 `ingest_revision`；它只表示收稿版本，不表示模型已审到哪里。`through_seq` 是连续已持久化段的末序号，`next_expected_seq` 是下一段应从哪里开始。最终批回执的 `phase_state` 为 `main_closing` 或 `supplement_closing`，并可带 `review.scheduled=true/task_id`。

同一批次因回执丢失而原样重传时，返回 `200` 和首次回执的等价内容，`ack` 为 `duplicate`，不重复写段、不新增模型任务。批次摘要异文返回 `409 BATCH_ID_CONFLICT`。新批次 `first_seq` 大于 `next_expected_seq` 返回 `409 SEGMENT_GAP`；小于游标但不是精确重放返回 `409 SEGMENT_OVERLAP`。冲突体必须附当前 `{ingest_revision,through_seq,next_expected_seq}`，让后端先补缺段或确认是否重传了错误批次。

空阶段封口请求可以是：

```json
{"first_seq":0,"last_seq":0,"is_final":true,"content_sha256":"sha256:empty","segments":[]}
```

### 3.3 修订路径

前文纠错、删除、重切或 ASR 重分段不能伪装成追加批次。使用 `PUT /sessions/{id}/transcripts/{phase}/revisions/{revision_id}`，请求携带 `base_ingest_revision`、完整阶段段列表、`is_final` 和内容摘要；服务端以事务替换阶段工作稿并生成新的 `ingest_revision`，之后重新计算可继承证据和会中任务代次。该路径只在 `close` 前可用；正文一旦变化，首版保守地从阶段基线重算。`revision_id` 同内容重试幂等，异文返回 `409 REVISION_ID_CONFLICT`。

### 3.4 重试规则

- `200/201`：已持久化；后端推进自己的发送游标。
- 网络超时、连接断开、`502/503`：保留原 JSON，按退避重试同一 `batch_id`；不能用新批次号代替未知结果。
- `409 SEGMENT_GAP`：按返回的 `next_expected_seq` 找到缺段后再发；不暂存无法拼成连续稿的尾批。
- `409 PHASE_FINALIZED`：阶段已由最终批封口，只能走修订路径或人工处置。
- `413`：整批拒收、不截断、不入库；后端缩小批次后使用新的 `batch_id`。
- `422`：字段、时间范围、摘要或段内连续性非法，修正后再发；原批次不得被异文复用。

## 4. 阶段事件与生命周期

事件端点：`POST /api/v1/sop/sessions/{id}/events`。`event_id` 是事件幂等键；同 ID 同内容重放返回首次回执，异文返回 `409 EVENT_CONFLICT`。

| `kind` | 附加字段 | 受理条件与效果 |
|---|---|---|
| `supplement_start` | 无 | 主会 `main_result` 已成功发布且仍有遗漏；进入 `supplement`，每场一次 |
| `close` | `main_ingest_revision`、`supplement_ingest_revision`（无补录为 `null`） | 主会或补录均已由最终批封口并完成现场收口；锁定指定完整稿，入队 `final_audit` |

补录开始示例：

```json
{"event_id":"sup-start-1","kind":"supplement_start"}
```

整场关闭示例：

```json
{"event_id":"close-1","kind":"close","main_ingest_revision":4,"supplement_ingest_revision":2}
```

事件回执为 `202`：

```json
{"event_id":"close-1","state":"closing","task_id":"t-final-1"}
```

`close` 受理后拒收普通批次和修订。迟到的模型结果由任务代次检查挡住，不得写回已锁定的正式输入；不可取消的在途调用仍需有界超时。未收到最终批、模型失败或证据不足不能当作“零遗漏”或“全部遗漏”。

## 5. 结果、任务和错误

`GET /sessions/{id}/results` 的 `after_version` 默认 0，`limit` 范围 1～50（默认 20）。响应至少包含：

| 字段 | 含义 |
|---|---|
| `session_id/meeting_id/snapshot_id/state` | 会话、业务会议、规则快照和生命周期状态 |
| `latest_received.main/supplement` | `{ingest_revision,through_seq,next_expected_seq,is_final}`；只代表已收稿 |
| `latest_reviewed.main/supplement` | `{ingest_revision,through_seq,task_id}`；只代表模型已成功审查的输入 |
| `tasks` | 活跃任务和最新失败任务：`task_id/kind/status/retryable/error_code` |
| `versions` | `version > after_version` 的发布结果，按版本升序分页 |
| `next_after_version/has_more` | 断点续取游标；空页保留请求游标 |

发布版本含 `version`、`kind`（`main_result/supplement_update/supplement_end/final_audit`）、`formal`、`task_id`、`published_at` 和 `input.main_ingest_revision/input.supplement_ingest_revision`。会中结果 `formal=false`；只有 `final_audit` 且 `formal=true` 才能归档。规则、要点、`omissions`、`changed_rule_ids` 和证据仍按[三阶段方案](design.md)返回全量快照；证据定位包含 `phase/ingest_revision/segment_id/seq/start_ms/end_ms/quote`。

`GET /tasks/{id}` 返回 `task_id/session_id/kind/status/input/created_at/started_at/finished_at/wait_reason/error_code/retryable/attempts`。状态包括 `waiting_input`、`queued`、`running`、`succeeded`、`failed`、`superseded`。可恢复失败使用 `POST /tasks/{id}/retry`，请求 `{"request_id":"retry-1"}`，同请求重放返回原 `202`；重试不更换规则快照、收稿版本或审查范围。

统一错误体：

```json
{"code":"SEGMENT_GAP","message":"批次起始序号晚于下一期待序号","request_id":"rq-17","current":{"ingest_revision":3,"through_seq":20,"next_expected_seq":21}}
```

`401` 凭证无效，`404` 资源不存在，`409` 状态/版本/幂等/游标冲突，`413` 载荷超限，`422` 字段非法，`502/503` 上游或服务暂不可用。错误、诊断日志和指标不记录真实转写原文、说话人信息或模型明文。

终审成功后，算法释放运行态租约并将会话、规则快照、全部 VAD 段、收稿回执、审查版本和正式结果保留在数据库；本期不删除。后续 30/60 天清理需单独确定权限、审计和保留策略，不属于本契约。

## 6. 调度配置与联调确认

批次发送频率和模型审查频率是两个参数：后端可以每 10 段发送，算法可以每 10 或每 20 个新段触发一次审查；收稿不等于调用模型。下一阶段实现应在 `src/preflight_ai/platform/config.py` 增加并校验以下配置，本轮仅把它们作为接口契约：

| 配置 | 建议默认值 | 作用 |
|---|---:|---|
| `transcript_batch_max_segments` | `20` | 单个 HTTP 批次段数硬上限 |
| `review_trigger_segments` | `10` | 自上次成功审查后累计的新段数阈值；改成 20 即每 20 段触发 |
| `review_flush_seconds` | `20` | 有新稿但未达段数阈值时的最大等待时间；不是十分钟固定预检或结果 SLA |
| `review_max_inflight` | `1` | 每场同时运行的现场审查数 |
| `review_max_pending` | `1` | 每场最多保留一个待启动候选 |

现有 `model_timeout_seconds`、`worker_concurrency` 继续适用；`precheck_seconds=600` 只属于现有 Demo/旧方案，不是新协议的固定触发条件。联调需确认真实到稿时间戳、稳定 `segment_id`、修订率、批量上限、数据库保留期限和授权端点；样例文件没有这些信息，不能从音频时间推断。

## 附录：现有 Demo

从 `dev` 执行 `uv sync --locked`，按[环境模板](../../../.env.example)配置私有 `.env`。API 和 worker 使用同一 `DATABASE_URL`：

```powershell
uv run uvicorn preflight_ai.app.api:create_app --factory --host 127.0.0.1 --port 8000
uv run python -m preflight_ai.app.worker
```

Demo 默认 SQLite；`SERVICE_TOKEN` 配服务凭证，真实模型仅使用获准的 `MODEL_BASE_URL`、`MODEL_NAME` 和按需 `MODEL_API_KEY`。原 `/docs`、`/openapi.json` 使用 `POST /sessions/{id}/segments`、`final_seq` 及不带批次回执的 `close`；它不等同于本稿的批次端点、规则递减、重算、终审和保留策略。[合成数据](../../../evals/sop_review/example.json)和[回放基线](acceptance.md)只属于现有 Demo。
