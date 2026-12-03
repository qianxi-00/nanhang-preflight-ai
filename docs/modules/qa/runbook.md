# 问答与 SOP / 纪要集成版运行说明

18117 的 FastAPI 入口同时承载 V0.8 新会议、历史会议和在线问答。问答按需启用，独立运行 QA Worker，使用自己的会话、入库、回调和事件表。业务后端仍负责 FAQ 管理、文档上传、权限和预览。SSE 帧在持久化后发送，业务可用相同请求体重新连接并从头读取原轮次。[问答契约](api.md) · [SOP 运行手册](../sop_review/demo-runbook.md)

**本分支实现 QA 0.8.0**。业务主动推送 FAQ 和文件操作，算法维护可检索版本并向业务回传文件进度。18117 自 2026-11-30 起运行 QA 0.8.0（`1f9ca2c`），问答与 SOP 共用入站凭证（`f3755a6`），同一端口接受 HTTP 和 HTTPS。存量切换和本机验证步骤见下。

## 0.8.0 运行配置

沿用 V0.7 的数据库和模型配置。QA 内网联调使用 HTTP，已有 HTTPS 的环境可沿用其证书配置。通过部署维护者管理的环境文件设置下列参数，数据库连接需要建表权限。集成部署在每套环境内共用 PostgreSQL 和 `DATABASE_URL`。保持 `QA_DATABASE_URL` 未设置。Windows 集成工作区的本地环境连接 `127.0.0.1:15432/nanhang_preflight_dev`，服务器连接 Compose 的 `postgres` 服务。数据库已启用 `vector`，首版检索仍采用词项与精确余弦排序。

| 配置来源 | 字段及用途 |
|---|---|
| `qa-api.env` | `QA_SERVICE_TOKEN` 默认用于后端调用算法问答接口。只有受控的共享凭证部署才设 `QA_SHARE_SOP_INGRESS_TOKEN=true`，此时问答 API 改为只接受 `SERVICE_TOKEN`，`QA_SERVICE_TOKEN` 不再参与入站鉴权。`QA_PROVIDER_TOKEN` 仍是出站业务接口凭证，不能当作入站 token。`QA_FILE_ORIGIN` 指定 HTTP 或 HTTPS 原件服务的源地址，仅含协议、主机和端口，如 `http://files.example.com:8080`。`QA_TURN_TIMEOUT_SECONDS` 从提交时刻起算，包含排队时间 |
| `qa-worker.env` | `QA_PROVIDER_BASE_URL` 指向业务接收文件状态通知的 HTTP 或 HTTPS 源地址，如 `http://business.example.com:8081`。填写 `QA_PROVIDER_TOKEN`、`QA_FILE_ORIGIN` 和按需使用的 `QA_FILE_TOKEN`，其中 `QA_PROVIDER_TOKEN` 和 `QA_FILE_ORIGIN` 与 API 侧配置一致。`QA_TURN_CONCURRENCY` 控制问答循环数，默认 4，范围 1–8，入库与回调另各一个循环；多副本部署需结合模型网关与数据库连接上限设定 |
| `qa`（`config.yaml`） | 非敏感参数统一由 `config.yaml` 的 `qa` 节配置：默认留空 `qa.docreader.address`（即 `QA_DOCREADER_ADDRESS` 非必需）启用本地无 OCR 解析器（PDF 用 `pymupdf`，DOCX 用标准库 XML 含嵌套表/`w:sdt`，TXT/MD 线性计算行号且 MD 表格自动重复表头）；`chunk_max_chars=1000`、`chunk_overlap_chars=100`、`retrieval_top_k=10`、`file_max_bytes=100000000`（100 MB）、`file_timeout_seconds=300`。单文件切片上限 `_MAX_CHUNKS=4096`，DOCX `word/document.xml` 解压上限 `128 MiB`（压缩比上限 `200`，实测手册 `19,034,070` 字节 / `compress_size=1,804,137` / `ratio=10.55`），扫描件 PDF、`.doc`（无外部服务时）及超限文件均直接返回中文 `PARSE_FAILED`。仅当显式配置私网 gRPC `QA_DOCREADER_ADDRESS` 时才调用外部 DocReader |
| `qa-worker.env` | 可选的 `QA_EMBEDDING_BASE_URL`、`QA_EMBEDDING_NAME`、`QA_EMBEDDING_API_KEY` 三项配套填写，`QA_EMBEDDING_DIMENSIONS` 指定输出维度。可选的 `QA_RERANK_BASE_URL`、`QA_RERANK_NAME`、`QA_RERANK_API_KEY` 同样配套填写。两类服务都使用获准的 HTTP 或 HTTPS 地址，直连、不读代理变量、不跟随跳转。`QA_EMBEDDING_TIMEOUT_SECONDS`（默认 15）和 `QA_RERANK_TIMEOUT_SECONDS`（默认 10）限制单次请求，超时按降级处理。配置和降级规则见下文「可选向量与重排」 |
| `model.env` | QA Worker 和 SOP Worker 使用同一套模型配置约定。连接、模型和推理选项按部署准备 |

问答与 SOP 入站默认使用各自 Bearer；只有明确启用共享凭证模式时，二者才共同使用 `SERVICE_TOKEN`。业务提供方的回调仍使用 `QA_PROVIDER_TOKEN`。预览引用沿用提交时保存的版本地址，应在引用保留期内可用。原件下载服务与业务回调服务分别鉴权。模型回答只接收必要的上下文、候选原文和分块 ID，引用地址与原件定位由算法组装。服务侧内网 CA 如有需要，可放入运行目录的 `qa-ca` 子目录，通过 `QA_PROVIDER_CA_FILE` 指定容器内 `/run/qa-ca` 下的文件。

已有的 V0.7 Compose 配置可通过问答配置文件扩展。`qa-migrate` 调用 `--init-db` 建立新库所需的 QA 表，已有 0.7.3 数据的库须先执行下文的 003 迁移。`qa-worker` 运行入库、问答和回调循环。默认情况下无需部署 WeKnora 或设置 `QA_DOCREADER_ADDRESS`，本地无 OCR 解析器直接支持可复制文本 PDF、DOCX、TXT、Markdown（仅可选启用外部 DocReader 时才需验证 gRPC 物理页码；`192.168.16.69:18117` 上旧 `nanhang-qa-reader-091-1f9ca2c` 容器已停用）。[Compose 配置](../../../compose.qa.yaml)
统一开发版本通过 `config.yaml` 的 `model.backend` 选择文本中间层（支持 `hiagent_workflow`、`openai`、`dify_workflow`）。配置及版本冻结约束见 [运行配置说明](../sop_review/demo-runbook.md)。Embedding 与 Reranker 分别通过 `qa.embedding.*` / `qa.rerank.*`（及对应 API Key）直连，独立于文本后端；没有配置则保持 `jieba` + BM25（含 `section`/`clause` 加权）词项检索，不增加向量工作流。切换文本后端须先停止认领并处理在途任务，再有序重启 Worker，不支持热切换或自动回退。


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
uv run --locked python -m preflight_ai.app.qa_worker --init-db
```

```bash
QA_ENABLED=true uv run --locked uvicorn preflight_ai.app.v07_api:create_app --factory --host 127.0.0.1 --port 18118 --no-access-log
uv run --locked python -m preflight_ai.app.qa_worker
uv run --locked python -m preflight_ai.app.v07_worker
```

索引作业在下载、解析及向量请求进行期间按租约三分之一心跳续租，步骤间再次检查归属，单步超过租约也不会反复重领并堵塞后续文档。文件服务超时、限流及部分 5xx，或 DocReader 暂不可用等瞬时故障会保持 `processing`，按 30、60、120 秒延迟最多重试三次，耗尽后回调失败；内容和格式错误直接失败。回调持续重试直到业务返回 `204`，失败日志带文档 ID、内容版本、状态、次数及异常类，第三次起为 ERROR。日志不含异常消息、原文或凭证。Worker 连续步骤异常按 1、2、4、8、16、32、60 秒退避，正常执行后复位。

## 首版范围与联调

- 检索使用 PostgreSQL 保存词项、原文定位和可选向量。词项召回采用 `jieba` 分词 + BM25 精排（含 `section`/`clause` 元数据加权），可选与向量候选按排名融合去重，每次默认最多返回 `retrieval_top_k=10` 个分块；配置 Reranker 时先取融合后的前 24 块重排，再取前 `retrieval_top_k` 块。问答内最多追加一次检索。引文校验严格要求模糊匹配的句窗包含引文中的全部数字 token 与否定词。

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
- TXT 和 Markdown 记录原始行号；本地 `_text_chunks` 对 Markdown 表格拆分自动重复表头（远端 `QA_DOCREADER_ADDRESS` gRPC 路径表头重复行为保持原样）。DOCX 由本地 XML 解析（支持嵌套表格与 `w:sdt`），PDF 由 `pymupdf` 提取纯文本与物理页码；扫描件 PDF 与无外部服务时的 `.doc` 直接返回中文 `PARSE_FAILED`。跨页表格、真实文档召回质量以及业务页面跳转需按验收样本核对。
- **升级重推提示**：索引分词从早期单字/双字切换为 `jieba` 分词、切片上限调整为 `1000` 字符，已运行旧版本的部署在升级后应通过业务端重新推送存量文档，刷新 `terms` 索引与切片粒度。
- **许可与残余风险提示**：`pymupdf` 采用 AGPL-3.0 双许可协议，对外商业或生产正式交付前须确认法务/商业授权；若需使用可选外部 WeKnora v0.9.1 DocReader，可继续参考[物理页与 PDF 列表引文补丁](../../../tools/weknora-v0.9.1-qa-pdf.patch)（基于 `71c32af9273482e0dad013d0e3bea2f4d719516c`、OpenDataLoader PDF `2.4.7`），并通过 `QA_TEST_DOCREADER_ADDRESS=<本机 gRPC 地址> uv run --locked pytest -q tests/test_qa_weknora_pdf.py` 单独回归。旧轮 SSE 按原样重放。已入库文档如需更新引文，由业务提交新的不可变版本并等待入库完成。
- 联调顺序为 FAQ 与文件推送、存量对账、联想与标准答案、文件进度回传、文档问答、版本预览和停用后的历史重放。业务端需要准备同一时点的全量清单、按内容版本可访问的原件，以及接收进度的测试回调。

全仓验证使用 `uv run --locked pytest -q`。设置 `QA_TEST_INDEX_DATABASE_URL` 可在允许创建临时 schema 的 PostgreSQL 上重跑知识与统一 API 用例。SOP 的 PostgreSQL 恢复测试使用 `SOP_V07_TEST_POSTGRES`。[实施与验证记录](../../ai-work/tasks/qa-stable-implementation.md)

### 合成资料的真实模型端到端检查

在已注入获准模型配置的进程中运行下列命令。`QA_TEST_INDEX_DATABASE_URL` 必须显式指向本机 PostgreSQL 测试库，账号允许创建和删除临时 schema；检查结束会清理本次 schema。生成模型使用 `MODEL_BASE_URL`、`MODEL_NAME` 和 `MODEL_API_KEY`，同时配置上文完整的 Embedding、Reranker 三项及 1024 维。检查会把自带合成资料发给这三类模型，并在回环地址启动临时业务接收器和 QA HTTP 服务，不读取业务原件或连接测试部署。

```powershell
uv run --no-env-file --locked python -m evals.qa.live_smoke --parallel 4
```

该检查经过真实 HTTP、Worker 和 PostgreSQL，验证推送与回调、FAQ、补向量幂等、并发问答、逐字引文、无依据回答、同址改名、换件、停用与删除后的历史重放。可加 `--output <本地报告路径>` 保存不含凭证的 JSON 汇总。它不覆盖 PDF、系统质量评测或容量验收。结构化生成模型的锁等待、探测和生成共享总预算，HTTP 收包到期会被取消；不会因持续慢速分片不断重置总预算。

## 本机问答调试台

在仓库根目录运行以下命令，然后打开 [本机调试台](http://127.0.0.1:18120/)。

```bash
uv sync --locked
uv run --locked python -m tools.qa_workbench
```

直接输入问题并发送。服务先匹配标准 FAQ，未命中再检索本轮已启用且有可用内容版本的文档。输入时，页面从已载入的有效标准问题中筛选最多五个候选，点击候选即发送。问答内部在有指代或需要补查时才改写查询。回答附版本及引文，可点出处展开对应切片。每轮的 SSE 和重放操作在「技术详情」中。

默认启动的是合成演示库。要使用已导入的本机资料，给服务端设置 `QA_WORKBENCH_LIBRARY_URL`，指向本机 QA 数据库和 schema。首页会自动从该库提问。「文档知识库」打开 `/library`，可查看文档和原文切片。问答复用正式检索、引文校验及 SSE 链路。本机摘录器只返回能从原文定位的回答。复杂推理、语义 FAQ 和生成质量需在获准的模型环境另验。问答会话保存在进程内，重启后清空，持久库中的文档和切片保留。

要测试入库，再设置 `QA_WORKBENCH_UPLOAD_DIR` 为本机专用原件目录（默认走本地无 OCR 解析器；仅需测试外部解析器时才设 `QA_WORKBENCH_DOCREADER_ADDRESS`）。使用已初始化的 QA 0.8.0 库，PostgreSQL 连接要明确指定专用 schema。进入「文档知识库 → 新增文档」，选择文件并填写分类，保存后等列表显示「解析成功、已启用」，再回首页提问。支持 PDF、DOCX、TXT、Markdown，单件上限 100 MB（`qa.file_max_bytes`）。列表支持筛选、查看切片、改名及分类、替换、启用、停用、删除。只改元数据沿用原切片，换件按新的内容版本解析。解析与启停分栏显示，有文档在解析时列表会自动刷新。停用立即作用于新轮次。

工作台作业使用保留原件源 `https://qa-workbench-originals.invalid`，正式 Worker 的索引及回调认领、问答检索和补向量范围均排除该源，工作台仍按本机原件目录前缀认领自己的作业，并允许本机问答检索调试文档。管理入口只允许修改当前原件目录内且对象键有效的文档；其他来源只读，修改请求返回 `403`。专用库或 schema 的测试要求继续适用，隔离规则不作为共库运行许可。PostgreSQL 读写连接不继承 `PGHOSTADDR` 或 `PGPORT` 来选择目标；省略端口固定为 5432，其他本机端口须写入连接串。

可在本机环境中设置 `QA_SERVICE_TOKEN` 后，运行 `uv run --locked python -m tools.qa_workbench --upstream <QA服务源地址>`。内部 CA 可用 `--ca-file <证书文件>`。联调模式只调用问答和联想。文档全量状态需从业务管理端或入库通知查看，调试台显示本轮检索回执，并用返回的版本预览地址定位 PDF 物理页。联调地址和凭证使用获准的测试环境。详见[调试台实施与验收记录](../../ai-work/tasks/qa-debug-workbench.md)。

## QA 0.8.0 切换与验收

### 新库首次发布

1. 在新库执行上文的 `--init-db`，业务按同一截止时点推送 FAQ 和文件，逐条核对成功回执。两个推送入口默认接受最多 1 MiB 的 UTF-8 JSON（`QA_SYNC_MAX_BYTES`）。超限整批返回 `422 INVALID_REQUEST` 并在 `message` 给出字节上限。按 ID 保持顺序拆批即可重发。
2. 业务准备对账清单。`faqs` 每项包含 `faq_id`、`content_version` 和布尔值 `enabled`。`documents` 每项包含 `document_id`、`content_version` 和 `enabled`。两组都包含停用项。比如文件 `create v1 → enable v2` 对账为 `content_version: v1`、`enabled: true`。
3. 用 `uv run --locked python -m tools.qa_confirm_faq --postgres-schema <目标schema> --manifest <清单路径>` 核对 ID、内容版本及启停，连接从 `QA_MIGRATION_DATABASE_URL` 获取。核对通过后，在同一命令上加 `--confirm <返回的confirmation>` 发布。空 FAQ 清单还须加 `--confirm-empty`。首次确认前，联想返回 `503`，问答终帧给出 `KNOWLEDGE_NOT_READY`。SQLite 副本用 `--sqlite-copy <数据库路径>` 指定目标。

### 从 0.7.3 迁移

在仓库根目录运行 `tools.qa_migrate`，依次执行 `inventory`、`plan`、`apply` 和 `reconcile`。先在副本演练，每步核对同一清单和显式目标。[003 迁移命令与清单字段](migration-003.md)

1. 双方约定同一业务时点。业务导出该时点的全量 FAQ、文件（含停用项）、真实启停状态、文件分类及固定版本原件地址，后续变更在业务事务中登记待发记录。算法盘点 FAQ 快照、各文档的内容版本和检索指针、在途作业、待确认回调及历史轮次引用。两端做可恢复的备份。
2. 登记每个存量 ID 的起始操作版本、当前内容版本和旧内容版本到不可变原件／FAQ 的映射。保留轮次使用的 ETag 快照、切片、原件定位和 SSE 帧。预留所有已用于历史引用的版本号；即使旧版本不连续或格式不同，也不能映射到另一份内容。全新 ID 从 `create v1` 开始。存量先登记仅用于初始化的期望版本，起点取高于该 ID 所有已用数字版本的序号，并保留非数字历史版本的原值。业务为清单中的创建及按需启用操作预留连续版本，切换期间的第一条增量紧接其后。缺少业务确认的分类、原件版本或映射时列为差异，由业务补全。
3. 关闭旧写入口。停止 0.7.3 的启动与定时快照写入、旧文档 PUT/DELETE 及旧 worker 的写入，核对已领未结作业和未确认回调，记录迁移后的承接版本及送达状态。对能证明内容一致且索引就绪的存量复用原切片和索引；新原件或缺少成功索引的待建内容按目标流程入队。旧轮次仍可从已保存的输入和事件恢复。
4. 业务按清单分批推送，逐条核对 `ok`，按各 ID 的顺序恢复启停。按同一时点核对数量、ID、操作／内容版本、启停及可检索版本，双方显式登记初始化完成（空清单也要确认）。随后从清单时点按 ID 顺序补送业务 outbox 中的增量，遇 `retry` 先补期望版本，遇 `error` 纠正尚未受理的项。
5. 用新请求验证新 FAQ／文档可见性，用切换前的原请求核对 SSE、内容版本和预览定位。对账有差异时暂停新推送出队，保留业务增量与两端回执，从最后确认的业务时点和各 ID 版本核对补齐。恢复任何旧写入前先停新写入，并对齐已确认的变更。

### 目标联调用例

使用合成 FAQ 和可按版本预览的测试文件。对下载、解析、切片、Embedding、索引作业及状态通知分别计数，比较操作前后的增量。

| 场景 | 通过条件 |
|---|---|
| 逐条受理与并发重发 | 同一批 `create v1 → enable v2`、混入一项非法载荷，回执顺序与请求一致。并发同版同载只写一次，同版异载报 `error`。越号报 `retry` 及正确 `expected_version`，补齐后受理。重启再发旧成功项仍返回原 `ok` |
| 文件元数据 | `create/update` 分别漏传或传全空白的 `file_name`、`file_url`、`category`，该项 `error` 且不占版本。对已完成文件分别只改名、只改分类、两者同改，三种更新均完整传这三个字段且 URL 相同。每次只推进操作版本，保留内容版本、切片 ID、检索指针和启停。新增下载、解析、切片、向量化、索引作业和进度通知次数**均为 0** |
| 在途改名或改类 | 先启用文档，暂停在途解析，完整推送同一 URL 的元数据更新，再恢复原作业。作业数仍为 1，按原件实际格式处理，回调仍指向原内容版本。索引成功后，新问答引用该内容版本和更新后的展示名。重复回执和回调不触发新作业 |
| 换件、启停和删除 | 更换 URL 后建立一个新内容版本，继承启停。验证成功原子切换、失败保留旧成功版、停用立即清空可见版本、再启用只取最新内容。停用后收到当前内容终态只更新解析状态；删除或再次换件后，迟到任务不能复活旧索引 |
| 回调与历史引用 | 业务设置 `pending`，算法依内容版发送 `processing` 及 `completed` 或 `failed`。模拟回执丢失，重启后仅重发同一通知；终态后到达的 `processing`、重复／删除／已替换版本通知均获 `204` 且保留当前展示。改名、换件、停用或删除后，已完成轮次原请求仍逐帧重放原标题、引文和定位，业务按所引内容版授权预览 |

0.8.0 的本机实测覆盖推送、问答、迁移、合成业务回调及真实 PDF 解析。真实业务的截止时点、下载鉴权、进度回写和授权预览需在服务端切换时联调。[本轮实施与验证记录](../../ai-work/tasks/qa-v08-runtime.md)
