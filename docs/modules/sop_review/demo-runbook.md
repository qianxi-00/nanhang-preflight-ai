# 18117 后端联调与运维

## 对接地址与协议

后端只对接 `192.168.16.69:18117`，同一端口接受 `http://` 和 `https://`。HTTPS 使用原测试 CA（服务器 `/data/caoke/.nanhang-sop-v07/tls/ca.crt`），证书 SAN 为 `192.168.16.69` 和 `127.0.0.1`，2027-02-23 到期。新会议走 V0.8，普通批收稿，最后一批 `is_final=true` 封口；主会全覆盖或补录末检成功后自动生成纪要，主会存在遗漏且用户选择跳过补录时才人工触发。业务后端接收结果回调，按 `event_id` 持久去重。`GET /api/v1/sop/tasks/{task_id}` 用于结果核对。[接口说明](api.md) · [OpenAPI](openapi.json) · [后端接收接口](backend-result-receiver.md)

- 入站：SOP 和问答都只接受 `SERVICE_TOKEN`（问答开启了 `QA_SHARE_SOP_INGRESS_TOKEN=true`）。更新代码、重建镜像或重启容器时继续使用这枚令牌，轮换方式见[凭证台账](#凭证台账)。
- 出站：sender 把四类结果事件推到业务测试服务 `http://192.168.16.102:8088/api/v1/sop-provider/task-results`。只有 `204` 算送达；网络错误、`408`、`425`、`429`、`5xx` 退避重试；其他状态码（含 `400`、`401`、`403`）把该事件隔离，同场后续事件停在队列里，处理后用 `python -m preflight_ai.app.v08_sender --replay EVENT_ID` 重投。发送器不保存业务返回的正文，排查隔离原因要看业务侧日志。问答的原件下载和进度回调也走 `http://192.168.16.102:8088`，进度通知未收到 `204` 时持续重试。
- 在 18117 上自建的测试会议同样会推给业务测试服务。业务不认识这类会议，会返回 `400`（2026-11-30 的回放会议即如此）。自测回放在本机进行，不要在 18117 上建会。
- 协议统一为 V0.8（历史 V0.7 `main/end` 端点已下线，返回 `404`）。
- 18117 同时挂载 SOP 审查、协作会议纪要、智能问答与 AI 风险解读。`GET /healthz` 验证 API 和数据库连接。内网正式生产部署统一见 [内网生产部署手册](../../deployment/intranet-production-deploy.md)。[问答运行说明](../qa/runbook.md) · [统一集成与实网验收记录](../../ai-work/tasks/unified-dev-integration.md)

## 服务器部署

服务器只有一个代码检出 `/data/caoke/nanhang-preflight-ai`，跟踪 `test` 分支。Compose 项目 `nanhang-sop-v07` 包含 postgres、api、worker、sender、qa-worker 和 ingress，同库保存历史任务、原转写、问答数据和 V0.8 结果投递记录。部署入口是 `/data/caoke/.nanhang-sop-v07/deploy.sh`，它固定了项目目录、Compose 文件组合和环境文件，其余参数原样交给 `docker compose`。不要手拼 Compose 命令。

| 层 | 位置 | 内容 |
|---|---|---|
| 仓库 | 检出里的 `deploy/compose.v07.yaml`、`deploy/compose.mysql.yaml`（已替代旧 `compose.pgvector.yaml`）、`deploy/compose.qa.yaml`、`deploy/compose.primary.yaml`、`deploy/compose.ingress.yaml`（可选叠加 `deploy/compose.hiagent-net.yaml`、`deploy/compose.console.yaml`） | 服务定义。ingress 层由 nginx（`deploy/ingress.nginx.conf`）占用 18117 并终结 TLS，api 入口为 `preflight_ai.app.v07_api:create_app`（项目内网明文 8080 监听） |
| 发布 | `/data/caoke/.nanhang-sop-v07/releases/<发布 SHA>/` | 镜像标签和发布专用环境：`compose.release.env`（worker、sender 用的 `SOP_PRIMARY_IMAGE`，sender 环境文件路径）、`compose.release.yaml`（qa-worker 镜像和问答发布环境）、`compose.shared-ingress-f3755a6.yaml`（api 镜像和共享入站开关） |
| 运行目录 | `/data/caoke/.nanhang-sop-v07/` | `deploy.env`（绑定地址、端口、运行目录）、`config/config.yaml`、各服务环境文件、`tls/` |

运行目录里的 `primary-overlay.env` 是早期切换做法，`deploy.sh` 已不读取。更新 69 检出至编排迁入 `deploy/` 后的版本时，请同步把 `deploy.sh` 中的 `-f compose.*.yaml` 更新为 `-f deploy/compose.*.yaml`；若服务器检出内保留本地未提交微调，更新前请先核对差异，不要盲目执行 `git checkout -- .`。

```bash
D=/data/caoke/.nanhang-sop-v07/deploy.sh
git -C /data/caoke/nanhang-preflight-ai status --short --branch
$D config -q && $D ps -a
curl --noproxy '*' -s http://192.168.16.69:18117/healthz
curl --noproxy '*' -s --cacert /data/caoke/.nanhang-sop-v07/tls/ca.crt https://192.168.16.69:18117/healthz
docker logs --since 10m nanhang-sop-v07-ingress-1   # 每个连接一行：client、scheme、字节数
```

- **更新检出**：`git -C /data/caoke/nanhang-preflight-ai fetch origin && git -C /data/caoke/nanhang-preflight-ai checkout -B test origin/test`。只改文档时不用重建容器。
- **重建服务**：先检查在途任务和未确认事件，再按需执行 `$D up -d --no-deps --force-recreate <服务…>`。改 ingress 或 api 时两者一起重建。worker 和 sender 收到停止信号约 10 秒后被强制结束（退出码 137），在途任务靠租约恢复。
- **构建镜像**：服务器上 `docker build` 的默认构建网络解析不了外网域名，`uv sync` 下载依赖时会报 DNS 错误。构建时加 `--network host`，例如 `docker build --network host -t nanhang-sop-primary:<SHA> /data/caoke/nanhang-preflight-ai`。不要用 `$D build`，它会用新构建覆盖发布层里正在使用的镜像标签。新镜像验证后，复制一份发布目录改镜像标签，再把 `deploy.sh` 的 `R=` 指过去。
- **回退 ingress**：`docker rm -f nanhang-sop-v07-ingress-1`，恢复 `deploy.sh.before-ingress-20261201`（去掉 `deploy/compose.ingress.yaml`），再执行 `$D up -d --no-deps --force-recreate api`。api 恢复自身 TLS 监听 18117，只收 HTTPS。
- **回退代码**：先停止创建新会议，结清 V0.8 在途任务和未确认事件；旧程序无法承担新会议的封口与主动投递。数据库持久卷是 `nanhang-sop-v07_pgvector_data`，升级前备份位于 `/data/caoke/backups/`（详见[统一集成与实网验收记录](../../ai-work/tasks/unified-dev-integration.md)）。

## 模型配置、HiAgent 网关与统一测试台

### 配置分层与模型后端

非敏感业务与模型参数统一在 `config.yaml`（模板见 [config.example.yaml](../../../config.example.yaml)，内网生产模板见 [deploy/intranet/config.prod.yaml](../../../deploy/intranet/config.prod.yaml)，挂载至容器 `/run/config/config.yaml`）中按 `project` / `model` / `sop` / `minutes` / `qa` / `risk_interpretation` 分节配置，默认 `context_tokens=112000`、`output_tokens=32768`、`timeout_seconds=180`、`worker_concurrency=4`；密钥与凭证保存在运行目录 `.env` 文件中。显式指定的 `CONFIG_FILE` 不存在或含未知键时服务立即报错，不静默回退默认值。

- **主推后端 `hiagent_workflow`**：对接 HiAgent 2.6 Workflow（同步优先 + 异步轮询 + 统一指数退避重试 + 超时/取消自动 `stop`）。本地与 69 测试环境通过独立解耦的 `tools/hiagent_mock_proxy.py`（`deploy/compose.hiagent-mock.standalone.yaml`，端口 `18095`，共享网络 `nanhang-hiagent-net`）转发至获准模型并脱敏落盘 JSONL 日志；主栈通过 `deploy/compose.hiagent-net.yaml` 接入。待内网生产 HiAgent 工作流就绪后，仅需把 `HIAGENT_BASE_URL` 与 `HIAGENT_API_KEY` 指向生产地址即可平滑切换（生产可导入工作流见 [HiAgent 生产导入指南](../../生产HiAgentDSL/生产导入与测试用例指南.md)，`v2.0.0` LLM 节点为 `Retries: 0` + `MaxTokens: 16384`）。
- **兼容后端 `openai`**：按 `config.yaml` 中 `model.backend` 切换，保留相同提示词、JSON Schema 校验、任务预算与重试规则；切换后端前须结清在途任务，不支持热切换或自动回退。

### 统一测试控制台（18118）

`deploy/compose.console.yaml` 启动零构建离线统一测试台（[tools/test_console/](../../../tools/test_console/)，69 测试服地址 `http://192.168.16.69:18118`），覆盖 **会议流程（主会 → 补录 → 纪要生成）**、**AI 智能问答**、**AI 风险解读** 与 **HiAgent 模拟代理脱敏日志抽屉**，所有测试走正式公开接口，不改动 OpenAPI 契约（详见 [统一测试台与独立模拟代理记录](../../ai-work/tasks/test-console-and-standalone-hiagent.md)）。

### 探活与本地回归

可用 `$D exec -T worker python -m preflight_ai.app.v07_worker --probe-model` 检查结构化响应能力。真实原转写回放使用授权样本与 [回放客户端](../../../evals/sop_review/v08_replay.py)，仅在受限运行环境保留原件与凭证。[验收表](acceptance.md)

本地回归运行 `uv sync --locked`、`uv run --locked pytest -q`。通过 `SOP_V07_TEST_POSTGRES` 提供允许创建临时 schema 的测试连接后，可运行 `uv run --locked pytest -q tests/test_sop_v07_postgres.py tests/test_sop_v08_postgres.py`。

## 凭证台账

只记变量名、用途和位置，不记值。下表 `<R7>` 指 `/data/caoke/.nanhang-sop-v07`，`<REL>` 指 `<R7>/releases/1f9ca2c00aacd0bc1b6b62bca0c49570f4f80372`。

| 变量 | 用途 | 所在文件 | 读取的服务 | 业务侧 |
|---|---|---|---|---|
| `SERVICE_TOKEN` | 业务调用 18117 的入站 Bearer，SOP 与问答共用 | `<R7>/api.env` | api | 持有同一值 |
| `QA_SHARE_SOP_INGRESS_TOKEN` | 开关，不是密钥。`true` 时问答入站只认 `SERVICE_TOKEN` | `<REL>/compose.shared-ingress-f3755a6.yaml` | api | — |
| `QA_SERVICE_TOKEN` | 问答独立入站 Bearer。共享模式下不参与鉴权，带它访问问答返回 `401` | `<R7>/qa-api.env` | api | 不需要 |
| `SOP_RESULT_URL` | 结果回调地址，不是密钥 | `<REL>/sender-release.env` | sender | 业务测试服务地址 |
| `SOP_RESULT_TOKEN` | 算法调用业务结果接收端时携带的 Bearer | `<REL>/sender-release.env` | sender | 接收端校验同一值 |
| `QA_PROVIDER_TOKEN` | 问答向业务回传文件进度时携带的 Bearer。api 也读取它，用来拒绝把它当入站令牌（`403`） | `<REL>/qa-release-api.env`、`<REL>/qa-release-worker.env` | api、qa-worker | 业务校验。2026-11-30 15:14 更新过 |
| `QA_FILE_TOKEN` | 问答下载业务原件时携带的 Bearer，当前与 `QA_PROVIDER_TOKEN` 同值 | `<REL>/qa-release-worker.env` | qa-worker | 业务文件服务校验 |
| `HIAGENT_BASE_URL`、`HIAGENT_API_KEY`（及按需分组 Key） | HiAgent 2.6 Workflow 地址与鉴权密钥（测试环境指向 `http://hiagent-mock:18095`，生产指向内网 HiAgent） | `<R7>/model.env`、`config/config.yaml` | worker、qa-worker | 不涉及 |
| `UPSTREAM_BASE_URL`、`UPSTREAM_API_KEY` | 独立 `hiagent-mock` 转发至 DeepSeek 官方接口的上游地址与密钥 | `<R7>/hiagent-mock.env` | hiagent-mock | 不涉及 |
| `MODEL_BASE_URL`、`MODEL_API_KEY` | 可选直连 OpenAI 兼容接口的地址和密钥（`model.backend=openai` 时使用） | `<R7>/model.env` | worker、qa-worker | 不涉及 |
| `DATABASE_URL` | 连 MySQL 8.0 / OceanBase（或旧 PostgreSQL）的连接串，含 `preflight` 角色口令 | `<R7>/database.env` | 全部应用服务 | 不涉及 |
| `MYSQL_PASSWORD`（原 `POSTGRES_PASSWORD`） | 内置数据库容器初始化 `preflight` 角色的口令，须与 `DATABASE_URL` 一致 | `<R7>/mysql.env` | mysql | 不涉及 |
| TLS 私钥 | `server.key` 是 18117 证书私钥，`ca.key` 是测试 CA 私钥 | `<R7>/tls/server.key`、`<R7>/ca.key` | ingress | 业务只需 `tls/ca.crt` |

已停用的 18128/18129 另有 `.nanhang-sop-v08-candidate/api.env` 的 `SERVICE_TOKEN`（与 18117 不同）、`receiver.env` 的 `SOP_RESULT_TOKEN`（模拟接收器的校验值）和 `sender.env`（与 18117 sender 同值）。服务器检出从 GitLab 拉取时用 `/data/caoke/.git-credentials`。

每个变量只认一个值，轮换要两边配合：

1. `SERVICE_TOKEN`：改 `api.env` 后执行 `$D up -d --no-deps --force-recreate api`，业务同时换值，间隙内的请求返回 `401`。
2. `SOP_RESULT_TOKEN`：业务接收端先同时接受新旧两个值，再改 `sender-release.env` 并重建 sender，最后业务停用旧值。顺序反了，事件会因 `401` 被隔离，需要逐个 `--replay`。
3. `QA_PROVIDER_TOKEN`、`QA_FILE_TOKEN`：两个发布环境文件一起改，重建 api 和 qa-worker。未送达的进度通知会自动重试。
4. 待业务确认：令牌由谁签发、轮换周期和通知方式、接收端能否在轮换期间同时接受新旧值。

## 已停用的候选实例

`18128`（V0.8 候选 API 与 worker，库 `nanhang_sop_v08_candidate`）和 `18129`（模拟业务接收器）于 2026-12-01 停用。容器保留为已停止状态，数据库不删除。需要时用 `/data/caoke/.nanhang-sop-v08-candidate/deploy.sh start` 恢复。它的 sender 也指向业务测试服务，恢复前先确认。

本地隔离验收使用独立 [Compose 配置](../../../deploy/compose.v08.yaml)。接收器持久化后返回 `204`。处理接收地址或凭证故障后，可以在对应 sender 容器运行 `python -m preflight_ai.app.v08_sender --replay EVENT_ID`，重投已隔离的事件；已决定放弃的历史回放不执行重投。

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

以下查询在算法 MySQL / OceanBase 数据库中执行，只读运行状态，不读取转写或事件正文：

```sql
SELECT meeting_id, kind, status,
       ROUND(UNIX_TIMESTAMP() - created_at, 1) AS age_seconds
FROM icc_ai_sop_task WHERE status IN ('queued', 'running')
ORDER BY created_at LIMIT 50;

SELECT status, COUNT(*) FROM icc_ai_sop_outbox GROUP BY status;

SELECT o.meeting_id, o.event_seq, o.status, o.last_error,
       ROUND(UNIX_TIMESTAMP() - t.ended_at, 1) AS unconfirmed_seconds
FROM icc_ai_sop_outbox o JOIN icc_ai_sop_task t ON t.task_code = o.task_id
WHERE o.status <> 'confirmed' ORDER BY t.ended_at LIMIT 50;

SELECT outcome, COUNT(*) FROM icc_ai_sop_attempt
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

[v08_synthetic_e2e.py](../../../evals/sop_review/v08_synthetic_e2e.py) 使用 Python 标准库驱动正式 `Dockerfile` 和 `deploy/compose.v08.yaml`，通过私有 override 创建独立 PostgreSQL、API、Worker、Sender、严格接收器和本地 HTTP 假网关。需要本机 Docker Compose 2.30.0 以上、已缓存的 `postgres:16-alpine` 和 OpenSSL；Windows 会尝试使用 Git 自带的 OpenSSL。不读取项目 `.env` 或使用外部模型密钥。

```powershell
python evals/sop_review/v08_synthetic_e2e.py --timeout 90
```

五个场景覆盖无补录自动纪要、显式跳过补录、有补录实时和封口、同任务语义失败后重启 Worker 恢复、持续失败耗尽后唯一失败事件。驱动在容器内发起真实 HTTP/TLS，核对 GET 与回调逐字段一致、连续序号、重放幂等以及 PostgreSQL 的冻结计划、尝试记录和 outbox 确认。两个网络均为本次自建的 internal 网络，不发布宿主端口；模型请求仅到本地合成网关，最大并发及重试配置用于确定性验收，不表示生产容量。

每次运行在 `.runtime/sop-synthetic-<时间>-<随机值>/` 保留 `report.json`、`meeting-evidence.json`、构建/进程/清理日志及合成接收端 inbox。退出时只清理本次容器、网络、PG 卷和唯一镜像 tag，不清理其他栈。成功报告要求 `result=passed`、`resources_removed=true`、`image_tag_removed=true`。这是正式进程的合成端到端验证；不覆盖付费模型质量、真实业务接收端、宿主端口发布或生产长稳验收。

结果只证明合成负载下的调度、存储和事件行为，不代表模型质量、官方网关额度或生产容量。`WORKER_CONCURRENCY=4` 的发布建议以本轮记录为依据，`V07_MODEL_GLOBAL=6` 保持不变；由 dev 主会话随发布调整，当前任务不改 69 配置。
