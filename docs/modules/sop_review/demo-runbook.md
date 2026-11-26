# V0.7 Demo 联调与运维

测试服务地址为 `https://192.168.16.69:18117`。服务端 Git 工作副本位于 `/data/caoke/nanhang-preflight-ai`，部署分支为 `agent/sop-v07-demo`。Docker Compose 项目 `nanhang-sop-v07` 运行 V0.7 API、SOP Worker 和共享 PostgreSQL。问答环境见[问答运行说明](../qa/runbook.md)。首次启动由 `migrate` 建立业务运行表和 LangGraph 检查点表。模型能力探测通过后，Worker 开始领取任务。

- **联调版本请勿混用。** 当前部署的 V0.7 仍通过独立的 `main/end` 封口、显式请求生成纪要并轮询任务。复现该服务时，从部署提交读取同版本 IDL（`git show 664ca25:docs/modules/sop_review/openapi.json`）。当前工作区的 [0.8.0 OpenAPI](openapi.json)、[接口说明](api.md)和[后端结果接收接口](backend-result-receiver.md)对应独立的 V0.8 测试实例，联调入口见文末。
- HTTPS 客户端使用本测试环境的 CA 校验证书链和地址。公有 CA 证书副本位于服务器 `/data/caoke/.nanhang-sop-v07/tls/ca.crt`。服务端接收 `Authorization: Bearer ...`。联调凭证由部署维护者通过现有安全渠道交接。
- 后端联调期间，更新代码、重建镜像或重启容器时，继续使用 `/data/caoke/.nanhang-sop-v07/api.env` 中现有的 `SERVICE_TOKEN`。令牌轮换由维护者另行安排。
- `GET /healthz` 返回 `{"status":"ok"}` 表示 HTTPS API 和数据库可用。Worker 启动日志中的 `structured_model method=...` 表示已通过模型能力探测。端到端处理状态以实际任务查询为准。

## 服务端运维

在 `192.168.16.69` 上执行。运行目录持有独立服务凭证、数据库配置、模型配置和 TLS 文件。Compose 发布的端口只有 `192.168.16.69:18117`。

```bash
cd /data/caoke/nanhang-preflight-ai
runtime=/data/caoke/.nanhang-sop-v07
git status --short --branch
git pull --ff-only
compose=(docker compose --env-file "$runtime/deploy.env" -f compose.v07.yaml -f compose.pgvector.yaml -f compose.qa.yaml)
"${compose[@]}" up -d --build --wait api worker
"${compose[@]}" ps -a
"${compose[@]}" logs --tail=20 worker
curl --noproxy '*' --cacert "$runtime/tls/ca.crt" --fail https://192.168.16.69:18117/healthz
```

共享 PostgreSQL 保存 SOP 快照、转写、审查、纪要、问答版本和轮次。默认使用数据卷 `nanhang-sop-v07_pgvector_data`。旧数据卷 `nanhang-sop-v07_data` 保留作为切换前还原点。操作该服务时同时传入上述 Compose 配置。

测试环境的 Worker 直接访问 `https://api.deepseek.com/v1`。DeepSeek-V4.1-Flash 使用 API 模型标识 `deepseek-flash`。在服务器运行目录的 `model.env` 中设置 `MODEL_BASE_URL`、`MODEL_NAME` 和 `MODEL_API_KEY`，以及 `V07_MODEL_STRUCTURE=json_mode`、`V07_MODEL_THINKING=disabled`。默认每次请求的输入预算为 500,000，输出上限为 64,000，可用 `V07_MODEL_CONTEXT_TOKENS` 与 `V07_MODEL_OUTPUT_TOKENS` 配置。输入按原文、提示词和响应结构的 UTF-8 字节做保守估算。每个任务默认通过截止时间和最大调用次数限制执行，统计输入估算与输出额度的累计预留。需要额外限制累计预留时，单独设置 `V07_MODEL_MAX_TOKENS`。更新模型配置后重新创建 Worker，并用合成请求复查模型。

```bash
"${compose[@]}" up -d --force-recreate worker
"${compose[@]}" exec -T worker \
  python -m preflight_ai.app.v07_worker --probe-model
```

Windows 集成工作区连接本机 `nanhang-qa-pgvector` 容器上 `127.0.0.1:15432` 的 `nanhang_preflight_dev` 库。SOP、纪要和问答共用 `DATABASE_URL`。通过本地环境设置 `DATABASE_URL`、`SERVICE_TOKEN` 和现有模型设置，再运行下列命令。API 仅监听回环地址。Worker 在另一个终端运行。

```bash
uv sync --locked
uv run --locked python -m preflight_ai.app.v07_worker --init-db
uv run --locked uvicorn preflight_ai.app.v07_api:create_app --factory --host 127.0.0.1 --port 18118 --no-access-log
uv run --locked python -m preflight_ai.app.v07_worker
```

## 合成冒烟与验收

在服务器上使用环境目录里现有的服务凭证，运行真实模型的主会直接纪要和补录后纪要。脚本校验 TLS、鉴权、回执重放、两套覆盖结果、公开引文与原始分句的对应关系，输出覆盖率、证据数和处理耗时。[合成冒烟脚本](../../../evals/sop_review/v07_smoke.py)

```bash
cd /data/caoke/nanhang-preflight-ai
runtime=/data/caoke/.nanhang-sop-v07
(
  set -a
  . "$runtime/api.env"
  set +a
  python3 evals/sop_review/v07_smoke.py --url https://192.168.16.69:18117 \
    --ca "$runtime/tls/ca.crt"
)
```

VAD 回放按转写分句的结束时间发送已脱敏样本。`--speed 24 --batch-size 5` 表示按原始音频时间的 24 倍速发送，每批最多 5 段。脚本加入一条合成核验规则，证据位于合成补录，历史抽样规则的遗漏单独输出。受限运行目录保存本次脱敏样本。执行路径见 [VAD 回放脚本](../../../evals/sop_review/v07_vad_replay.py)。

```bash
(
  set -a
  . "$runtime/api.env"
  set +a
  export NO_PROXY=192.168.16.69
  python3 evals/sop_review/v07_vad_replay.py --fixture "$runtime/v07_vad_fixture.json" \
    --url https://192.168.16.69:18117 --ca "$runtime/tls/ca.crt" --speed 24 --batch-size 5
)
```

通过 `SOP_V07_TEST_POSTGRES` 指定允许创建临时 schema 的 PostgreSQL 连接后，可单独运行 `uv run --locked pytest -q tests/test_sop_v07_postgres.py`。

本地运行 `uv sync --locked` 和 `uv run --locked pytest -q`。旧版回放仍可用原入口。真实会议盲标、长会并发性能及业务页面归档按验收表执行。[验收表](acceptance.md) · [实施与验证记录](../../ai-work/tasks/static-sop-v07-demo.md)

## V0.8 测试联调

算法地址 `https://192.168.16.69:18128`，模拟业务结果接收地址 `https://192.168.16.69:18129/api/v1/sop-provider/task-results`。两端沿用内网测试 CA，各自使用独立 Bearer。候选服务启用 `SOP_PROTOCOL=0.8.0`，在共享 PostgreSQL 实例中独占 `nanhang_sop_v08_candidate` 数据库。Windows 回放使用相同端口的回环地址，测试进程随回放结束退出。

服务器在 `/data/caoke/nanhang-sop-v08-candidate` 使用 [Compose](../../../compose.v08.yaml) 启动迁移、API、模型 Worker、发送器和模拟接收器。`SOP_V08_RUNTIME_DIR` 下分别保存数据库、API、发送器和接收器的受限配置。发送器通过 `SOP_RESULT_URL`、`SOP_RESULT_TOKEN`、`SOP_RESULT_CA_FILE` 访问业务 HTTPS 地址。镜像以 `SOP_V08_BUILD_TAG` 标识。使用严格文件权限检出时，给容器运行组对挂载的模拟接收器目录以遍历权限，对接收器脚本以读权限。

新会议按入会版本路由，旧会议继续使用原实例直至收尾。回退时将新会议送回原入口，保留已有候选会议和 outbox 直到结算与投递完成。发送器只接受持久落库后的 `204`。可在修复接收地址或凭证后，在 sender 容器中运行 `python -m preflight_ai.app.v08_sender --replay EVENT_ID` 重新投递隔离事件。查看[后端接收手册](backend-result-receiver.md)和[双环境联调记录](../../ai-work/tasks/sop-v08-runtime.md)。
