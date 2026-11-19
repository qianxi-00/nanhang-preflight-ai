# 静态 SOP HTTP 联调手册

## 启动与认证

在仓库根目录、`dev` 分支运行 `uv sync --locked`。开发机可用 `Copy-Item .env.example .env` 初始化私有配置，填写 `SERVICE_TOKEN`。模型使用获准的 Chat Completions 兼容端点：`MODEL_BASE_URL` 含 API 前缀、不含 `/chat/completions`，另设 `MODEL_NAME` 和按需设置的 `MODEL_API_KEY`。需要支持 JSON 对象响应。凭证不入 Git。**没有模型时可运行协议测试，不能生成真实语义结果。**

分别在两个终端启动（先 API，再 worker）：

```powershell
uv run uvicorn preflight_ai.app.api:create_app --factory --host 127.0.0.1 --port 8000
uv run python -m preflight_ai.app.worker
```

API 与 worker 须使用同一个 `DATABASE_URL`、同一工作目录。默认 SQLite 为本机联调；PostgreSQL 连接格式为 `postgresql+psycopg://<user>:<password>@<host>:5432/<database>`，首建时自动建表，也可使用 `migrations/001_sop_session.sql`。首版建表不负责迁移已有不兼容结构。真实网络部署在受控网络和 HTTPS 网关后，业务侧只用服务账号调用，不将令牌下发给 H5。OpenAPI：`/openapi.json`；交互说明：`/docs`。

统一前缀 `/api/v1/sop`，业务请求头 `Authorization: Bearer <SERVICE_TOKEN>`，JSON 编码 UTF-8。所有时间范围是相对于**各自录音阶段**的毫秒；`seq` 每阶段从 1 起连续递增。会议计时从创建算法会话时开始，后端需在入会时调用而非会末补建。

| 方法及路径 | 请求 | 响应与语义 |
|---|---|---|
| `POST /sessions` | `meeting_id`、`rules[]`。规则格式见原始 JSON，只收启用 `base`，要求非空规则、非空且不重复的要点名 | 201：`session_id,snapshot_id,rule_count`；同一会议同一快照幂等，不同内容 409 |
| `POST /sessions/{id}/segments` | `segments[]`，每段 `phase,seq,segment_id,start_ms,end_ms,text`；仅发已确认文本，段 ID 场内唯一 | 200：`through` 连续已收位置、`next_expected` 下一所需段；允许批内乱序、重传，同 ID/序号不同内容 409。成功接收不等于已审 |
| `POST /sessions/{id}/events` | `event_id,kind`，阶段结束可附 `final_seq`；尾段确认必须附最终段号，空阶段为 0 | 202：`state,task_id`；补录开始无模型任务，ID 为 null。相同事件 ID 重传返回原回执，不以此获取当前状态 |
| `GET /sessions/{id}/results?after_version=N` | 默认 N=0；补录建议先按 1～2 秒轮询 | 200：`meeting_id,snapshot_id,state,through,tasks,versions`。每个新版本包含全规则快照与 `changed_rule_ids`，支持断线补取。空 `versions` 表示没有新结果，不是无遗漏 |
| `GET /tasks/{task_id}` | 由事件回执或结果查询取得 ID | 返回 `kind,phase,end,status,attempts` 等；`end=null` 表示等待结束边界 |
| `POST /tasks/{task_id}/retry` | 不传新文本，不换快照 | 202：只重试失败任务，其他状态 409。原范围和全部尝试仍可查 |

**结束事件协议：** 点击主会结束即发 `main_end`，ASR 尾部确认后发 `main_tail` 和 `final_seq`；若两者已经同时就绪，可只发带 `final_seq` 的 `main_end`。补录对应 `supplement_end/supplement_tail`。`supplement_start` 只接受已发布主会结果且确有漏项的会议。首版每场支持一次补录；以 `close` 明确不补录或补录已全部结束。幂等重试复用原 `event_id`，不同事件选不同 ID。

## 一场会议的完整样例

可机读的[合成样例](../../../evals/sop_review/example.json)含完整规则、两段转写及预期遗漏。以下按请求顺序说明，不需要真实录音。

1. `POST /sessions`，取样例中的 `meeting_id,rules`。用响应 `session_id` 代入下列 `{id}`；后续不能更换指标。
2. `POST /sessions/{id}/segments`，请求 `{"segments":[{"phase":"main","seq":1,"segment_id":"m01","start_ms":0,"end_ms":2500,"text":"本组签到已完成。"}]}`。返回 `through.main=1`。
3. `POST /sessions/{id}/events`，请求 `{"event_id":"end-main","kind":"main_end","final_seq":1}`。轮询 results，**等 `main_result` 成功**：`version=1, formal=false, omissions=["demo-check"]`，签到命中引用 `m01`，报告未命中且无引文。此前应显示处理中。
4. 发 `{"event_id":"start-sup","kind":"supplement_start"}`。将样例 `supplement` 数组以 `segments` 字段提交，发言是“出现异常请报告乘务长。”。增量发布后取 `after_version=1`，应见 `supplement_update`、`changed_rule_ids=["demo-check"]`、`omissions=[]`；签到的原话来自主会，报告的原话来自补录。
5. 发 `{"event_id":"end-sup","kind":"supplement_end","final_seq":1}`，等 `supplement_ready`。现场更新可以立即使用，但 `formal=false`。若模型正忙，尾段纳入现场收口成功后再进入下一步。
6. 发 `{"event_id":"close","kind":"close"}`。轮询直到返回 `kind=final_audit,formal=true`。此样例若完整经历一次增量更新，终审为版本 4；不要硬编码 4，前序增量次数可变。业务后端在同一事务中按 `(meeting_id,snapshot_id,version)` 幂等保存结果头及全部 `rules`，提交成功后再记录消费版本。算法不会直接改业务表；下面是终审规则中证据字段的节选：

```json
{"phase":"supplement","seq":1,"quote":"出现异常请报告乘务长。","segment_id":"s01","start_ms":0,"end_ms":3000}
```

**结果字段：** `version,kind,formal,task_id,elapsed_ms,through,omissions,changed_rule_ids,rules[]`；`elapsed_ms` 是该轮尝试耗时，不是从用户点击起算的端到端指标。规则返回 `rule_id,name,covered,origin,missing,points[]`。`origin` 为 `main`、`supplement` 或 null；`missing` 是未命中的要点，即便 `any` 规则整体已覆盖也可非空。要点有 `name,hit,reason,confidence,evidence[]`。终审另含 `stage_history`；有分歧时附 `reconciliation`。无引文的未覆盖要点结合版本 `through` 解释，不伪造缺失证据。只有整条 `covered=false` 才进入 `omissions`。

**异常和恢复：** 401 凭证错误、503 服务凭证未配置、404 资源不存在、409 状态或幂等冲突、422 输入不合法。HTTP 成功只表示接收/查询成功；模型失败查 `attempts[].error`。临时失败最多尝试 3 次，按 2、4 秒间隔再试；未配置模型以及网关 400/413 直接显式失败。保存旧结果，按原任务人工重试。预检失败会阻塞主会会末任务，先重试失败的前序任务。查询 `through` 不是识别进度；已审进度看结果版本里的 `through`。
