# V0.7 Demo 联调与运维

测试服务地址为 `https://192.168.16.69:18117`。服务端 Git 工作副本位于 `/data/caoke/nanhang-preflight-ai`，跟踪公司 GitLab 的 [`origin/test`](http://192.168.16.90:8888/caoke/nanhang-preflight-ai/-/tree/test)。测试版本从 `dev` 合入 `test`。Docker Compose 项目 `nanhang-sop-v07` 运行 V0.7 API、Worker 和独立 PostgreSQL。首次启动由 `migrate` 建立业务运行表和 LangGraph 检查点表。模型能力探测通过后，Worker 开始领取任务。

- 后端可在 Apifox 导入 OpenAPI，并按接口示例依次完成入会、收稿、主会末检、可选补录和纪要生成。全程通过同一查询接口取得异步任务状态。[OpenAPI 3.1](openapi.json) · [接口与示例](api.md)
- HTTPS 客户端使用本测试环境的 CA 校验证书链和地址。公有 CA 证书副本位于服务器 `/data/caoke/.nanhang-sop-v07/tls/ca.crt`。服务端接收 `Authorization: Bearer ...`。联调凭证由部署维护者通过现有安全渠道交接。
- `GET /healthz` 返回 `{"status":"ok"}` 表示 HTTPS API 和数据库可用。Worker 启动日志中的 `structured_model method=...` 表示已通过模型能力探测。端到端处理状态以实际任务查询为准。

## 服务端运维

在 `192.168.16.69` 上执行。运行目录持有独立服务凭证、数据库配置、模型配置和 TLS 文件。Compose 发布的端口只有 `192.168.16.69:18117`。

```bash
cd /data/caoke/nanhang-preflight-ai
runtime=/data/caoke/.nanhang-sop-v07
git status --short --branch
git pull --ff-only
docker compose --env-file "$runtime/deploy.env" -f compose.v07.yaml up -d --build --wait
docker compose --env-file "$runtime/deploy.env" -f compose.v07.yaml ps -a
docker compose --env-file "$runtime/deploy.env" -f compose.v07.yaml logs --tail=20 worker
curl --noproxy '*' --cacert "$runtime/tls/ca.crt" --fail https://192.168.16.69:18117/healthz
```

Compose 数据卷 `nanhang-sop-v07_data` 保存规则快照、确认转写、回执、审查和纪要结果，以及可恢复的执行状态。常规停止可用 `docker compose ... stop`，重新启动后继续使用同一个卷。

测试环境的 Worker 直接访问 `https://api.deepseek.com/v1`。DeepSeek-V4.1-Flash 使用 API 模型标识 `deepseek-flash`。在服务器运行目录的 `model.env` 中设置 `MODEL_BASE_URL`、`MODEL_NAME` 和 `MODEL_API_KEY`，以及 `V07_MODEL_STRUCTURE=json_mode`、`V07_MODEL_THINKING=disabled`。默认每次请求的输入预算为 500,000，输出上限为 64,000，可用 `V07_MODEL_CONTEXT_TOKENS` 与 `V07_MODEL_OUTPUT_TOKENS` 配置。输入按原文、提示词和响应结构的 UTF-8 字节做保守估算。每个任务默认通过截止时间和最大调用次数限制执行，统计输入估算与输出额度的累计预留。需要额外限制累计预留时，单独设置 `V07_MODEL_MAX_TOKENS`。更新模型配置后重新创建 Worker，并用合成请求复查模型。

```bash
docker compose --env-file "$runtime/deploy.env" -f compose.v07.yaml up -d --force-recreate worker
docker compose --env-file "$runtime/deploy.env" -f compose.v07.yaml exec -T worker \
  python -m preflight_ai.app.v07_worker --probe-model
```

Windows 开发环境连接本机 Docker PostgreSQL `127.0.0.1:5432` 的 `nanhang_sop_v07_dev` 库。通过本地环境设置 `DATABASE_URL`、`SERVICE_TOKEN` 和现有模型设置，再运行下列命令。API 仅监听回环地址。Worker 在另一个终端运行。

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
