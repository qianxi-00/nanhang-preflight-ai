# QA 模块代码审查（2026-12-01）

## 范围与方法

- 代码（`src/preflight_ai/` 下）：`app/qa_api.py`、`app/qa_worker.py`、`modules/qa/{turns,knowledge,sync}.py`、`platform/qa_{turn_store,index_store,sync_ledger,provider,docreader,rerank,migration}.py`。`tools/qa_*` 与 `tools/qa_workbench/` 由子会话审查，结论列在低优先级。
- 方法：走读调用链，用合成数据写两个本机探针（`.runtime/review_probe.py`、`.runtime/review_index_probe.py`，不入库），只读查询 18117。并发结论是按代码和实测单轮耗时推算的，没有做压测。
- 18117 现状（只读）：问答 Worker 仍是 `qa-http-1f9ca2c`；库内 3 条 FAQ（0 条启用）、12 个切片、3 个轮次、0 个向量。`agent/qa-next` 的提交尚未进入 dev/test。

## 本次已修

- 未覆盖项自带句末标点时正文出现「。；」：去掉各项自身的句末标点后再拼接，仅含标点的项不再把回答标成部分覆盖。修复前新用例 2 项失败，修复后通过。
- runbook 与 18117 交接删除「公网服务建议用 HTTPS」的表述，HTTP 与 HTTPS 地址均可。

## 发现

| # | 级别 | 位置 | 问题与触发条件 | 证据 | 建议 |
|---|---|---|---|---|---|
| 1 | 高 | [qa_worker.py:107](../../../src/preflight_ai/app/qa_worker.py#L107) · [qa_turn_store.py:235](../../../src/preflight_ai/platform/qa_turn_store.py#L235) | 每个 Worker 只有 1 个问答线程，轮次串行。截止时间从提交起算 90 秒，排队时间也计入。同时到达 k 个问题、单轮 t 秒时，超过 90/t 个的问题会以 `TURN_TIMEOUT` 结束 | 实测单轮 2.5–11.2 秒，推算同时 8–36 个提问以内能全部完成 | 领取用 `SKIP LOCKED`，可先扩 `qa-worker` 副本；或在 `serve` 中按配置开多个问答线程并相应调大连接池；确认模型网关的并发上限。剩余时间不足一轮时直接收尾，模型超时取剩余时间 |
| 2 | 中 | [knowledge.py:257](../../../src/preflight_ai/modules/qa/knowledge.py#L257) · [qa_docreader.py:116](../../../src/preflight_ai/platform/qa_docreader.py#L116) · [qa_index_store.py:164](../../../src/preflight_ai/platform/qa_index_store.py#L164) | 下载或解析时的瞬时故障（DocReader 重启、文件服务 5xx 或超时）直接记为 `FILE_FETCH_FAILED` / `PARSE_FAILED` 终态。同一地址再推 `update` 只改元数据，不会重新解析，业务只能换地址重传 | 探针 A：DocReader 不可达时 v1 记为 `failed`；同址 `update v2` 返回 `ok`，没有新作业 | 区分瞬时错误与内容错误：瞬时错误释放租约、延迟有限次重试，只有内容错误进入终态 |
| 3 | 中 | [knowledge.py:245](../../../src/preflight_ai/modules/qa/knowledge.py#L245) · [qa_index_store.py:262](../../../src/preflight_ai/platform/qa_index_store.py#L262) | 入库作业不续租。耗时超过 `QA_LEASE_SECONDS`（180 秒）时，`finish` 静默丢弃结果，作业留在 `processing`，下一轮按入队时间又先领到它，后续文档全部排不上。不开向量时下载加解析上限约 60 秒，不会触发；开向量后，大文档（最多 128 批）或向量服务变慢时会触发 | 探针 B：租约 0.3 秒、解析 0.6 秒，3 轮解析 3 次，状态始终 `processing` | 与问答轮次一样按租约三分之一续租；或按剩余租约限制向量计算，不够时按纯词项完成 |
| 4 | 中 | [qa_turn_store.py:64](../../../src/preflight_ai/platform/qa_turn_store.py#L64) · [qa_turn_store.py:93](../../../src/preflight_ai/platform/qa_turn_store.py#L93) | 每条改动已启用 FAQ 的推送都把全部启用 FAQ 另存一份快照，旧快照从不删除，存储随条数平方增长。JSON 按默认 `ensure_ascii` 存储，中文体积约翻倍 | 探针：300 条 FAQ 新增并启用后有 301 份快照，共 62.7 MB，当前快照 417 KB | 每批只发布一次；清理没有轮次引用的旧快照；引擎改用 `ensure_ascii=False` 的序列化 |
| 5 | 中 | [turns.py:307](../../../src/preflight_ai/modules/qa/turns.py#L307) · [qa_migration.py:35](../../../src/preflight_ai/platform/qa_migration.py#L35) · [qa_turn_store.py:186](../../../src/preflight_ai/platform/qa_turn_store.py#L186) | 联想（每次输入防抖后调用）、新提问和每批同步都现查表结构；联想还每次读取并解析整份 FAQ 快照 | 本机 PostgreSQL：表结构检查每次 13 条语句、30.8 ms；SQLite 300 条 FAQ 联想 3.0 ms，随条数线性增长 | 表结构检查结果在进程内短时缓存，FAQ 按快照 ETag 缓存解析结果 |
| 6 | 中，需确认 | [qa_index_store.py:159](../../../src/preflight_ai/platform/qa_index_store.py#L159) | 运行库没有任何清理：删除或换件后的切片与向量、旧 FAQ 快照、全部问答轮次（问题、答案、引文）永久保留。与「算法只保存运行数据」的边界可能不符 | `src` 中没有删除这些表的语句 | 先确认保留期（API 文档提到「引用保留期」），再加定期清理 |
| 7 | 中 | [qa_index_store.py:300](../../../src/preflight_ai/platform/qa_index_store.py#L300) · [knowledge.py:320](../../../src/preflight_ai/modules/qa/knowledge.py#L320) | 词项路按命中词数计分，没有 IDF 和长度归一，「如何」「可以」这类常用双字词也算命中；向量路只要求余弦大于 0，开启后几乎总返回满 8 条。是否无据回答几乎全靠答案模型判断，长切片占优 | 代码走读，未做召回评测 | 用 BM25 或 PostgreSQL 全文检索；向量和重排分数的下限用评测集标定 |
| 8 | 低 | [knowledge.py:268](../../../src/preflight_ai/modules/qa/knowledge.py#L268) · [knowledge.py:311](../../../src/preflight_ai/modules/qa/knowledge.py#L311) | 入库时向量失败的版本只能手动补向量；在此之前，有向量的文档能从两路得分，排序占优 | 代码走读 | Worker 空闲时自动处理补向量积压，或暴露积压数量 |
| 9 | 低 | [qa_index_store.py:262](../../../src/preflight_ai/platform/qa_index_store.py#L262) · [qa_migration.py:364](../../../src/preflight_ai/platform/qa_migration.py#L364) | 已删除文档上的 `processing` 行（如切换期间残留的 0.7.3 写入方）在 `finish` 中不收尾，每次租约到期后被重新领取、下载和解析；迁移核对对退役文档只看文档标志，不看版本行 | 子会话复现；探针 C：同一行 3 次领取 | `finish` 遇到永久条件时把行标为 `superseded`；领取排除已删除文档；核对补查退役版本行 |
| 10 | 低 | [knowledge.py:91](../../../src/preflight_ai/modules/qa/knowledge.py#L91) · [knowledge.py:225](../../../src/preflight_ai/modules/qa/knowledge.py#L225) · [qa_index_store.py:182](../../../src/preflight_ai/platform/qa_index_store.py#L182) | 0.7 的提交与停用入口（含只接受 HTTPS 的 `_valid_url`）只剩测试调用，也是 #9 的写入来源 | 调用方只在 `tests/` 中 | 确认没有 0.7.3 写入方后连同测试删除 |
| 11 | 低，需确认 | [qa_index_store.py:154](../../../src/preflight_ai/platform/qa_index_store.py#L154) | v1 可检索、v2 换件失败时 v1 继续回退可用；但先停用再启用后，`active_version` 为空，v1 不再可检索 | 代码走读 | 启用时选不高于最新版本的最近一个成功版本，前提是确认这是期望行为 |
| 12 | 低 | [qa_index_store.py:164](../../../src/preflight_ai/platform/qa_index_store.py#L164) | 同址改名只改最新版本；最新版本还在处理或已失败时，正在检索的旧版本仍显示旧标题 | 代码走读 | 同时更新当前检索版本的显示名 |
| 13 | 低 | [qa_index_store.py:278](../../../src/preflight_ai/platform/qa_index_store.py#L278) · [qa_worker.py:95](../../../src/preflight_ai/app/qa_worker.py#L95) | 状态回调无限重试且没有日志；Worker 步骤异常只记步骤名，不含异常类型，数据库故障时每 0.25 秒记一条 | 代码走读 | 多次失败后按文档 ID、版本和次数告警；日志带异常类名；连续失败时退避 |
| 14 | 低 | [qa_docreader.py:43](../../../src/preflight_ai/platform/qa_docreader.py#L43) · [qa_docreader.py:47](../../../src/preflight_ai/platform/qa_docreader.py#L47) | Markdown 代码块里的 `#` 行也被当成章节标题；切片满 1200 字硬切且无重叠，跨块的句子可能召回不全 | 代码走读 | 跳过围栏代码块；按句切分并加少量重叠 |
| 15 | 低 | [qa_migration.py:173](../../../src/preflight_ai/platform/qa_migration.py#L173) · [library.py:43](../../../tools/qa_workbench/library.py#L43) · [uploads.py:118](../../../tools/qa_workbench/uploads.py#L118) | 子会话发现：迁移清单的 `file_origin` 未与部署的 `QA_FILE_ORIGIN` 比对；PostgreSQL 确认码只绑定 URL 主机与端口，psycopg 仍读取 `PGHOSTADDR`/`PGPORT`（调试台已固定 hostaddr，迁移未做）；调试台上传作业隔离是单向的，只在与生产共用 schema 时有影响 | 子会话走读 | 迁移时比对部署配置并固定连接地址；调试台使用独立 schema |

## 安全与并发结论

- 未发现高危漏洞。入站凭证做常量时间比较，并拒绝与回调或 SOP 凭证混用；正文有大小上限；原件地址限定在 `QA_FILE_ORIGIN`，下载与回调不跟随跳转并限制大小与时间；模型只收到切片 ID 与原文，引文逐字回查；SQL 全部参数化；出站客户端不读代理变量。
- 需要知道的边界：`sources[].preview_url` 就是业务推送的原件地址（含查询参数），会写入轮次事件，业务不应在其中放长期有效的凭证。配置向量或重排后，切片原文会发给对应服务，目前只获准用于 dev 与测试。
- API 是单个 uvicorn 进程。每条 SSE 每 0.25 秒在线程池里查一次库（2–3 条语句），100 条并发流约每秒 400 次轮询，按代码估计可以支撑几十到上百条流，未压测。热点是 #5 的联想接口。
- 吞吐瓶颈在 Worker：问答、入库、回调各只有 1 个线程（#1）。入库串行，每份文档下载加解析最长约 60 秒。

## 验证

- `uv run --locked pytest -q -rs`：593 passed，11 skipped（跳过项均为需要真实 DocReader 或 PostgreSQL 开关的用例）。
- 探针输出：见上表「证据」列。PostgreSQL 探针使用本机 `nanhang-qa-pgvector` 的临时 schema，结束后已删除；连接串只在进程环境中。

## 未验证项与下一步

- 没有压测和召回评测，#1、#5 和 API 并发容量是推算值。
- #6、#11 需要项目负责人确认期望行为后再改。
- 建议修复顺序：#1（扩副本，无需改代码）→ #2、#3 → #4、#5 → 其余。等负责人选定范围后另起提交。
