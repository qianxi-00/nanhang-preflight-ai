# 18117 后端联调与运维

## 对接地址与协议

后端只对接 `192.168.16.69:18117`，同一端口接受 `http://` 和 `https://`。HTTPS 使用原测试 CA（服务器 `/data/caoke/.nanhang-sop-v07/tls/ca.crt`），证书 SAN 为 `192.168.16.69` 和 `127.0.0.1`，2027-02-23 到期。新会议走 V0.8，普通批收稿，最后一批 `is_final=true` 封口；主会全覆盖或补录末检成功后自动生成纪要，主会存在遗漏且用户选择跳过补录时才人工触发。业务后端接收结果回调，按 `event_id` 持久去重。`GET /api/v1/sop/tasks/{task_id}` 用于结果核对。[接口说明](api.md) · [OpenAPI](openapi.json) · [后端接收接口](backend-result-receiver.md)

- 入站：SOP 和问答都只接受 `SERVICE_TOKEN`（问答开启了 `QA_SHARE_SOP_INGRESS_TOKEN=true`）。更新代码、重建镜像或重启容器时继续使用这枚令牌，轮换方式见[凭证台账](#凭证台账)。
- 出站：sender 把四类结果事件推到业务测试服务 `http://192.168.16.102:8088/api/v1/sop-provider/task-results`。只有 `204` 算送达；网络错误、`408`、`425`、`429`、`5xx` 退避重试；其他状态码（含 `400`、`401`、`403`）把该事件隔离，同场后续事件停在队列里，处理后用 `python -m preflight_ai.app.v08_sender --replay EVENT_ID` 重投。发送器不保存业务返回的正文，排查隔离原因要看业务侧日志。问答的原件下载和进度回调也走 `http://192.168.16.102:8088`，进度通知未收到 `204` 时持续重试。
- 在 18117 上自建的测试会议同样会推给业务测试服务。业务不认识这类会议，会返回 `400`（2026-11-30 的回放会议即如此）。自测回放在本机进行，不要在 18117 上建会。
- 切换前已创建的 V0.7 会议仍按原协议完成，任务 ID 继续查询。新会议的 `main/end` 返回 `404`。历史协议可用 `git show 664ca25:docs/modules/sop_review/openapi.json` 查阅。
- 18117 同时挂载问答。`GET /healthz` 验证 API 和数据库连接。问答可用性还取决于业务推送的知识、解析器和问答 Worker。[问答运行说明](../qa/runbook.md) · [切换时逐项实测](../../ai-work/tasks/18117-cutover-review.md)

## 服务器部署

服务器只有一个代码检出 `/data/caoke/nanhang-preflight-ai`，跟踪 `test` 分支。Compose 项目 `nanhang-sop-v07` 包含 postgres、api、worker、sender、qa-worker 和 ingress，同库保存历史任务、原转写、问答数据和 V0.8 结果投递记录。部署入口是 `/data/caoke/.nanhang-sop-v07/deploy.sh`，它固定了项目目录、Compose 文件组合和环境文件，其余参数原样交给 `docker compose`。不要手拼 Compose 命令。

| 层 | 位置 | 内容 |
|---|---|---|
| 仓库 | 检出里的 `compose.v07.yaml`、`compose.pgvector.yaml`、`compose.qa.yaml`、`compose.primary.yaml`、`compose.ingress.yaml` | 服务定义。ingress 层由 nginx 占用 18117 并终结 TLS，api 只在项目内网用明文 8080 监听 |
| 发布 | `/data/caoke/.nanhang-sop-v07/releases/<发布 SHA>/` | 镜像标签和发布专用环境：`compose.release.env`（worker、sender 用的 `SOP_PRIMARY_IMAGE`，sender 环境文件路径）、`compose.release.yaml`（qa-worker 镜像和问答发布环境）、`compose.shared-ingress-f3755a6.yaml`（api 镜像和共享入站开关） |
| 运行目录 | `/data/caoke/.nanhang-sop-v07/` | `deploy.env`（绑定地址、端口、运行目录）、各服务环境文件、`tls/` |

运行目录里的 `primary-overlay.env` 是 2026-11-26 切换时的做法，`deploy.sh` 已不读取。服务器检出里 `compose.primary.yaml`、`compose.v07.yaml`、`compose.v08.yaml` 有未提交的本地修改（打开 access log、sender 镜像可单独指定），更新检出时会保留，不要执行 `git checkout -- .`。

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
- **回退 ingress**：`docker rm -f nanhang-sop-v07-ingress-1`，恢复 `deploy.sh.before-ingress-20261201`（去掉 `compose.ingress.yaml`），再执行 `$D up -d --no-deps --force-recreate api`。api 恢复自身 TLS 监听 18117，只收 HTTPS。
- **回退代码**：先停止创建新会议，结清 V0.8 在途任务和未确认事件；旧程序无法承担新会议的封口与主动投递。回退基线为 `664ca25`，切换前镜像标签为 `nanhang-sop-v07:before-18117-v08`。数据库持久卷是 `nanhang-sop-v07_pgvector_data`，切换时的备份及验证方式见[切换记录](../../ai-work/tasks/18117-cutover-review.md)。

## 模型与复验

服务器 SOP Worker 和问答 Worker 使用 DeepSeek 官方 `deepseek-flash`，通过 `https://api.deepseek.com/v1` 调用。每次调用输入预算 500,000、输出上限 64,000，另有单任务截止时间与调用次数限制。模型配置在 `/data/caoke/.nanhang-sop-v07/model.env`。可以用 `$D exec -T worker python -m preflight_ai.app.v07_worker --probe-model` 检查结构化响应能力。

用带 TLS 和地址校验的客户端逐项验证入会、分句收稿与重放、人工跳过补录、任务查询及业务侧回调。真实原转写回放使用已有授权样本和[回放客户端](../../../evals/sop_review/v08_replay.py)，只将凭证和原件放在受限运行环境。[验收表](acceptance.md) · [双环境联调记录](../../ai-work/tasks/sop-v08-runtime.md)

本地回归运行 `uv sync --locked`、`uv run --locked pytest -q`。通过 `SOP_V07_TEST_POSTGRES` 提供允许创建临时 schema 的测试连接后，单独运行 `uv run --locked pytest -q tests/test_sop_v07_postgres.py tests/test_sop_v08_postgres.py`，覆盖工作进程接管及并发发送器的事件重投。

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
| `MODEL_BASE_URL`、`MODEL_API_KEY` | 调用 DeepSeek 官方接口的地址和密钥 | `<R7>/model.env`（`model.deepseek.env` 为同值副本） | worker、qa-worker | 不涉及 |
| `DATABASE_URL` | 连 PostgreSQL 的连接串，含 `preflight` 角色口令 | `<R7>/database.env` | 全部应用服务 | 不涉及 |
| `POSTGRES_PASSWORD` | postgres 容器初始化 `preflight` 角色的口令，须与 `DATABASE_URL` 一致 | `<R7>/postgres.env` | postgres | 不涉及 |
| TLS 私钥 | `server.key` 是 18117 证书私钥，`ca.key` 是测试 CA 私钥 | `<R7>/tls/server.key`、`<R7>/ca.key` | ingress | 业务只需 `tls/ca.crt` |

已停用的 18128/18129 另有 `.nanhang-sop-v08-candidate/api.env` 的 `SERVICE_TOKEN`（与 18117 不同）、`receiver.env` 的 `SOP_RESULT_TOKEN`（模拟接收器的校验值）和 `sender.env`（与 18117 sender 同值）。服务器检出从 GitLab 拉取时用 `/data/caoke/.git-credentials`。

每个变量只认一个值，轮换要两边配合：

1. `SERVICE_TOKEN`：改 `api.env` 后执行 `$D up -d --no-deps --force-recreate api`，业务同时换值，间隙内的请求返回 `401`。
2. `SOP_RESULT_TOKEN`：业务接收端先同时接受新旧两个值，再改 `sender-release.env` 并重建 sender，最后业务停用旧值。顺序反了，事件会因 `401` 被隔离，需要逐个 `--replay`。
3. `QA_PROVIDER_TOKEN`、`QA_FILE_TOKEN`：两个发布环境文件一起改，重建 api 和 qa-worker。未送达的进度通知会自动重试。
4. 待业务确认：令牌由谁签发、轮换周期和通知方式、接收端能否在轮换期间同时接受新旧值。

## 已停用的候选实例

`18128`（V0.8 候选 API 与 worker，库 `nanhang_sop_v08_candidate`）和 `18129`（模拟业务接收器）于 2026-12-01 停用。容器保留为已停止状态，数据库不删除。需要时用 `/data/caoke/.nanhang-sop-v08-candidate/deploy.sh start` 恢复。它的 sender 也指向业务测试服务，恢复前先确认。
