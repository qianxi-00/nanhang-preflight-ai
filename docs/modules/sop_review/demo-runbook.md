# 18117 后端联调与运维

## 对接地址与协议

后端使用 `https://192.168.16.69:18117`。新会议走 V0.8，普通批收稿，最后一批 `is_final=true` 封口；主会全覆盖或补录末检成功后自动生成纪要，主会存在遗漏且用户选择跳过补录时才人工触发。业务后端接收结果回调，按 `event_id` 持久去重。`GET /api/v1/sop/tasks/{task_id}` 用于结果核对。[接口说明](api.md) · [OpenAPI](openapi.json) · [后端接收接口](backend-result-receiver.md)

- 后端联调期间，更新代码、重建镜像或重启容器时，继续使用 `/data/caoke/.nanhang-sop-v07/api.env` 中现有的 `SERVICE_TOKEN`。令牌轮换由维护者另行安排。
- HTTPS 使用原有测试 CA（服务器 `/data/caoke/.nanhang-sop-v07/tls/ca.crt`）。上行 SOP、上行问答、下行结果接收器分别使用各自的 Bearer。当前下行固定地址为 `https://192.168.16.69:18129/api/v1/sop-provider/task-results`，接收方是持久化模拟件。对接业务接收服务时，在受限发送器配置中替换地址、出站令牌与必要的 CA，再重新创建 sender，并以受理后持久化返回的 `204` 核验。
- 切换前已创建的 V0.7 会议仍按原协议完成，任务 ID 继续查询。新会议的 `main/end` 返回 `404`。历史协议可用 `git show 664ca25:docs/modules/sop_review/openapi.json` 查阅。
- 18117 同时挂载问答。`GET /healthz` 验证 API 和数据库连接。问答可用性还取决于业务快照、索引、解析器和问答 Worker。[问答运行说明](../qa/runbook.md) · [此次联调逐项实测](../../ai-work/tasks/18117-cutover-review.md)

## 服务器维护

服务器工作副本为 `/data/caoke/nanhang-preflight-ai`。Compose 项目名沿用 `nanhang-sop-v07`，同库保存历史任务、原转写、问答数据和 V0.8 结果投递记录。主入口切换使用 `agent/sop-primary-18117`。以下命令采用切换时记录的镜像和受限环境文件。

```bash
cd /data/caoke/nanhang-preflight-ai
runtime=/data/caoke/.nanhang-sop-v07
. "$runtime/primary-overlay.env"
compose=(docker compose --env-file "$runtime/deploy.env" -f compose.v07.yaml -f compose.pgvector.yaml -f compose.qa.yaml -f compose.primary.yaml)
git status --short --branch
"${compose[@]}" config --quiet
"${compose[@]}" ps -a
curl --noproxy '*' --cacert "$runtime/tls/ca.crt" --fail https://192.168.16.69:18117/healthz
```

需要按现有镜像重新创建服务时，先检查在途会议及待投递事件，再执行 `"${compose[@]}" up -d --no-deps --no-build --force-recreate api worker sender`。API 使用 `preflight_ai.app.sop_primary:create_app`；默认的 V0.7 API 入口仅适用于旧实例。更新镜像时先核对 Git 提交、构建并验证对应标签，再更新 `primary-overlay.env` 的镜像引用。数据库持久卷是 `nanhang-sop-v07_pgvector_data`。

回退时先停止创建新会议，并结清 V0.8 在途任务和未确认事件，或另行保留同库的 V0.8 处理路径。旧程序无法承担新会议的封口与主动投递。回退基线为 `664ca25`，切换前镜像标签为 `nanhang-sop-v07:before-18117-v08`。保留原数据库和 outbox。切换时保存的备份及验证方式见[切换记录](../../ai-work/tasks/18117-cutover-review.md)。

## 模型与复验

服务器 SOP Worker 使用 DeepSeek 官方 `deepseek-flash`，通过 `https://api.deepseek.com/v1` 调用。每次调用输入预算 500,000、输出上限 64,000，另有单任务截止时间与调用次数限制。受限模型环境位于 `/data/caoke/.nanhang-sop-v07/model.env`。可以用 `"${compose[@]}" exec -T worker python -m preflight_ai.app.v07_worker --probe-model` 检查结构化响应能力。

用带 TLS 和地址校验的客户端逐项验证入会、分句收稿与重放、人工跳过补录、任务查询及业务侧回调。真实原转写回放使用已有授权样本和[回放客户端](../../../evals/sop_review/v08_replay.py)，只将凭证和原件放在受限运行环境。[验收表](acceptance.md) · [双环境联调记录](../../ai-work/tasks/sop-v08-runtime.md)

本地回归运行 `uv sync --locked`、`uv run --locked pytest -q`。通过 `SOP_V07_TEST_POSTGRES` 提供允许创建临时 schema 的测试连接后，单独运行 `uv run --locked pytest -q tests/test_sop_v07_postgres.py tests/test_sop_v08_postgres.py`，覆盖工作进程接管及并发发送器的事件重投。

## 独立候选实例

`18128` 是保留的 V0.8 候选入口，使用独立入站凭证和 `nanhang_sop_v08_candidate` 库。`18129` 是两套联调共享的模拟业务接收器。候选工作副本 `/data/caoke/nanhang-sop-v08-candidate` 使用独立 [Compose 配置](../../../compose.v08.yaml)。接收器持久化后返回 `204`。处理接收地址或凭证故障后，可以在对应 sender 容器运行 `python -m preflight_ai.app.v08_sender --replay EVENT_ID`，重投已隔离的事件。

候选 receiver 与本地隔离 receiver 都校验已发布的 `TaskResultEvent` schema 和每会议连续 `event_seq`。缺字段或类型错误返回 `400`，跳号或冲突返回 `409`，已持久化的相同事件重放仍返回 `204`。Compose 将本检出的 `openapi.json` 只读挂到 `/docs/modules/sop_review/openapi.json`；重建镜像时运行依赖必须包含锁定的 `jsonschema` 和日期格式校验器。不要用缺少 schema 的旧镜像/旧 Compose 组合验收。

## 失败、积压与日志排障

先按业务回执的 `meeting_id`、`review_task_id` 或 `task_id` 定位。V0.8 末检/纪要的可重试失败先内部重跑一次，默认间隔 `30` 秒；重跑仍失败才投递最终失败。已发布失败后的发送器重放只重送原事件，不重算。`V08_FINAL_RERUNS=0` 可关闭新发生的内部重跑，其他预算和冻结输入仍按任务计划追查。

在持有对应数据库配置的 sender 容器内运行：

```bash
python -m preflight_ai.app.v08_sender --status
python -m preflight_ai.app.v08_sender --replay EVENT_ID
python -m preflight_ai.app.v08_sender --replay-meeting MEETING_ID
```

`--status` 仅查询数据库，输出各投递状态数量与 `oldest_unconfirmed_seconds`（从任务终态时间起计）；不发送网络请求。重放前先修复接收端契约、固定地址或鉴权配置，确认该会议确实需要重送。批量重放只处理指定会议的 `quarantined` 行，不改变已确认事件。状态恢复为 `pending` 后仍按 `event_seq` 逐条发送，不能跳过隔离事件。已决定放弃的历史回放会议不执行重放。

发送器只记录事件 ID、会议 ID、HTTP 状态和投递状态，不读取或记录响应正文、任意错误 message 或未知响应字段，避免接收端回显转写、纪要或凭据。大响应同样不读取，响应流在退出时关闭。隔离记录为 `ERROR`。每 `5` 分钟检查，有隔离事件或最老未确认事件超过 `15` 分钟时再记 `delivery_backlog` ERROR。部署方需把这些 ERROR 接入自己的日志告警渠道；此仓库没有独立指标或通知服务。DB/LISTEN 断线会记录 `sender_storage_error` 并退避重连。

API 的 `api_access` 日志包含方法、路由模板、状态码、`request_id`、有界会议 ID 和耗时，不记录请求体。`api_storage_error` 只带异常类型。Worker 的 `task_failure` 带任务类型，`task_settle_error`、`task_claim_error` 只带类型和调用位置，不含异常消息/源码行。模型请求的 `model_call` 记录真实输入/输出 token（未提供为 `None`）、耗时、HTTP 状态和结果码；网关 `400` 的 `model_request_diagnostic` 只记录有界 `type/code/param`，不记录 message。

以下查询在算法 PostgreSQL 中执行，只读运行状态，不读取转写或事件正文：

```sql
SELECT meeting_id, kind, status,
       ROUND((EXTRACT(EPOCH FROM clock_timestamp()) - created_at)::numeric, 1) AS age_seconds
FROM sop_v07_tasks WHERE status IN ('queued', 'running')
ORDER BY created_at LIMIT 50;

SELECT status, COUNT(*) FROM sop_v08_outbox GROUP BY status;

SELECT o.meeting_id, o.event_seq, o.status, o.last_error,
       ROUND((EXTRACT(EPOCH FROM clock_timestamp()) - t.ended_at)::numeric, 1) AS unconfirmed_seconds
FROM sop_v08_outbox o JOIN sop_v07_tasks t ON t.id = o.task_id
WHERE o.status <> 'confirmed' ORDER BY t.ended_at LIMIT 50;

SELECT outcome, COUNT(*) FROM sop_v07_attempts
WHERE ended_at IS NOT NULL GROUP BY outcome ORDER BY COUNT(*) DESC;
```

第一条的 `age_seconds` 是任务年龄，运行任务包含排队和执行，不能当纯排队耗时。已开始任务的排队耗时可用 `started_at - created_at`；内部重跑后包含前次执行及重跑等待。尝试表按租约记录，`LEASE_EXPIRED` 与最终业务失败分开判断。

## 本地假模型负载验证

DeepSeek 官方 key 按量计费，容量验证只运行 [v08_load](../../../evals/sop_review/v08_load.py)，不运行真实模型探测或真实回放压测。该脚本只接受 loopback PostgreSQL，拒绝查询参数覆盖连接目标，并显式固定 loopback `hostaddr`，避免 libpq 环境变量将目标改为远端。在随机临时 schema 中运行真实 API、队列、Worker、checkpoint 和模型槽位，结束后仅删除自己创建的 schema。没有接到业务 sender，也不加载真实模型客户端。

为 `SOP_V07_TEST_POSTGRES` 设置专用本地测试连接后，在仓库根目录运行：

```powershell
uv run --no-env-file --locked python -m evals.sop_review.v08_load --meetings 5 10 20 --concurrency 2 4 --workers 1 --delay 0.05 --rate-429 0.05 --output .runtime/sop-load.json
uv run --no-env-file --locked python -m evals.sop_review.v08_load --meetings 20 --concurrency 4 --workers 3 --delay 0.05 --rate-429 0.05 --output .runtime/sop-load-workers3.json
```

每组含有/无补录两种路径。固定种子为合成延迟和 `429` 选样，调度顺序仍随机器负载变化；延迟取 `--delay × {0.5,1,2,4}`，不是 DeepSeek 实测分布。输出记录失败、事件顺序检查、纪要端到端/排队 p95、写入 p95、连接峰值和 Python 进程 CPU。纪要端到端从主会末检任务入队算到纪要任务终态，不含业务接收端确认耗时。`transactions` 是 SQLAlchemy begin 计数（包含调度/监测开销，不含独立 psycopg checkpoint 事务）；`pg_xact_commit_delta` 是整个专用数据库统计增量，包含初始化和监测，不能当单次模型请求的精确事务数。比较不同版本应使用同一机器/负载/并发参数，避免同时跑其他数据库任务。

## 正式镜像与合成端到端验收

[v08_synthetic_e2e.py](../../../evals/sop_review/v08_synthetic_e2e.py) 使用 Python 标准库驱动正式 `Dockerfile` 和 `compose.v08.yaml`，通过私有 override 创建独立 PostgreSQL、API、Worker、Sender、严格接收器和本地 HTTP 假网关。需要本机 Docker Compose 2.30.0 以上、已缓存的 `postgres:16-alpine` 和 OpenSSL；Windows 会尝试使用 Git 自带的 OpenSSL。不读取项目 `.env` 或使用外部模型密钥。

```powershell
python evals/sop_review/v08_synthetic_e2e.py --timeout 90
```

五个场景覆盖无补录自动纪要、显式跳过补录、有补录实时和封口、同任务语义失败后重启 Worker 恢复、持续失败耗尽后唯一失败事件。驱动在容器内发起真实 HTTP/TLS，核对 GET 与回调逐字段一致、连续序号、重放幂等以及 PostgreSQL 的冻结计划、尝试记录和 outbox 确认。两个网络均为本次自建的 internal 网络，不发布宿主端口；模型请求仅到本地合成网关，最大并发及重试配置用于确定性验收，不表示生产容量。

每次运行在 `.runtime/sop-synthetic-<时间>-<随机值>/` 保留 `report.json`、`meeting-evidence.json`、构建/进程/清理日志及合成接收端 inbox。退出时只清理本次容器、网络、PG 卷和唯一镜像 tag，不清理其他栈。成功报告要求 `result=passed`、`resources_removed=true`、`image_tag_removed=true`。这是正式进程的合成端到端验证；不覆盖付费模型质量、真实业务接收端、宿主端口发布或生产长稳验收。

结果只证明合成负载下的调度、存储和事件行为，不代表模型质量、官方网关额度或生产容量。`WORKER_CONCURRENCY=4` 的发布建议以本轮记录为依据，`V07_MODEL_GLOBAL=6` 保持不变；由 dev 主会话随发布调整，当前任务不改 69 配置。
