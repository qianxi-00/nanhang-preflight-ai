# 问答与 SOP / 纪要集成版运行说明

18117 的 FastAPI 入口同时承载 V0.8 新会议、历史会议和在线问答。问答按需启用，独立运行 QA Worker，使用自己的会话、入库、回调和事件表。业务后端仍负责 FAQ 管理、文档上传、权限和预览。SSE 帧在持久化后发送，业务可用相同请求体重新连接并从头读取原轮次。[问答契约](api.md) · [SOP 运行手册](../sop_review/demo-runbook.md)

**本分支实现 QA 0.8.0**。业务主动推送 FAQ 和文件操作，算法维护可检索版本并向业务回传文件进度。18117 自 2026-11-30 起运行 QA 0.8.0（`1f9ca2c`），问答与 SOP 共用入站凭证（`f3755a6`），同一端口接受 HTTP 和 HTTPS。存量切换和本机验证步骤见下。

## 0.8.0 运行配置（v2.0.0）

沿用统一数据库和模型配置。内网生产部署统一见 [内网生产部署手册](../../deployment/intranet-production-deploy.md)（默认内嵌 MySQL 8.0.39，支持一键切换外接 OceanBase / MySQL 8.0）。集成部署在每套环境内共用 `DATABASE_URL`（推荐 `mysql+pymysql://...?charset=utf8mb4`），保持 `QA_DATABASE_URL` 未设置。数据库无需任何外部向量插件，默认走 MySQL/OceanBase 原生倒排索引（`qa_index_postings` + `jieba` BM25），可选热启用 Embedding 时以紧凑 `MEDIUMBLOB` 存储 float32 向量。

| 配置来源 | 字段及用途 |
|---|---|
| `qa-api.env` / `.env` | `QA_SERVICE_TOKEN` 默认用于后端调用算法问答接口。生产与受控共享凭证部署设 `QA_SHARE_SOP_INGRESS_TOKEN=true`，此时问答与 SOP、风险解读统一共用 `SERVICE_TOKEN`。`QA_PROVIDER_TOKEN` 仍是出站业务接口凭证，不能当作入站 token。`QA_FILE_ORIGIN` 指定 HTTP 或 HTTPS 原件服务的源地址，仅含协议、主机和端口，如 `http://files.example.com:8080`。`QA_TURN_TIMEOUT_SECONDS` 从提交时刻起算，包含排队时间 |
| `qa-worker.env` / `.env` | `QA_PROVIDER_BASE_URL` 指向业务接收文件状态通知的 HTTP 或 HTTPS 源地址。填写 `QA_PROVIDER_TOKEN`、`QA_FILE_ORIGIN` 和按需使用的 `QA_FILE_TOKEN`。`QA_TURN_CONCURRENCY` 控制问答循环数，默认 4，范围 1–8，入库与回调另各一个循环；多副本部署需结合模型网关与数据库连接上限设定 |
| `qa`（`config.yaml`） | 非敏感参数统一由 `config.yaml` 的 `qa` 节配置：默认使用本地无 OCR 解析器（PDF 用 `pymupdf`，DOCX 用标准库 XML 含嵌套表/`w:sdt`，TXT/MD 线性计算行号且 MD 表格自动重复表头）；**`chunk_max_chars=600`、`chunk_overlap_chars=80`**、`retrieval_top_k=10`、`file_max_bytes=100000000`（100 MB）、`file_timeout_seconds=300`。单文件切片上限 `_MAX_CHUNKS=4096`，DOCX `word/document.xml` 解压上限 `128 MiB`（压缩比上限 `200`），扫描件 PDF、`.doc` 及超限文件均直接返回中文 `PARSE_FAILED` |
| `qa-worker.env` / `.env` | 可选的 `QA_EMBEDDING_BASE_URL`、`QA_EMBEDDING_NAME`、`QA_EMBEDDING_API_KEY` 三项配套填写（内网交付包默认注释关闭），`QA_EMBEDDING_DIMENSIONS` 可选指定截断维度。可选的 `QA_RERANK_BASE_URL`、`QA_RERANK_NAME`、`QA_RERANK_API_KEY` 同样配套填写。两类服务直连、不读代理变量、不跟随跳转。`QA_EMBEDDING_TIMEOUT_SECONDS`（默认 15）和 `QA_RERANK_TIMEOUT_SECONDS`（默认 10）限制单次请求，内置 3 次退避重试并支持超时降级 |
| `model.env` / `.env` | QA Worker 和 SOP Worker 使用同一套模型配置约定（主推 `hiagent_workflow`，兼容 `openai` 直连）。连接、模型和推理选项按部署准备 |

问答与 SOP 入站默认使用各自 Bearer；只有明确启用共享凭证模式时，二者才共同使用 `SERVICE_TOKEN`。业务提供方的回调仍使用 `QA_PROVIDER_TOKEN`。预览引用沿用提交时保存的版本地址，应在引用保留期内可用。原件下载服务与业务回调服务分别鉴权。模型回答只接收必要的上下文、候选原文和分块 ID，引用地址与原件定位由算法组装。服务侧内网 CA 如有需要，可放入运行目录并通过 `QA_PROVIDER_CA_FILE` 指定容器内文件路径。

已有 Compose 配置可通过 `deploy/compose.qa.yaml` 扩展。`qa-migrate` 调用 `--init-db --bootstrap-empty-faq` 幂等建立新库所需的 QA 表并在全新空库时自动发布初始空 FAQ 快照。`qa-worker` 运行入库、问答、后台向量补算和回调循环，本地无 OCR 解析器直接支持可复制文本 PDF、DOCX、TXT、Markdown。[Compose 配置](../../../deploy/compose.qa.yaml)
统一版本通过 `config.yaml` 的 `model.backend` 选择文本中间层（`hiagent_workflow` 主推，兼容 `openai`）。配置及版本冻结约束见 [运行配置说明](../sop_review/demo-runbook.md)。Embedding 与 Reranker 分别通过 `qa.embedding.*` / `qa.rerank.*`（及对应 API Key）直连，独立于文本后端；没有配置则保持 `jieba` + BM25（含 `section`/`clause` 加权）词项检索，不增加向量工作流。切换文本后端须先停止认领并处理在途任务，再有序重启 Worker，不支持热切换或自动回退。


18117 使用运行目录里的部署脚本，它固定了 Compose 文件组合、发布层镜像标签和环境文件，各层说明见 [SOP 运行手册](../sop_review/demo-runbook.md#服务器部署)。

```bash
D=/data/caoke/.nanhang-sop-v07/deploy.sh
$D ps api worker sender qa-worker ingress
# 确认配置、业务后端和文件服务就绪后启动问答 Worker（本地无 OCR 解析器无需额外 DocReader 容器）。
$D up -d --no-deps qa-worker
$D ps -a
```

在本地直接启动时，先执行 `uv sync --locked`，再在加载部署配置的终端执行以下命令。API、QA Worker 和 SOP Worker 分别运行。`GET /healthz` 反映 SOP 数据库状态。问答可用状态通过实际联想及问答轮次确认。

```bash
uv run --locked python -m preflight_ai.app.v07_worker --init-db
uv run --locked python -m preflight_ai.app.qa_worker --init-db --bootstrap-empty-faq
```

```bash
QA_ENABLED=true uv run --locked uvicorn preflight_ai.app.v07_api:create_app --factory --host 127.0.0.1 --port 18118 --no-access-log
uv run --locked python -m preflight_ai.app.qa_worker
uv run --locked python -m preflight_ai.app.v07_worker
```

索引作业在下载、解析及向量请求进行期间按租约三分之一心跳续租，步骤间再次检查归属，单步超过租约也不会反复重领并堵塞后续文档。文件服务超时、限流及部分 5xx，或 DocReader 暂不可用等瞬时故障会保持 `processing`，按 30、60、120 秒延迟最多重试三次，耗尽后回调失败；内容和格式错误直接失败。回调持续重试直到业务返回 `204`，失败日志带文档 ID、内容版本、状态、次数及异常类，第三次起为 ERROR。日志不含异常消息、原文或凭证。Worker 连续步骤异常按 1、2、4、8、16、32、60 秒退避，正常执行后复位。

## 首版范围与联调

- 检索使用 MySQL 8.0 / OceanBase（或 SQLite 本地单测）保存原生倒排词项、原文定位和可选紧凑 `MEDIUMBLOB` 向量。词项召回采用 `jieba` 分词 + BM25 精排（含 `section`/`clause` 元数据加权），可选与向量候选按排名融合去重，每次默认最多返回 `retrieval_top_k=10` 个分块；配置 Reranker 时先取融合后的前 24 块重排，再取前 `retrieval_top_k` 块。问答内最多追加一次检索。引文校验严格要求模糊匹配的句窗包含引文中的全部数字 token 与否定词。

### 可选向量与重排

dev 与测试环境可使用获准的公网服务，生产环境不保证提供，未配置时只走词项检索。测试环境的参照配置如下，凭证由环境维护者填写。HTTP 与 HTTPS 地址均可使用。

```bash
QA_EMBEDDING_BASE_URL=https://api.siliconflow.cn/v1
QA_EMBEDDING_NAME=Qwen/Qwen3-Embedding-4B
QA_EMBEDDING_DIMENSIONS=1024
QA_EMBEDDING_API_KEY=<由环境维护者填写>
QA_RERANK_BASE_URL=https://api.siliconflow.cn/v1
QA_RERANK_NAME=Qwen/Qwen3-Reranker-4B
QA_RERANK_API_KEY=<由环境维护者填写>
```

- Embedding 走 OpenAI 兼容的 `/embeddings`。设置维度时请求携带 `dimensions`，返回长度不符即视为本次调用失败。地址、模型和维度共同组成向量标识，检索只比较同一标识的向量，换任意一项都要补向量。Reranker 走 SiliconFlow／Jina 兼容的 `/rerank`，请求带 `top_n` 并关闭 `return_documents`，按 `index` 和 `relevance_score` 重排。
- 两类服务都可降级。入库时向量失败，该版本仍按词项完成、回调 `completed`。查询时向量失败跳过向量路，重排失败沿用融合排名，与未配置时结果一致，Worker 日志只记故障类别。数据库检索失败仍以 `RETRIEVAL_FAILED` 结束该轮。
- 补配置、换模型或换维度后，先重启 `qa-worker`，再检查积压并执行补向量。`--embedding-status` 输出 `{"versions": N}`，统计未删除文档的当前或最新已完成内容版本中缺少当前模型向量的版本数；按端点、模型名和维度识别，不实例化模型、不发外部请求、不修改索引或回调。它统计内容版本，可能包括暂未启用的最新已完成版本。
- `--backfill-embeddings` 为同一范围补算缺失或标识不同的向量，不改切片、引文、解析状态，也不触发回调。输出 JSON 计数，有失败版本时退出码为 1，修复后可重复执行。

```bash
"${compose[@]}" exec qa-worker python -m preflight_ai.app.qa_worker --embedding-status
"${compose[@]}" exec qa-worker python -m preflight_ai.app.qa_worker --backfill-embeddings
```
- TXT 和 Markdown 记录原始行号；本地 `_text_chunks` 对 Markdown 表格拆分自动重复表头。DOCX 由本地 XML 解析（支持嵌套表格与 `w:sdt`），PDF 由 `pymupdf` 提取纯文本与物理页码；扫描件 PDF 与 `.doc` 直接返回中文 `PARSE_FAILED`。跨页表格、真实文档召回质量以及业务页面跳转需按验收样本核对。
- **升级重推提示（v2.0.0）**：`v2.0.0` 将默认切片上限优化为 **`600` 字符**、滑窗重叠 **`80` 字符**。从旧版 `1000` 字切片升级后，存量文档仍可正常检索；如需获得更精细的 600 字条款命中精度，建议通过业务端或测试台重新推送存量文档刷新切片与倒排索引。
- **许可与残余风险提示**：`pymupdf` 采用 AGPL-3.0 双许可协议，对外商业或生产正式交付前须确认法务/商业授权。旧轮 SSE 按原样重放。已入库文档如需更新引文，由业务提交新的不可变版本并等待入库完成。
- 联调顺序为 FAQ 与文件推送、存量对账、联想与标准答案、文件进度回传、文档问答、版本预览和停用后的历史重放。业务端需要准备同一时点的全量清单、按内容版本可访问的原件，以及接收进度的测试回调。

全仓验证使用 `uv run --locked pytest -q`。[统一集成与验收记录](../../ai-work/tasks/unified-dev-integration.md)

### 合成资料的真实模型端到端检查

在已注入获准模型配置的进程中运行下列命令。`QA_TEST_INDEX_DATABASE_URL` 必须显式指向本机 PostgreSQL 测试库，账号允许创建和删除临时 schema；检查结束会清理本次 schema。生成模型使用 `MODEL_BASE_URL`、`MODEL_NAME` 和 `MODEL_API_KEY`，同时配置上文完整的 Embedding、Reranker 三项及 1024 维。检查会把自带合成资料发给这三类模型，并在回环地址启动临时业务接收器和 QA HTTP 服务，不读取业务原件或连接测试部署。

```powershell
uv run --no-env-file --locked python -m evals.qa.live_smoke --parallel 4
```

该检查经过真实 HTTP、Worker 和 PostgreSQL，验证推送与回调、FAQ、补向量幂等、并发问答、逐字引文、无依据回答、同址改名、换件、停用与删除后的历史重放。可加 `--output <本地报告路径>` 保存不含凭证的 JSON 汇总。它不覆盖 PDF、系统质量评测或容量验收。结构化生成模型的锁等待、探测和生成共享总预算，HTTP 收包到期会被取消；不会因持续慢速分片不断重置总预算。

## 统一测试控制台（18118）

离线统一控制台 `tools/test_console/`（[deploy/compose.console.yaml](../../../deploy/compose.console.yaml)，默认端口 `18118`）同时承载 **会议流程（SOP + 纪要）**、**AI 智能问答**、**AI 风险解读** 与 **HiAgent 模拟代理脱敏日志抽屉**。

- 通过 `deploy/compose.console.yaml` 与主栈叠加启动，或使用生产一体化容器 `allinone` 内置拉起；本机也可运行 `uv run --locked python -m tools.test_console`（按 `console.env` 配置 `CONSOLE_API_BASE_URL`、只读数据库连接与上传目录）。
- 问答页支持本地上传 PDF/DOCX/TXT/MD 手册、动态展示 `QA_CHUNK_MAX_CHARS`（默认 600 字）切片超限检查、FAQ 联想、增量流式 SSE 问答与引文预览，全程走正式公开接口。详见[统一测试台与独立模拟代理记录](../../ai-work/tasks/test-console-and-standalone-hiagent.md)。

## QA 0.8.0 首次初始化与验收

### 新库首次发布

1. 在新库执行 `python -m preflight_ai.app.qa_worker --init-db --bootstrap-empty-faq`（`allinone` 容器启动时自动幂等执行），自动建表并发布空 FAQ 初始快照，新库开箱即可直接上传文档并发起问答。
2. 业务按同一截止时点推送 FAQ 和文件，逐条核对成功回执。两个推送入口默认接受最多 1 MiB 的 UTF-8 JSON（`QA_SYNC_MAX_BYTES`）。超限整批返回 `422 INVALID_REQUEST` 并在 `message` 给出字节上限。按 ID 保持顺序拆批即可重发。
3. 如从历史 `v1.0.x` PostgreSQL 迁移至 `v2.0.0` MySQL / OceanBase，详见 [内网生产部署手册第 5.2 与第 6 节](../../deployment/intranet-production-deploy.md)。

### 目标联调用例

使用合成 FAQ 和可按版本预览的测试文件。对下载、解析、切片、Embedding、索引作业及状态通知分别计数，比较操作前后的增量。

| 场景 | 通过条件 |
|---|---|
| 逐条受理与并发重发 | 同一批 `create v1 → enable v2`、混入一项非法载荷，回执顺序与请求一致。并发同版同载只写一次，同版异载报 `error`。越号报 `retry` 及正确 `expected_version`，补齐后受理。重启再发旧成功项仍返回原 `ok` |
| 文件元数据 | `create/update` 分别漏传或传全空白的 `file_name`、`file_url`、`category`，该项 `error` 且不占版本。对已完成文件分别只改名、只改分类、两者同改，三种更新均完整传这三个字段且 URL 相同。每次只推进操作版本，保留内容版本、切片 ID、检索指针和启停。新增下载、解析、切片、向量化、索引作业和进度通知次数**均为 0** |
| 在途改名或改类 | 先启用文档，暂停在途解析，完整推送同一 URL 的元数据更新，再恢复原作业。作业数仍为 1，按原件实际格式处理，回调仍指向原内容版本。索引成功后，新问答引用该内容版本和更新后的展示名。重复回执和回调不触发新作业 |
| 换件、启停和删除 | 更换 URL 后建立一个新内容版本，继承启停。验证成功原子切换、失败保留旧成功版、停用立即清空可见版本、再启用只取最新内容。停用后收到当前内容终态只更新解析状态；删除或再次换件后，迟到任务不能复活旧索引 |
| 回调与历史引用 | 业务设置 `pending`，算法依内容版发送 `processing` 及 `completed` 或 `failed`。模拟回执丢失，重启后仅重发同一通知；终态后到达的 `processing`、重复／删除／已替换版本通知均获 `204` 且保留当前展示。改名、换件、停用或删除后，已完成轮次原请求仍逐帧重放原标题、引文和定位，业务按所引内容版授权预览 |

0.8.0 的本机与 69 实网实测覆盖推送、问答、迁移、合成业务回调及真实双手册无 OCR 解析。真实业务的截止时点、下载鉴权、进度回写和授权预览需在生产切换时联调。[统一集成与实网验收记录](../../ai-work/tasks/unified-dev-integration.md)
