# 问答与 SOP / 纪要集成版运行说明

18117 的 FastAPI 入口同时承载 V0.8 新会议、历史会议和在线问答。问答按需启用，独立运行 QA Worker，使用自己的会话、入库、回调和事件表。业务后端仍负责 FAQ 管理、文档上传、权限和预览。SSE 帧在持久化后发送，业务可用相同请求体重新连接并从头读取原轮次。[问答契约](api.md) · [SOP 运行手册](../sop_review/demo-runbook.md)

## 部署配置

沿用 V0.7 的数据库、模型和 TLS 配置。通过部署维护者管理的环境文件设置下列参数，数据库连接需要建表权限。集成部署在每套环境内共用 PostgreSQL 和 `DATABASE_URL`。保持 `QA_DATABASE_URL` 未设置。Windows 集成工作区的本地环境连接 `127.0.0.1:15432/nanhang_preflight_dev`，服务器连接 Compose 的 `postgres` 服务。数据库已启用 `vector`，首版检索仍采用词项与精确余弦排序。

| 配置来源 | 字段及用途 |
|---|---|
| `qa-api.env` | `QA_SERVICE_TOKEN` 用于后端调用算法问答接口。`QA_PROVIDER_TOKEN` 是独立的业务接口凭证，用于识别误传的凭证。`QA_FILE_ORIGIN` 指定 HTTPS 原件服务的源地址，不带路径。按需配置 `QA_TURN_TIMEOUT_SECONDS` |
| `qa-worker.env` | `QA_PROVIDER_BASE_URL` 指向业务提供 FAQ 快照和接收状态通知的 HTTPS 源地址。填写 `QA_PROVIDER_TOKEN`、`QA_FILE_ORIGIN` 和按需使用的 `QA_FILE_TOKEN`，其中 `QA_PROVIDER_TOKEN` 和 `QA_FILE_ORIGIN` 与 API 侧配置一致 |
| `qa-worker.env` | `QA_DOCREADER_ADDRESS` 使用 QA Worker 能访问的私网 gRPC `host:port`，`QA_DOCREADER_ENGINE` 选择已验证的解析引擎。PDF 解析器须返回物理页码，出入站服务由部署配置限制 |
| `qa-worker.env` | 可选的 `QA_EMBEDDING_BASE_URL`、`QA_EMBEDDING_NAME` 和 `QA_EMBEDDING_API_KEY` 应配套填写，使用获准的 Embedding 服务。替换模型后重新索引文档版本 |
| `model.env` | QA Worker 和 SOP Worker 使用同一套模型配置约定。连接、模型和推理选项按部署准备 |

问答、SOP、业务提供方使用各自的 Bearer。预览引用沿用提交时保存的版本地址，应在引用保留期内可用。原件下载服务与业务回调服务分别鉴权。模型回答只接收必要的上下文、候选原文和分块 ID，引用地址与原件定位由算法组装。服务侧内网 CA 如有需要，可放入运行目录的 `qa-ca` 子目录，通过 `QA_PROVIDER_CA_FILE` 指定容器内 `/run/qa-ca` 下的文件。

已有的 V0.7 Compose 配置可通过问答配置文件扩展。`qa-migrate` 在启动时建表，`qa-worker` 启动 FAQ、入库、问答和回调循环。DocReader 由部署环境提供。启用 PDF 入库前，用合成 PDF 验证 gRPC 返回物理页码。服务器现有 `WeKnora-docreader` 用合成 Word 验证通过，合成 PDF 缺少物理页码。[Compose 配置](../../../compose.qa.yaml)

```bash
runtime=/data/caoke/.nanhang-sop-v07
. "$runtime/primary-overlay.env"
compose=(docker compose --env-file "$runtime/deploy.env" -f compose.v07.yaml -f compose.pgvector.yaml -f compose.qa.yaml -f compose.primary.yaml)
"${compose[@]}" ps api worker sender
# 配齐业务后端、文件服务和 DocReader 后启动问答 Worker。
"${compose[@]}" up -d qa-worker
"${compose[@]}" ps -a
```

在本地直接启动时，先执行 `uv sync --locked`，再在加载部署配置的终端执行以下命令。API、QA Worker 和 SOP Worker 分别运行。`GET /healthz` 反映 SOP 数据库状态。问答可用状态通过实际联想及问答轮次确认。

```bash
uv run --locked python -m preflight_ai.app.v07_worker --init-db
uv run --locked python -m preflight_ai.app.qa_worker --init-db
```

```bash
QA_ENABLED=true uv run --locked uvicorn preflight_ai.app.v07_api:create_app --factory --host 127.0.0.1 --port 18118 --no-access-log
uv run --locked python -m preflight_ai.app.qa_worker
uv run --locked python -m preflight_ai.app.v07_worker
```

## 首版范围与联调

- 检索使用 PostgreSQL 保存词项、原文定位和可选向量。首版对选定版本做词项匹配和精确余弦排序，暂无 `pgvector` 索引或独立 Reranker。词项与向量候选合并去重，每次最多返回 8 个分块。问答内最多追加一次检索。
- TXT 和 Markdown 记录原始行号。Word 通过 DocReader 正文和原文摘录定位。PDF 缺少可验证的物理页码时报告解析失败。跨页表格、真实文档召回质量以及业务页面跳转需按验收样本核对。
- 联调顺序为 FAQ 快照和联想、问答事件重放、文档提交及业务回调、引用定位和停用。真实业务测试需要业务后端提供有效快照、测试文件和可用的版本预览地址。

全仓验证使用 `uv run --locked pytest -q`。设置 `QA_TEST_INDEX_DATABASE_URL` 可在允许创建临时 schema 的 PostgreSQL 上重跑知识与统一 API 用例。SOP 的 PostgreSQL 恢复测试使用 `SOP_V07_TEST_POSTGRES`。[实施与验证记录](../../ai-work/tasks/qa-stable-implementation.md)
