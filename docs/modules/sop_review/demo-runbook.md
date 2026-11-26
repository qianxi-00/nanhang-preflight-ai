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
