# QA 模块代码审查（2026-12-01）

## 2026-12-02 继续收口计划

用户要求修完回归、完成详细自动回归和真实端到端测试，并保持本分支干净。本轮在当前工作树保留并接续已有补丁，验证后按主题提交；不部署或修改 18117。

- [x] 复现并修复 HTTP 应用装配回归，保留非法批次校验与成功结构检查缓存共享。
- [x] 对 `40e5053` 以来的提交及工作区做功能契约、工程约定两路独立 review，闭环确认的缺陷。
- [x] 完成默认、真实 PostgreSQL、前端回归，复核真实解析服务；使用合成文本做真实模型端到端与有界并发验证。
- [x] 更新正式文档、发现状态、交接入口和源码锚点，记录未决策略及外部依赖限制。
- [x] 按主题提交本轮开发改动，核验暂存区和工作区；原有本地客户端状态与未知目录不纳入提交。

## 2026-12-02 开发交接状态

历史交接时 HEAD 为 `13672f1`，相对本机追踪引用 `40e5053` 领先五个提交，另有 33 个已跟踪文件未提交。HTTP + gate 子集为 **2 failed、5 passed**：`qa_api.py:73` 装配时提前求值 `turns.store.engine`，轻量替身无 store，报 `AttributeError: 'Turns' object has no attribute 'store'`；前端为 **18 passed**。

用户随后要求继续修复、完整验收并提交本分支。HTTP 回归现为 **7 passed**，备用结构检查仅在合法批次执行时访问存储。本文末尾的收尾验证及更新后的 [qa-next 分支交接](../handoffs/qa-next-20261202.md)为当前交付依据，不沿用交接停点或较早 608/11 的通过数。

## 范围与方法

- 代码（`src/preflight_ai/` 下）：`app/qa_api.py`、`app/qa_worker.py`、`modules/qa/{turns,knowledge,sync}.py`、`platform/qa_{turn_store,index_store,sync_ledger,provider,docreader,rerank,migration}.py`。`tools/qa_*` 与 `tools/qa_workbench/` 由子会话审查，结论列在低优先级。
- 方法：走读调用链，用合成数据写两个本机探针（`.runtime/review_probe.py`、`.runtime/review_index_probe.py`，不入库），只读查询 18117。并发结论是按代码和实测单轮耗时推算的，没有做压测。
- 18117 历史只读盘点：问答 Worker 为 `qa-http-1f9ca2c`；库内 3 条 FAQ（0 条启用）、12 个切片、3 个轮次、0 个向量。本次收尾未重新连接或修改该环境，不能作为其当前状态。

## 本次已修

- 未覆盖项自带句末标点时正文出现「。；」：去掉各项自身的句末标点后再拼接，仅含标点的项不再把回答标成部分覆盖。修复前新用例 2 项失败，修复后通过。
- runbook 与 18117 交接删除「公网服务建议用 HTTPS」的表述，HTTP 与 HTTPS 地址均可。
- Worker 默认运行 4 个问答循环，配置范围为 1–8；每轮调用模型的超时取提交时刻起剩余的轮次时限，避免排队和迟到模型调用拖住队列（`13672f1`）。
- 文件服务和 DocReader 的临时故障按 30、60、120 秒延迟最多重试三次；内容格式或摘要错误仍直接失败。索引作业在下载、解析和向量批次之间续租，已删除或已被新版本替代的迟到作业标记为 `superseded`（`cc6c3ea`、`c368615`）。
- FAQ 同步批次只发布一次快照，并回收没有活动头或历史轮次引用的旧推送快照；FAQ、轮次和索引 JSON 使用紧凑 UTF-8 序列化。问答入口拒绝孤立代理字符，防止写库时出现 `UnicodeEncodeError`。
- API 请求路径的结构检查在通过后缓存 10 秒，FAQ 按 ETag 缓存解析结果（`6640779`）。

## 2026-12-02 收尾计划

- [x] #12：同址元数据更新同时覆盖正在服务的回退版本；新轮使用新标题，已冻结轮次和不可变原件保持原值。用真实索引与检索入口回归在途、失败换件。
- [x] #13：保留回调直到 `204` 的契约，增加可定位且不含原文、URL、凭证的失败日志；Worker 连续异常指数退避，成功后复位。用受控时钟和停止事件验证次数、间隔及恢复。
- [x] #14：Markdown 围栏内不识别标题；长段优先在句末或换行切分，并保留有限重叠，物理页和原始行号仍可逐字定位。通过 `DocReader` 入口验证。
- [x] #9、#15：迁移对账补查退役文档的不可变版本、状态、数量和水位；迁移入口核对部署文件源，固定 PostgreSQL 实际连接地址与端口，并核对实际目标。用合成旧库和连接参数验证。
- [x] #8、#15：提供缺失向量数量的只读检查；正式认领、检索和补向量排除工作台保留源，管理写操作核对原件目录归属，其他来源返回 `403`。专用测试库或 schema 仍是运行要求，未增加自动建库或自动补向量行为。
- [x] 更新正式文档、工作索引与上述发现的处理状态；执行 QA 子集、全仓与前端回归，记录未验证项。

保留期（#6）、重新启用是否恢复旧版本（#11）及停用旧写入兼容入口（#10）继续待确认；召回算法及分数阈值（#7）须有评测数据，本轮不凭空调整。用户已要求将拟集成的代码、测试及文档提交本分支，推送与 18117 部署不在本轮范围。

### 最终复核补充计划

两条独立审查分别检查工程约定与功能契约，均发现现有测试未覆盖的中风险分支，先留失败证据，再修复和复跑。

- [x] FAQ 读取与快照回收竞争：缓存未命中原子读取头与内容；新轮冻结后固定快照引用，遇到已回收快照重新取同一时点范围。
- [x] 模型预算：结构探测、探测锁等待和正式调用共享剩余预算；可取消 HTTP 限制持续慢速收包，DNS 显式共享执行器避免退出等待默认执行器；不足一秒也按实际剩余时间执行。
- [x] 索引单步超过租约：在下载、解析和向量请求进行期间也续租，保留步骤间的归属校验；心跳退出等待有界，PostgreSQL 续租限制锁等待与语句时间。
- [x] 调试数据隔离：正式检索范围、切片查询和补向量范围也排除工作台原件；本机工作台明确允许读取自己的调试数据，外来文档写操作返回 `403`。

本机 `127.0.0.1:15051` 的真实 PDF 服务对列表增加 `-`，导致两项已有保真用例失败。对照 `40e5053` 的旧适配器与本次代码，同一合成 PDF 返回完全相同的切片和物理页，确认该现象不是此次分块改动引入；不修改现有解析服务来掩盖验收差异。

## 发现

下表保留原始问题及探针证据，并明确当前状态。#1–#5、#8、#9、#12–#15 已修；#8 选择“可观测后手动处理”。#6、#7、#10、#11 为待决政策或后续评测。

| # | 原级别与问题 | 修复或保留理由 | 证据与当前主要位置 |
|---|---|---|---|
| 1 | 高：单个问答循环，排队也消耗 90 秒期限 | 已修：默认 4 循环、范围 1–8，模型按剩余轮次时间限时；仍须独立容量验收 | 原单轮 2.5–11.2 秒，只能推算 8–36 个同时到达的请求；现四路真实模型样本通过。[Worker](../../../src/preflight_ai/app/qa_worker.py#L142) |
| 2 | 中：下载/解析临时故障直接终态失败，同 URL 更新不能重新解析 | 已修：临时故障按 30/60/120 秒重试三次，格式和内容错误直接失败 | 原探针 A：解析器不可达后 v1 failed，同址 v2 只有元数据更新；现覆盖恢复与耗尽路径。[错误分支](../../../src/preflight_ai/modules/qa/knowledge.py#L257) |
| 3 | 中：长任务过租约后反复重领，阻塞后续文档 | 已修：步骤间归属校验与单步期间心跳，失效结果不能落库；心跳 join 及 PG 续租锁等待有界 | 原探针 B：0.3 秒租约、0.6 秒解析，三次处理仍 processing；现短租约、阻塞续租及真实 PG 行锁回归通过。[索引心跳](../../../src/preflight_ai/modules/qa/knowledge.py#L285) |
| 4 | 中：FAQ 每条推送复制全量快照，中文 JSON 膨胀 | 已修：按批发布，回收无活动头和轮次引用的旧推送快照，紧凑 UTF-8 JSON | 原 300 条 FAQ 产生 301 份快照、62.7 MB，当前快照 417 KB；现覆盖批次、历史引用与 GC 交错。[快照回收](../../../src/preflight_ai/platform/qa_turn_store.py#L78) |
| 5 | 中：联想、新提问与同步反复查结构、解析 FAQ | 已修：成功结构检查缓存 10 秒，失败不缓存；FAQ 按 ETag 缓存，三类入口共享检查 | 原 PG 每次 13 条语句、30.8 ms；SQLite 300 条 FAQ 联想 3.0 ms。HTTP/gate 7 项通过。[检查缓存](../../../src/preflight_ai/app/qa_worker.py#L35) |
| 6 | 中：运行库总体保留期未定 | 待负责人决定：无引用推送 FAQ 已可 GC，轮次、旧引文和退役内容暂保留，避免擅删引用依赖 | 正式契约要求引用保留，不能自行选择天数。[运行存储](../../../src/preflight_ai/platform/qa_turn_store.py) |
| 7 | 中：词项仅计命中数，向量正余弦阈值缺评测 | 保留为质量评测：不凭样本任意调整 BM25、IDF 或分数阈值，无共同词项的同义 FAQ 召回也待评测 | 原走读未做系统召回评测；本次真实模型 smoke 只证明链路。[词项检索](../../../src/preflight_ai/platform/qa_index_store.py#L349) · [融合检索](../../../src/preflight_ai/modules/qa/knowledge.py#L363) |
| 8 | 低：向量缺口不可观测，仅靠手工发现 | 已修：只读 `--embedding-status` 和幂等手动 backfill；自动补算保留为未决行为 | 验证计数 1→0、换模型后回到 1，不调用模型或修改 outbox；真实补向量与二次跳过通过。[积压计数](../../../src/preflight_ai/platform/qa_index_store.py#L384) |
| 9 | 低：退役文档 processing 无限重领，迁移漏核版本行 | 已修：永久失效任务标记 superseded；对账覆盖退役文档全部版本、状态、租约和水位 | 原探针 C 同行三次领取；新增退役版本集合/不可变字段篡改回归。[作业收尾](../../../src/preflight_ai/platform/qa_index_store.py#L273) · [迁移对账](../../../src/preflight_ai/platform/qa_migration.py#L349) |
| 10 | 低：旧 0.7 写入兼容入口仍保留 | 待确认无旧调用方后删除；当前 HTTP 已不暴露此入口，不因调用仅在测试中就擅自删兼容逻辑 | 全仓调用搜索；旧入口仍有回归。[旧提交入口](../../../src/preflight_ai/modules/qa/knowledge.py#L237) |
| 11 | 低：停用后重新启用不自动恢复旧成功回退版本 | 待业务决定是否改变语义；本轮保留现有行为 | 原 v1 成功、v2 失败后，停用再启用会清空旧 active；未自行恢复。[启停状态](../../../src/preflight_ai/platform/qa_index_store.py#L147) |
| 12 | 低：改名只更新最新内容，回退内容显示旧名 | 已修：同址改名/改类更新 latest 和 active 的展示字段，冻结轮次及原件不变 | 回归覆盖在途和失败换件、旧轮/新轮标题差异。[元数据更新](../../../src/preflight_ai/platform/qa_index_store.py#L147) |
| 13 | 低：回调无失败日志，Worker 故障频繁重试刷日志 | 已修：仅记录 ID/版本/状态/次数/异常类，第三次 ERROR；步骤异常 1/2/4/8/16/32/60 秒退避，正常复位 | 可执行回归验证日志不含原文/URL/异常消息及恢复行为，回调至 204 契约不变。[通知](../../../src/preflight_ai/modules/qa/knowledge.py#L344) · [退避](../../../src/preflight_ai/app/qa_worker.py#L125) |
| 14 | 低：代码围栏内标题误识别，长句硬切无重叠 | 已修：识别围栏，优先句末/换行，1200 字上限及 120 字重叠，不跨章节或 PDF 来源块 | 经 DocReader 入口验证原始切片、行号及围栏；真实 PDF 服务差异另列。[分块](../../../src/preflight_ai/platform/qa_docreader.py#L60) |
| 15 | 低：迁移文件源不符、PG 环境可重定向、工作台隔离单向 | 已修：核对 QA_FILE_ORIGIN，固定 hostaddr/端口并绑定实连目标；正式作业/检索/补向量排除工作台，外来文档写操作 403 | 合成迁移、PG 连接参数及工作台作业/读写归属回归通过；专用库要求仍保留。[迁移入口](../../../tools/qa_migrate.py) · [管理归属](../../../tools/qa_workbench/uploads.py) |

## 安全与并发结论

- 本轮审查未发现高危漏洞。入站凭证做常量时间比较，拒绝回调凭证；默认不接受 SOP 凭证，显式共享模式只接受 SOP 入站凭证。正文有大小上限；原件地址限定在 `QA_FILE_ORIGIN`，下载与回调不跟随跳转并限制大小与时间；模型只收到必要上下文、切片 ID 与原文，引文逐字回查；SQL 参数化；出站客户端不读代理变量。
- 需要知道的边界：`sources[].preview_url` 就是业务推送的原件地址（含查询参数），会写入轮次事件，业务不应在其中放长期有效的凭证。配置向量或重排后，切片原文会发给对应服务，目前只获准用于 dev 与测试。
- API 是单个 uvicorn 进程。每条 SSE 每 0.25 秒在线程池里查库（2–3 条语句），100 条并发流约每秒 400 次轮询；这是读取负载估算，不能作为并发容量结论。
- 问答默认 4 个循环，入库和回调各 1 个。入库仍串行，下载、解析和向量服务可能占用较长时间；续租解决归属与重复处理，不代表吞吐已经验收。实际上限需结合模型网关和数据库连接池压测。

## 历史阶段验证

- `uv run --locked pytest -q -p no:cacheprovider -rs`：608 passed，11 skipped（跳过项均为需要真实 DocReader 或 PostgreSQL 开关的用例）。
- `node --test tools/qa_workbench/*.test.mjs`：17 passed，0 failed。
- 探针输出：见上表「证据」列。PostgreSQL 探针使用本机 `nanhang-qa-pgvector` 的临时 schema，结束后已删除；连接串只在进程环境中。

## 未决事项与后续验证

- 四个并发真实模型问答只验证有界并发链路，不能代替容量压测、召回质量评测或生产验收。
- #6、#11 需要项目负责人确认期望行为后再改。
- 默认问答并发可用 `QA_TURN_CONCURRENCY` 调整；容量测试需覆盖模型服务限流、SSE 轮询与数据库连接上限，保留期清理不能在业务决定前擅自执行。

## 2026-12-02 收尾验证

本轮保留已有全部补丁，对比基线为 `git -c core.safecrlf=false diff 40e5053 --`，覆盖五个基础修复提交、原 33 个已修改文件、新增真实模型检查及共享模型修复。全仓既包含 QA，也包含受共享模型改动影响的 SOP 与纪要。

| 类别 | 执行命令与条件 | 最终结果 |
|---|---|---|
| HTTP 装配与结构检查 | `uv run --no-env-file --locked pytest -q -p no:cacheprovider --tb=short tests/test_qa_http.py tests/test_qa_v08_gate.py` | 修复前 2 failed／5 passed，修复后 **7 passed**；轻量替身、非法批次先 422、成功检查共享与失败不缓存均保留 |
| 全仓默认自动回归 | `uv run --no-env-file --locked pytest -q -p no:cacheprovider -rs --tb=short` | **647 passed、14 skipped，74.53 秒**；跳过需显式开启的真实 PG 和 PDF 用例 |
| 全仓真实 PostgreSQL | 同上，进程内设置 `QA_TEST_INDEX_DATABASE_URL` 和 `SOP_V07_TEST_POSTGRES` | **657 passed、4 skipped，111.78 秒**；跳过 3 个真实 PDF 和 1 个仅适用 SQLite 的 CLI 目标检查 |
| 工作台前端 | `node --test tools/qa_workbench/*.test.mjs` | **18 passed、0 failed**，含其他来源文档只读 |
| 模型与共享 SOP 专项 | `uv run --no-env-file --locked pytest -q -p no:cacheprovider --tb=short tests/test_sop_v07_model.py tests/test_sop_v08_final_evidence.py tests/test_sop_v08_eval.py` | **128 passed**，后续已纳入上述最终全仓 |
| 合成资料真实模型端到端 | `uv run --no-env-file --locked python -m evals.qa.live_smoke --parallel 4 --output .runtime/qa-live-smoke-20261202.json`，先在进程中注入获准模型与本机 PG 配置 | **passed**；四个并发文档问题 **3.05 秒**，整条检查 **16.29 秒**；生成/向量/重排成功调用分别 8/10/8 次，峰值并发分别 4/4/3 |
| 真实 PDF 外部依赖 | 开启 `QA_TEST_DOCREADER_ADDRESS=127.0.0.1:15051`，执行 `tests/test_qa_weknora_pdf.py` 及集成用例 `pdf-http` 参数 | **2 failed、1 passed**；服务增加 `- •` 文本，见下述外部差异，未放宽测试 |
| 差异检查 | `git -c core.autocrlf=true -c core.safecrlf=false diff --check` | 通过；提交前另检查暂存差异与文档链接 |

正式模块文档、工作索引、审查任务与新交接的相对文件/标题/行号链接共 **147 项，0 失败**；design 源码锚点逐项对照实际定义，修正 16 处。开发代码及测试按主题提交为 `60d63ba`（运行/快照/租约）、`02cbc99`（逐字分块）、`3fc86ce`（迁移对账与目标）、`1d27925`（工作台归属隔离）、`b99aede`（累计模型预算）；真实模型脚本和正式文档随本收尾记录提交。本次不推送，原客户端状态、未知目录及本地 `.runtime` 报告不加入提交。

真实 PG 使用既有本机 `nanhang-qa-pgvector` 的随机临时 schema，完成后清理并恢复进程环境。新增 `test_postgres_gc_waits_for_the_turn_snapshot_reference` 在 PG 全仓中实际执行通过，未作为 skip；索引和问答续租的行锁超时回归也实际执行。连接串与 key 未写入记录、报告或提交。真实模型使用获准的生成网关、`Qwen/Qwen3-Embedding-4B`（1024 维）、`Qwen/Qwen3-Reranker-4B`，只发送脚本自带的合成资料。

真实端到端覆盖本机 HTTP、独立 API/Worker 存储与 PostgreSQL：FAQ 推送和精确命中，文档 processing/completed 回调，纯词项入库后的向量补算及第二次幂等跳过，四路模型回答与逐字行号引用，资料外 unsupported，同址改名不重复下载，换件切换内容版本，停用/删除后旧轮持久化重放一致。共下载 2 次、回调 4 次；原 schema 已清理，汇总报告不含问题原文或密钥。

### 最终 review：Spec

独立审查确认两类总预算缺口，均已修复并复核关闭：

- HTTPX 的单次 read 超时会被持续分片重置：改为可取消的异步 HTTP 整次请求，保留同步 Worker 接口。真实回环 HTTP 每 0.07 秒分片、总时长超过 0.7 秒，预算 0.3 秒；冷探测与已有探测两项在旧 `13672f1` 类上均失败，在当前实现中于 0.5 秒内返回 `MODEL_TIMEOUT` 并断开连接。
- `asyncio.run` 收尾会等待默认执行器中的慢 DNS：使用显式共享、最多 4 线程的模型 DNS 执行器，单次 Runner 不等待该解析。以事件阻塞系统解析的冷/热两项先在当前修复前失败，修复后确认解析尚未结束时调用已返回 `MODEL_TIMEOUT`。正在执行的 OS DNS 不能强行取消，仍可能延迟进程退出，未宣称系统解析本身被中断。

探测锁、fallback、正式调用共享剩余预算。每次 HTTP 创建并关闭自己的异步客户端，注入方式为 `http_client_factory`；所有已知调用点已迁移。SOP 评测的获准 URL、CA、禁代理和禁重定向约束保留。Spec 最后一轮独立复跑慢 DNS、真实 HTTP 分片和同步/异步目标守卫 **6 passed**，没有剩余确定缺陷；未将其局部回归代替主流程全仓结果。

### 最终 review：Standards

独立审查仅余一项低优先级文档不一致：工作台管理权限说明与实际 403 门禁相反。已修正 design/runbook，其他来源只读并拒绝修改，继续要求专用测试库或 schema。源码锚点已按当前定义核对，未发现需要扩大重构的工程问题。原独立测试遇到的临时目录 `PermissionError` 不计作功能失败，主流程最终全仓已完成。

### PDF 差异与交付限制

真实 PDF 失败项是 `test_weknora_pdf_keeps_visible_text_on_its_physical_page` 的列表参数及 `test_registered_qa_worker_and_sop_minute_worker_use_same_http_app[pdf-http]`。对照 `40e5053` 旧适配器与当前适配器，同一合成 PDF 返回的切片及物理页相同，原文保真均失败。只读检查服务内 `visible_list_patch=False`，未加载已在仓库提供的 `_qa_visible_list_text`；由解析服务维护者核对挂载和补丁后再验收，当前没有改动运行服务。

#6 保留期、#11 重新启用语义、#10 删除旧入口、#7 系统检索质量以及自动补向量仍未决。本次有界并发与真实模型端到端通过，不等同持续压力、系统质量或生产验收。18117 未部署、改配置、重启或补向量；由 dev 主会话集成后交测试环境 Agent 按 [18117 交接](qa-embedding-rerank.md#18117-交接由测试环境-agent-执行)执行。

## 2026-12-02 分支提交收口复核

起点为 `bc6eee8`。用户要求完成剩余修复、验证及提交，分支合并交后续 Agent。本次不重新实现已完成的补丁，先检查完整 `40e5053...HEAD` 差异及交接证据。

- [x] 复跑 HTTP/gate、完整默认 Python、真实 PostgreSQL 和工作台 Node 测试。
- [x] 复跑合成资料真实模型端到端，并单列真实 PDF 解析器的环境差异，不放宽保真断言。
- [x] 完成功能契约与工程规范两条独立只读复核；确定缺陷先修复再验证。
- [x] 同步交接、工作索引与最终证据，提交本分支并核对工作区、暂存区干净。

收口复验沿用上节的命令，结果：HTTP/gate 子集 **7 passed**；默认全仓 **647 passed、14 skipped**（118.99 秒）；真实 PostgreSQL 全仓 **657 passed、4 skipped**（135.91 秒）；工作台 Node **18 passed**；本机真实模型合成资料端到端 **passed**（四路问答 3.36 秒、整链 11.30 秒，峰值并发 chat/embedding/rerank 为 4/4/4）。默认跳过 11 项 PG 与 3 项 PDF；PG 全仓跳过 3 项 PDF 和 1 项仅适用 SQLite 的 CLI 检查，该 CLI 在默认全仓已执行。模型汇总保存于本机忽略目录 `.runtime/qa-live-smoke-closeout-20261202.json`。两轮真实服务调用时延不同，不作为容量结论。

真实 PDF 首先在现有、未挂补丁的本地代理复现 **2 failed、1 passed**，失败为列表文本多 `-`；对比确认其下游 DocReader 容器挂载的是无 QA 列表补丁的 `opendataloader_parser.py`。之后从锁定的 WeKnora `71c32af9273482e0dad013d0e3bea2f4d719516c` 临时快照按顺序执行 `git apply --check` 与 `git apply`，应用仓库 `tools/weknora-v0.9.1-qa-pdf.patch`，创建独立本地 DocReader 容器。使用现有 `wechatopenai/weknora-docreader:v0.9.1` 镜像、OpenDataLoader `2.4.7`、只读挂载补丁文件和动态回环端口；确认运行源码包含 `_qa_visible_list_text` 后复跑相同 PDF 和 HTTP 集成专项，结果 **3 passed，3.72 秒**，保留原始逐字保真断言。未改原有服务或仓库跟踪源码，本次临时容器已停止并自动移除。

```powershell
uv run --no-env-file --locked pytest -q -p no:cacheprovider --tb=short tests/test_qa_weknora_pdf.py 'tests/test_qa_integration.py::test_registered_qa_worker_and_sop_minute_worker_use_same_http_app[pdf-http]'
```

该专项先将进程级 `QA_TEST_DOCREADER_ADDRESS` 设为对应实例的地址，结束后恢复。临时补丁文件 SHA-256 为 `6e6a893b90470f760b4462726bde3fea6739958331c9aa8d460afd742e18f16c`。这证明仓库补丁可生成通过用例的解析器，不表示现有服务或 18117 已更新。

两条独立审查复核完整 `40e5053...bc6eee8`（43 个文件、11 个提交）：Standards **0 项硬性违规、0 项建议提出的异味**；Spec **0 项新增确定缺陷**。Standards 另完成 34 个 Python 文件语法检查及凭证模式扫描。Spec 独立定向测试曾遇 Windows 临时目录问题（9 passed、31 setup errors、45 deselected），未当作通过证据；测试结论采用本流程实际完成的上述全仓和专项。HTTP/gate 回归与轻量测试替身已通过，18117 未操作。收口提交仅补充此次验收记录、交接和索引，不增加运行行为；此前代码、测试、正式文档均已在本分支提交，不推送或合并。

更新后检查正式模块文档、工作索引、审查任务和交接共 7 份 Markdown，149 个相对文件、标题或行号链接均有效；`git -c core.autocrlf=true -c core.safecrlf=false diff --check` 通过。原有未跟踪客户端状态和测试目录保留，不入提交；`.runtime` 仅保留本机验证资料。

以下项目并未在此收口复验中完成：18117 当前状态及部署/回填，需解析服务维护者处理的真实环境挂载差异，长期容量与系统检索质量评测，生产验收，以及 #6、#7、#8、#10、#11 待决定或评测的行为。真实模型 smoke 需使用获准的模型配置与显式本机 PG 环境；本次使用获准网关、既有本机 PostgreSQL 测试容器与仅合成资料，连接串和密钥只存在于进程内。
