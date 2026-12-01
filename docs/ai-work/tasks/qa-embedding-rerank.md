# QA 可选向量与重排接入

## 背景与已确认决定（2026-12-01）

- dev 与测试环境获准调用公网 Embedding 和 Reranker。生产环境不保证提供，两者都保持可选，缺失或故障时问答照常完成。远期可能转向 PageIndex 加 Agentic RAG，本轮不展开。
- 模型取 `Qwen/Qwen3-Embedding-4B`（1024 维）和 `Qwen/Qwen3-Reranker-4B`。服务地址允许 HTTP，出网不经代理。
- 测试环境由独立 Agent 维护。本会话只读查询 18117 的数据库与状态，不改配置、不重启、不执行补向量。

## 计划

1. 基线：默认环境全仓 pytest；只读盘点 18117 的 QA 索引与 Worker 配置。
2. Embedding：地址放开 HTTP，出站请求不读代理环境变量，新增 `QA_EMBEDDING_DIMENSIONS` 并写入向量标识。入库时向量失败按纯词项完成，查询时向量失败回退词项检索。
3. 补向量：`qa_worker --backfill-embeddings` 为未删除文档的当前或最新已完成版本补算向量，不改切片、引文、解析状态与回调。
4. Reranker：`QA_RERANK_*` 三项配套，对 RRF 前 24 个候选重排后取 8。未配置或调用失败时结果与现行融合一致。
5. 文档与验证：更新运行说明、设计、接口错误码说明和 18117 现状；跑默认与 PostgreSQL 全仓回归和前端测试；记录真实服务调用情况与交接步骤。

## 基线

- `uv sync --locked` 成功。`uv run --locked pytest -q -rs` 为 575 passed、11 skipped，跳过项为 DocReader 与 SOP PostgreSQL 开关。
- 18117 只读核验（`BEGIN READ ONLY` 查询共享库，容器只看名称、镜像和变量名）：服务器检出 `test` @ `f3755a6`。api 镜像 `shared-ingress-f3755a6`，qa-worker 镜像 `qa-http-1f9ca2c`，后者没有 `QA_EMBEDDING_*`、`QA_RERANK_*` 和代理变量。QA 索引有 6 份文档，其中 1 份启用（DOCX，8 片），4 份已删除，1 份探针解析失败。5 个已完成版本均无向量，回调全部送达。qa-worker 容器不经代理访问 SiliconFlow 返回 401（未带凭证），说明出网可直连。

## 实施

- 地址与直连：`QA_EMBEDDING_BASE_URL`、`QA_RERANK_BASE_URL` 接受 HTTP 或 HTTPS，两个客户端都不读代理变量、不跟随跳转。删除只在此处使用的 `https_url`。[Worker 装配](../../../src/preflight_ai/app/qa_worker.py) · [重排适配](../../../src/preflight_ai/platform/qa_rerank.py)
- 维度：新增 `QA_EMBEDDING_DIMENSIONS`，请求携带 `dimensions`，返回长度不符视为本次调用失败。设置维度时向量标识为 `<地址>|<模型>|<维度>`，未设置时沿用原来的 `<地址>|<模型>`。
- 降级：入库时向量失败，版本按纯词项完成并回调 `completed`，原行为是 `INDEX_FAILED`。查询时向量失败只用词项路，原行为是整轮 `RETRIEVAL_FAILED`。数据库故障的错误码不变。单次请求超时由 `QA_EMBEDDING_TIMEOUT_SECONDS`（默认 15 秒）和 `QA_RERANK_TIMEOUT_SECONDS`（默认 10 秒）单独控制，不沿用 `MODEL_TIMEOUT_SECONDS`。18117 上后者为 45 秒，若沿用，服务挂起时一轮的两次检索最多多等 180 秒，超过 90 秒的轮次时限；单独超时后最多多等 50 秒。[检索与入库](../../../src/preflight_ai/modules/qa/knowledge.py)
- 补向量：`python -m preflight_ai.app.qa_worker --backfill-embeddings` 处理未删除文档的当前检索版本和最新已完成版本中缺少向量或标识不同的版本。写入前在事务内核对状态和原标识，只更新切片向量与版本的向量参数，切片、引文、解析状态和回调队列不变。输出 JSON 计数，有失败版本时退出码为 1。[索引存储](../../../src/preflight_ai/platform/qa_index_store.py)
- 重排：新增 `QA_RERANK_*` 三项。配置后每路取 24 块，RRF 融合后的前 24 块交重排服务，按分数取 8 块，同分保持融合顺序。服务失败或返回缺项、重复、非有限分数时，使用每路前 8 块的融合结果，与未配置时逐项相同。
- 文档：[接口](../../modules/qa/api.md)的 `RETRIEVAL_FAILED` 说明改为降级口径，OpenAPI 枚举和 SSE 字段不变。[运行说明](../../modules/qa/runbook.md)新增「可选向量与重排」，[设计](../../modules/qa/design.md)同步组件图、检索图和检索表。已确认决定写入[项目记忆](../memory/sop-boundaries.md)。
- 18117 现状：接口、运行说明和设计中「18117 仍为 0.7.3」的表述改为已切换到 0.8.0 并完成接口连通测试。运行说明补记 QA Worker 使用的专用 DocReader 实例，补丁标记按只读检查确认。[共享凭证记录](qa-shared-ingress-test.md)最后一项按项目方告知勾选。

## 验证

| 结论类别 | 命令或入口 | 结果 |
|---|---|---|
| 回放，默认环境 | `uv run --locked pytest -q -rs` | 591 passed、11 skipped，比基线多 16 项新用例，跳过项同基线 |
| 回放，本机 PostgreSQL | 进程环境注入 `QA_TEST_INDEX_DATABASE_URL`、`SOP_V07_TEST_POSTGRES` 后运行同一命令 | 599 passed、3 skipped，跳过项只剩 3 个需要真实 DocReader 的用例（本机物理页解析器 `127.0.0.1:15122` 未运行） |
| 回放，前端 | `node --test tools/qa_workbench/*.test.mjs` | 17 passed |
| 文档 | `node .runtime/qa-design-mermaid/verify.mjs`、`git diff --check` | 53 个相对链接存在，七张 Mermaid 图都渲染出有效尺寸。脚本末尾的图类型断言期望 `sequenceDiagram`、`erDiagram`，当前 Mermaid 返回 `sequence`、`er`，属脚本自身问题，未改。diff 检查通过 |
| 真实服务调用，合成样本 | 本机私有脚本 `.runtime/qa_embed_rerank_live.py`，HTTPS 直连 SiliconFlow，key 从本机 magpie 配置读入进程 | 见下方前两条 |
| 真实模型问答，合成样本 | 同一脚本加 `--with-model`，回答模型为根工作树 `.env` 的 `deepseek/deepseek-flash` | 见下方第三条 |

新增用例：`tests/test_qa_model_services.py` 用回环 HTTP 服务验证代理变量被忽略、不跟随跳转、请求体与鉴权头、维度绑定、配置须配套、重排结果校验和补向量命令。`tests/test_qa_knowledge.py` 覆盖入库向量失败保留词项索引、查询向量失败回退、重排候选池与失败回退，以及补向量幂等且不产生作业和回调。

- 补向量：12 片的合成 TXT 版本 1 次请求完成，耗时 0.37 秒，重复执行处理 0 个。入库路径同样写入 1024 维，标识为 `https://api.siliconflow.cn/v1|Qwen/Qwen3-Embedding-4B|1024`。单片 1024 维向量的 JSON 约 22.8 KB。
- 检索：4 个合成问法中，「两位机长能不能吃一样的饭？」与目标句没有共同词项，词项路未召回，向量路和重排后均排第 1。其余 3 问在三种配置下都排第 1。重排每次增加约 0.1 到 1.0 秒。两个服务改用无效 key 时，4 问结果都与纯词项结果相同。
- 问答：同一索引开启向量与重排，跑 6 轮。精确 FAQ 返回 `faq_answered`。4 个文档问法 1 个 `supported`、3 个 `partially_supported`，引文都是目标原句且行号正确，其中无共同词项的问法靠向量路召回。资料外问题返回 `unsupported`。文档问答单轮 2.5 到 11.2 秒，同一请求重读的事件帧一致。样本只有几条，不构成召回或答案质量评测。

## 18117 交接（由测试环境 Agent 执行）

1. 部署含本提交的镜像。当前 qa-worker 镜像 `nanhang-sop-primary:qa-http-1f9ca2c` 不含本改动。
2. qa-worker 的 QA 变量实际来自发布目录 `releases/1f9ca2c…/qa-release-worker.env`，运行目录下的 `qa-worker.env` 不含变量定义。在实际加载的文件中写入 `QA_EMBEDDING_*`（含 `QA_EMBEDDING_DIMENSIONS=1024`）和 `QA_RERANK_*`，HTTP 与 HTTPS 地址均可。
3. 重启 qa-worker 后执行补向量命令。按当前库存，范围是 1 个启用的 DOCX 版本（8 片），4 份已删除文档和 1 个失败探针不在范围内。
4. 核对该版本 `embedding_id` 以 `|1024` 结尾、`dimensions=1024`，`qa_index_outbox` 没有新增行。再发一轮问答，Worker 日志不应出现 `embedding unavailable` 或 `reranker unavailable`。
5. 回滚时移除 `QA_EMBEDDING_*`、`QA_RERANK_*` 并重启，检索回到纯词项，已写入的向量不再参与。

## 未验证项与下一步

- 18117 的部署、补向量和线上问答尚未执行。生产环境不配置向量与重排时的行为只由自动回归覆盖。
- 带凭证的调用只走了 HTTPS。SiliconFlow 的 HTTP 端口在不带凭证时返回 401 且不跳转，带凭证的 HTTP 调用未测。
- 召回与答案质量、时延压测、JSON 向量在大语料下全量扫描的耗时均未评测。
- 无共同词项的同义 FAQ 仍可能漏召回，留待后续评测。若转向 PageIndex 加 Agentic RAG，向量与重排可保持关闭。
- 未覆盖项自带句末标点时正文拼成「。；」的既有问题已修复，回归用例为 `tests/test_qa_turns.py` 的 `test_uncovered_points_are_listed_without_their_own_end_punctuation`。
