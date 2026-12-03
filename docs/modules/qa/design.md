# AI 智能问答架构与实现

本文对应 `agent/qa-next` 的 QA 0.8.0 源码，包含 [2026-12-02 审查修复](../../ai-work/tasks/qa-code-review.md)。可选向量降级与重排部分按[接入记录](../../ai-work/tasks/qa-embedding-rerank.md)核对源码。接口字段、状态码及样例见[问答接口](api.md)与 [OpenAPI](openapi.json)，启动配置和版本切换见[运行说明](runbook.md)与[迁移 003](migration-003.md)。

## 1. 组件与职责

用户输入问题并发送，算法自动先匹配标准 FAQ，再按需检索文档。业务后端生成会话 ID，管理快捷问答、访问权限、后台资料和版本化原件，负责离线展示与出处预览。算法侧为所有获准调用者提供同一套共享知识索引，分类用于管理，用户身份和会议 ID 均不参与索引过滤。[V0.7 需求](<../../航前协作需求规格说明书V0.7.docx>) · [iPad V3](<../../原型/ipad端V3(1).html>) · [后台 V6](<../../原型/后台V6(1).html>)

```mermaid
flowchart LR
    UI["iPad 问答 / 业务后台"] <-->|"问题、知识维护、出处展示"| B["业务后端"]
    B -->|"ask / suggestions / sync"| A["FastAPI /api/v1/qa"]
    A -->|"SSE 或逐项 JSON 回执"| B
    B -->|"版本化原件"| F["业务文件服务"]
    A <-->|"读写同步状态、轮次和事件"| DB[("QA 表 · PostgreSQL")]
    subgraph W["独立 QA Worker"]
        Q["问答循环 · Turns.once"]
        K["入库循环 · Knowledge.once"]
        C["通知循环 · Knowledge.notify_once"]
    end
    Q <-->|"认领轮次、检索、保存事件"| DB
    K <-->|"认领文件、落索引和通知"| DB
    C <-->|"认领和确认通知"| DB
    K -->|"GET 固定版本原件"| F
    C -->|"POST 文档状态，业务返回 204"| B
    K -->|"默认本地解析（可选外部 gRPC DocReader）"| D["本地无 OCR 解析器（PyMuPDF / stdlib XML）"]
    Q -->|"FAQ 判同义、改写、生成"| M["获准的结构化模型服务"]
    Q -->|"可选 · 查询向量"| E["Embedding 服务"]
    Q -->|"可选 · 候选重排"| RR["Reranker 服务"]
    K -->|"可选 · 切片向量"| E
```

- `QA_ENABLED` 控制在统一 FastAPI 入口挂载 `/api/v1/qa`。API 负责鉴权、请求校验、同步受理及从库读取 SSE。生产启动使用独立 Worker 执行模型、下载、解析与回调。它按 `QA_TURN_CONCURRENCY`（默认 4）运行问答循环，并各运行一个索引和通知循环；多个问答循环通过数据库租约共同消费队列。QA 与 SOP／纪要可共用 PostgreSQL，QA 使用自己的表、任务和凭证，也可用 `QA_DATABASE_URL` 单独指定库。SQLite 用于本机样例和测试。[API 装配](../../../src/preflight_ai/app/v07_api.py#L82) · [QA HTTP](../../../src/preflight_ai/app/qa_api.py) · [Worker 装配](../../../src/preflight_ai/app/qa_worker.py#L151)
- `QA_SERVICE_TOKEN` 用于业务请求算法。回调使用 `QA_PROVIDER_TOKEN`，原件按需使用 `QA_FILE_TOKEN`。业务内网支持 HTTP，也可配置 HTTPS。下载要求协议、主机、端口与 `QA_FILE_ORIGIN` 一致，回调固定发往 `QA_PROVIDER_BASE_URL`，两者均禁止跟随跳转。内网 HTTP 传输中的 Bearer 依赖联调网络的访问隔离。Embedding 与 Reranker 地址同样可用 HTTP 或 HTTPS，客户端直连、不读代理变量。[业务客户端](../../../src/preflight_ai/platform/qa_provider.py) · [集中配置](../../../src/preflight_ai/platform/config.py#L45)
- 结构化模型复用 `StructuredModel`，对 `faq_match`、`rewrite`、`answer` 分别提供提示词和 Pydantic 结果结构，调用前检查输入预算。单次调用的预算覆盖结构探测锁等待、探测回退及正式请求，各步骤重新扣除已用时间；QA 将该预算限制在轮次剩余时间以内，不足一秒时也不扩大。同步 Worker 内用可取消的异步 HTTP 调用执行整次请求，到期中断持续慢速收包，清理连接并拒绝迟到结果；每次请求创建并关闭自己的异步客户端，避免跨事件循环复用连接。可选向量支路通过 `OpenAIEmbeddings` 接入，可指定输出维度。索引版本按端点、模型标识及维度筛选兼容向量。可选重排通过 `/rerank` 适配器接入。两者均可降级，生产环境不保证提供。[模型适配](../../../src/preflight_ai/app/qa_worker.py#L58) · [结构化请求与总预算](../../../src/preflight_ai/platform/sop_v07_model.py) · [重排适配](../../../src/preflight_ai/platform/qa_rerank.py) · [提示词和结构](../../../src/preflight_ai/modules/qa/turns.py#L16)

## 2. 知识同步与版本管理

业务持有 FAQ 和文件权威记录。契约约定业务保存变更时同时登记待推送事件，按资源 ID 单调发送。算法入口 `POST /api/v1/qa/sync/faqs` 和 `POST /api/v1/qa/sync/documents` 共用 `items` 批次外壳，按提交顺序逐项处理并原序返回回执。单条 `ok` 表示该操作已持久化，文件解析结果由回调确认。[同步接口](api.md) · [请求校验](../../../src/preflight_ai/modules/qa/sync.py)

```mermaid
flowchart TD
    A["批次按数组顺序逐项处理"] --> V{"ID、版本、操作、字段合法？"}
    V -->|否| ERR["error · 不消耗版本"]
    V -->|是| L["单项事务 · 锁资源账本"]
    L --> O{"操作版本已处理？"}
    O -->|"已有同载成功回执"| OK["ok · 可安全重发"]
    O -->|"旧版本但载荷不同或无回执"| ERR
    O -->|新版本| S{"文件操作携带的原件源匹配？"}
    S -->|否| ERR
    S -->|"是，或无需校验原件源"| G{"版本连续？"}
    G -->|跳号| R["retry · expected_version"]
    G -->|连续| ST{"当前资源状态允许此操作？"}
    ST -->|否| ERR
    ST -->|是| T["同事务写操作水位、回执及资源变更"]
    T --> OK
```

第一个操作为 `create v1`，之后比较正整数版本。账本主键包含资源类型和业务 ID，FAQ 与文件各自维护版本序列。原样重发已成功操作时，先查载荷回执，再考虑当前文件配置或资源状态，因此换源或删除以后仍可确认旧成功操作。未知旧版本、同版本不同载荷、新事件使用错误文件源、对已删除 ID 发新操作等均会报错。跳号由业务补齐所提示版本。部署源地址无效等服务故障经 HTTP 返回，已提交项可原样重发。[账本事务](../../../src/preflight_ai/platform/qa_sync_ledger.py#L43) · [批次处理](../../../src/preflight_ai/app/qa_api.py#L133)

### 2.1 FAQ 发布

| 操作 | 内容与上线状态 |
|---|---|
| `create` | 写入标准问题、原答案及可选关键词或分类，初始停用 |
| `update` | 使用新操作版本替换完整内容，继承启停状态 |
| `enable` / `disable` | 改变发布可见性，FAQ 内容版本保持原值 |
| `delete` | 从当前发布集中移除，账本保留删除水位，历史快照供旧轮使用 |

首批对账前，推送发布头尚无有效 ETag。首批确认工具按业务清单核对 FAQ 和文件的 ID、内容版本与启停状态，并将本次确认绑定到操作水位。确认后发布启用集合，空集合也可明确发布。后续每条推送仍在自己的事务内写操作回执与当前内容，HTTP 批次结束后单独锁定发布头，仅发布一次当时的启用集合。发布失败时原样重发批次，已成功项读取原回执，并再次尝试发布。快照键按内容摘要生成；更新与停用影响新轮，已受理轮次持有自己的 FAQ 快照键。只回收无发布头和轮次引用的旧推送快照，并额外保留刚替换的快照；旧提供方快照仍保留供迁移审计。联想按 ETag 缓存解析后的 FAQ，未命中缓存时用单条查询读取当前头和内容。新轮在冻结范围后锁定快照引用，若快照恰被回收则重读整个范围，最多三次，失败回滚并报告暂不可用，避免孤立引用或无限等待。数据库 JSON 使用紧凑 UTF-8。0.8.0 Worker 的日常同步入口为业务推送。[FAQ 发布实现](../../../src/preflight_ai/platform/qa_turn_store.py#L66) · [首批确认工具](../../../tools/qa_confirm_faq.py)

### 2.2 文档的操作版本、内容版本和检索版本

| 概念 | 用途 |
|---|---|
| 操作版本 | 每次受理操作都推进，由 `qa_sync_heads.version` 记录，供排序和幂等 |
| 最新内容版本 | `qa_index_documents.latest_version`。`create` 或新 URL 的 `update` 才创建新内容，绑定原件 URL 和解析用文件名 |
| 当前检索版本 | `qa_index_documents.active_version`。只指向允许新轮使用的成功版本，可以暂时落后于最新内容版本 |

```mermaid
flowchart TD
    subgraph I["单个内容版本的索引状态"]
        direction TB
        P["pending"] -->|入库循环认领| RUN["processing"]
        RUN -->|索引成功| DONE["completed"]
        RUN -->|下载、解析或索引失败| FAIL["failed"]
        P -->|被换件或删除| OLD["superseded"]
        RUN -->|被换件或删除| OLD
    end
    C["create · 停用，登记 v1"] --> P
    REP["update 使用新 URL · 继承启停与旧指针"] --> P
    DONE -->|仍为最新且已启用| LIVE["active 指向最新成功版"]
    DONE -->|仍为最新但停用| NONE["active 为空"]
    FAIL --> KEEP["active 保持原值"]
    EN{"enable 时最新内容已完成？"} -->|是| LIVE
    EN -->|否| KEEP
    OFF["disable · 保留最新内容和解析任务"] --> NONE
    DEL["delete · 记录墓碑并作废在途任务"] --> NONE
```

- 同 URL 的 `update` 对比**最新受理内容**，允许修改展示名和分类，文件名必须保留原格式后缀。最新版本正在解析或已失败、旧成功版仍在服务时，同时更新这两个版本的展示名和分类，后续新轮次使用新标题。不可变原件信息、切片和已冻结轮次的标题保持原值。`v1` 创建、`v2` 启用、`v3` 改类时，`v3` 仍引用内容 `v1`，切片、作业及回调继续使用 `v1`。
- 已启用文档换件时，旧成功版可以继续服务，新版完成后原子切换，失败则保留旧成功版。先停用可立即撤出旧版。停用期间正在处理的最新内容仍能完成入库和回调，再启用时只发布已成功的最新内容。换件中重复启用可保留已经可见的旧成功版。删除清除指针，作废最新未完成任务并阻止该业务 ID 重建。
- 已受理问答保持原检索范围及标题，旧索引和出处得以保留。业务侧按来源的 `document_id`、内容 `version` 和权限打开正确的原件。上述状态图展示主要分支，启停和解析状态在库中分别保存。[文档状态与指针](../../../src/preflight_ai/platform/qa_index_store.py#L147) · [原子完成索引](../../../src/preflight_ai/platform/qa_index_store.py#L273)

## 3. 文件入库、解析与通知

```mermaid
sequenceDiagram
    participant B as 业务后端
    participant A as QA API
    participant P as QA 数据库
    participant I as 入库循环
    participant D as DocReader 或本地文本解析
    participant N as 通知循环
    B->>A: 推送 create 或新 URL 的 update
    A->>P: 事务写回执、内容版本和 pending 作业
    A-->>B: 逐项 ok
    I->>P: 认领作业，写租约、processing 和待发通知
    par 解析和建索引
        I->>B: 从约定文件源 GET 固定版本原件
        B-->>I: 200 + 原始字节
        I->>D: 校验实际格式后解析并切片
        D-->>I: 片段正文与原件定位
        I->>I: 生成词项，可选生成切片向量
        I->>P: 按租约提交索引或失败，登记终态通知
    and 通知独立发送
        N->>P: 认领到期通知
        N->>B: POST document-status，按文档和内容版本对账
        alt 已持久化或幂等确认
            B-->>N: 204
            N->>P: 标记送达
        else 请求失败或未确认
            N->>P: 更新下次重试时间
        end
    end
    Note over P,N: processing 与 completed / failed 分开入列，业务按内容版本处理重复或晚到通知
```

- **下载和格式。** 直连固定源（下载超时由 `qa.file_timeout_seconds` 默认 `300` 秒控制，单件大小上限 `qa.file_max_bytes` 默认 `100,000,000` 字节 / 100 MB），要求 `200`、非空和大小上限。PDF 查文件签名及尾部标记，DOCX 查 Word 包结构及 `word/document.xml` 解压防炸弹校验（`_DOCX_XML_MAX_BYTES = 128 MiB`，按 ElementTree DOM 约 10 倍内存开销控制峰值约 1.3 GB；最大压缩比 `_DOCX_XML_MAX_RATIO = 200`；实测《客舱乘务员手册》`word/document.xml` 为 `19,034,070` 字节、`compress_size=1,804,137`、`ratio=10.55`），DOC 查复合文件头及 Word 流，TXT／Markdown 校验 UTF-8 文本。新推送不传摘要，迁移保留的旧内容按已登记摘要核对。下载、解析和向量请求在事务外运行。[下载实现](../../../src/preflight_ai/platform/qa_provider.py#L118) · [格式与入库校验](../../../src/preflight_ai/modules/qa/knowledge.py#L138)
- **实际分块与本地无 OCR 解析。** 默认 `QA_DOCREADER_ADDRESS` 留空时不依赖外部 WeKnora 服务，直接走本地无 OCR 解析器：TXT／Markdown 由 Python 线性计算行号切分，其中 Markdown 会按节识别围栏代码块与表格并在跨块拆分时重复表头；PDF 由 `pymupdf` 提取纯文本块与物理页码，去除页眉页脚与孤立页码并修复换行；DOCX 由 Python 标准库 `xml.etree.ElementTree` 流式解压（每次 64 KiB）后解析段落、多列 Markdown 表格及嵌套表格/`w:sdt` 控件。`chunk_max_chars` 默认 `1,000` 字符、`chunk_overlap_chars` 默认 `100` 字符（均通过 `config.yaml` 的 `qa` 节可配）；单文件切块上限 `_MAX_CHUNKS = 4096`。纯扫描件 PDF（无可提取文本）、老式 `.doc`（未配外部解析服务时）、超出 `4096` 块或触发 DOCX XML 大小/压缩比限制时，均直接登记中文 `PARSE_FAILED` 错误提示而不重试。[解析适配与切块](../../../src/preflight_ai/platform/qa_docreader.py#L60)
- **可选外部 DocReader（非必需）。** 仅当显式配置 `QA_DOCREADER_ADDRESS` 时才调用外部 gRPC `DocReader`（可配合 `tools/weknora-v0.9.1-qa-pdf.patch` 提供物理页 `source_blocks`），当前集成部署默认不启用外部 DocReader。[解析补丁](../../../tools/weknora-v0.9.1-qa-pdf.patch) · [解析回归](../../../tests/test_qa_weknora_pdf.py)
- **提交与回调。** 入库在下载、解析和向量请求进行期间按租约三分之一心跳续租，并在步骤间校验归属，终态事务再次检查租约、最新内容及墓碑。作废的迟到作业终止为 `superseded`，不能再次占用队列。文件服务超时、限流、部分 5xx，以及可选外部 DocReader 不可用或超时等临时故障按 30、60、120 秒延迟重试，耗尽三次重试才登记失败；格式、扫描件/`.doc`/切片超限/`word/document.xml` 解压异常及内容错误直接登记 `FILE_FETCH_FAILED`、`PARSE_FAILED` 或 `INDEX_FAILED`（`PARSE_FAILED` 保留具体中文失败原因）。通知按 `(document_id, 内容版本, status)` 唯一记录，收到 `204` 确认，否则按指数退避重发，上限 60 秒。失败日志仅含文档 ID、版本、状态、尝试次数及异常类，第三次起记 ERROR，不输出异常消息中的原文、URL 或凭证。Worker 连续步骤异常按 1、2、4、8、16、32、60 秒退避，正常执行后复位。业务持久化后再确认，忽略过时状态对最新内容的覆盖。[入库及通知循环](../../../src/preflight_ai/modules/qa/knowledge.py#L273) · [作业与通知租约](../../../src/preflight_ai/platform/qa_index_store.py#L226)

## 4. 在线问答、出处与重放

```mermaid
sequenceDiagram
    participant B as 业务后端
    participant A as QA API
    participant P as QA 数据库
    participant W as 问答循环
    participant M as 模型服务
    B->>A: POST ask，发送 session_id、request_id、question
    A->>P: 查发送 ID，锁会话并受理新轮
    alt 同 ID 同问题
        P-->>A: 已保存的轮次
    else 同 ID 异问题或同会话上一轮仍在处理
        A-->>B: 409 JSON
    else 受理新轮
        A->>P: 单条查询冻结 FAQ 快照和文档内容版本、标题
        A->>P: 落库轮次及首帧 faq_match
    end
    opt 已受理或原样重放
        par API 按本连接游标轮询
            A->>P: 读取持久化事件
            A-->>B: progress / delta / done
        and Worker 处理未完成轮次
            W->>P: 认领和续租，读取历史与冻结输入
            opt 需要语义匹配、改写或生成
                W->>M: 发起对应的结构化调用
                M-->>W: 结构化结果
            end
            W->>P: 保存进度和经验证的终态帧
        end
    end
    Note over B,A: 断线后用原三个字段重新 POST，从首帧重放
```

受理按会话串行，同会话的另一请求在前一轮未完成且未超时时返回 `CONVERSATION_BUSY`。PostgreSQL 的同一条查询同时固定 FAQ ETag 及已启用文档的 `(document_id, 内容版本, 标题)`，再以 `FOR KEY SHARE` 保护所选快照直到轮次引用提交，避免混用并发发生的两次发布或引用已回收快照。历史检索只读同会话最多 4 个成功轮，合计约 6,000 字符，供指代理解。Worker 在外部调用期间续租，提交时校验租约和截止时间，旧认领的结果无法覆盖新结果。[受理、快照和事件存储](../../../src/preflight_ai/platform/qa_turn_store.py#L249) · [Worker 续租](../../../src/preflight_ai/modules/qa/turns.py#L403)

### 4.1 标准 FAQ 与文档检索

```mermaid
flowchart TD
    Q["原问题 + 同会话近期成功问答"] --> H{"FAQ 已发布？"}
    H -->|否| F["failed · KNOWLEDGE_NOT_READY"]
    H -->|是| X{"唯一规范化精确命中？"}
    X -->|是| FAQ["faq_answered · 原标准答案及版本"]
    X -->|"没有精确命中"| C["词项和关键词排序 · 最多 8 项"]
    C --> M{"模型返回唯一合法同义 FAQ？"}
    M -->|是| FAQ
    M -->|"无候选或无明确命中"| S{"存在受理时冻结的可检索文档？"}
    X -->|"多个相同标准问"| S
    S -->|否| F
    S -->|是| R["原问题检索，或按历史指代先改写"]
    R --> L["SQL 词项命中计分"]
    R --> V["可选 · 兼容向量精确余弦，向量服务故障时跳过"]
    L --> B["RRF 按排名融合"]
    V --> B
    B --> K["可选 · 重排融合前 24 块取 top_k（默认 10），失败或未配置取融合前 top_k"]
    K --> E{"有证据？"}
    E -->|"首次无证据且尚未改写"| W["改写确有变化时再搜一次"]
    W --> G{"补查取得证据？"}
    G -->|否| U["unsupported"]
    G -->|是| A["生成段落、chunk_id 和引文"]
    E -->|"无证据且已改写"| U
    E -->|是| A
    A --> T{"草稿有缺口且给出新查询，仍可补查？"}
    T -->|是| AP["同版本范围再搜，找到新块才重答"]
    T -->|否| Z{"有回答且引用可核验？"}
    AP --> Z
    Z -->|"无回答"| U
    Z -->|"引用校验失败"| F2["failed · SOURCE_VALIDATION_FAILED"]
    Z -->|"回答及出处就绪"| D["supported 或 partially_supported"]
```

| 阶段 | 当前实现 |
|---|---|
| 输入联想 | `/suggestions` 对当前启用 FAQ 的标准问及关键词做子串和词项匹配，最多返回 5 项 ID、版本和问题。该接口可按需用于客户端展示。调试台也可使用已加载的标题在浏览器本地过滤 |
| FAQ 精确与同义 | 精确匹配做 NFC、首尾空白及尾部问号处理，唯一命中直接返回原答案。没有精确命中时按中文词项、拉丁词项和关键词召回最多 8 条，交模型判定是否完全同义。无词项重叠时可能无法进入候选。模型选中的 ID 必须属于候选，候选规范化问题须唯一 |
| 文档词项检索 | 入库与查询对中文正文使用 `jieba`（预置民航专业词典与去停用词）结合字母数字、条款号及 `section`/`clause` 元数据建索引；查询时先在数据库筛出含词项候选，再由 Python 执行 BM25 精排（含长度归一化、短语邻接加权与 `section`/`clause` 命中加权），默认返回 `retrieval_top_k=10` 条，限定冻结版本及 `completed` 内容 |
| 文档向量检索 | 可选 Embedding。切片向量归一化后存入 SQLAlchemy JSON 列。数据库流式读取同标识、同维度的兼容向量，Python 计算精确余弦并取正分候选。未配置重排时每路最多取 `retrieval_top_k`（默认 `10`）块，以 `1/(60 + rank)` 做 RRF 融合和去重。入库时向量失败按纯词项完成，可用 `--backfill-embeddings` 补齐；查询时向量失败只用词项路 |
| 可选重排 | 配置 Reranker 时每路取 24 块，融合后的前 24 块交重排服务打分，按分数取 `retrieval_top_k`（默认 `10`）块，同分保持融合顺序。服务故障或返回不完整时取每路前 `retrieval_top_k` 块的融合结果，与未配置一致 |
| 内部查询与补查 | 有历史指代时可先生成独立查询。首次无证据且尚未改写时可再搜一次。首次生成若无段落或有未覆盖项，且模型给出不同查询，剩余检索额度可用于补证，再次生成需要找到新块。每次认领执行最多发起两次文档检索。租约到期后重新认领仍沿用该轮冻结的版本范围 |

结构化模型的异常按 FAQ 匹配、检索改写和答案生成分别记录为 `FAQ_MATCH_FAILED`、`RETRIEVAL_FAILED`、`GENERATION_FAILED`；文档检索的数据库故障也记为 `RETRIEVAL_FAILED`，可选向量和重排服务故障只降级、不报错。轮次到期为 `TURN_TIMEOUT`。FAQ 未发布或文档分支缺少任何可检索版本时为 `KNOWLEDGE_NOT_READY`。具备文档范围并完成检索或生成后确定无依据时为 `unsupported`。[FAQ 排序和问答编排](../../../src/preflight_ai/modules/qa/turns.py#L430) · [融合与向量计算](../../../src/preflight_ai/modules/qa/knowledge.py#L363) · [SQL 检索](../../../src/preflight_ai/platform/qa_index_store.py#L349)

### 4.2 引文校验与 SSE

生成请求包含问题、近期会话和候选证据。证据只传 `chunk_id` 与片段正文，模型返回回答段落、实际引用和未覆盖项。程序验证引用 ID 属于本轮候选，在允许空白差异和标点容忍的前提下通过 `_ground_quote` 把引文定位回块内原文，再从保存的元数据读取格式、版本、标题、预览地址及位置；在模糊双字词句窗兜底匹配阶段，严格要求引文中的**所有数字 token**（`\d+(?:\.\d+)?`）与**所有否定词**（`不`/`未`/`无`/`非`/`禁止`/`严禁`/`不得`/`勿`/`否`）必须在候选句窗中同时出现，否则判定 `SOURCE_VALIDATION_FAILED`，防止模型改写数字或反转否定含义。PDF 引用是从 1 开始的物理页，TXT／Markdown 行区间是切片范围，Word 可用 `section`/`clause` 与原文摘录定位。模型不得在正文自写引用编号。编号由程序按来源顺序分配，部分覆盖追加未覆盖项。引文可回找只证明引用文字存在，正文主张与引文语义是否充分对应仍属于质量评测。[来源校验与响应组装](../../../src/preflight_ai/modules/qa/turns.py#L219)

`progress` 的阶段帧按处理进度保存，连接空闲约 10 秒发 SSE 注释心跳。程序先完成生成和出处校验，再在终态事务保存 `delta` 与 `done`，API 逐帧发送。正文以答案段为单位，FAQ 原答案整段发送。原 `session_id`、`request_id`、`question` 重发从第一个持久化事件开始播放，保留原内容版本、原标题及引文。新一轮或显式重试使用新的 `request_id`。[SSE 读取](../../../src/preflight_ai/app/qa_api.py#L99) · [持久化与超时](../../../src/preflight_ai/platform/qa_turn_store.py#L351)

## 5. 数据结构与事务边界

```mermaid
erDiagram
    qa_sync_heads ||..o{ qa_sync_receipts : "同资源类型和 ID 的操作历史"
    qa_faq_head }o..o| qa_faq_snapshots : "指向发布快照"
    qa_faq_current }o..o{ qa_faq_snapshots : "启用集合生成快照"
    qa_sessions ||--o{ qa_turns : "包含轮次"
    qa_faq_snapshots o|--o{ qa_turns : "冻结 FAQ ETag"
    qa_index_documents ||--o{ qa_index_versions : "包含内容版本"
    qa_index_versions ||--o{ qa_index_chunks : "包含切片"
    qa_index_versions ||--o{ qa_index_outbox : "登记进度与终态"
    qa_turns }o..o{ qa_index_versions : "inputs JSON 冻结引用范围"
```

虚线表示逻辑关系，实线表示对应的 FK 关系。文档表保存 `latest_version`、`active_version` 与启停、删除状态。版本表保存原件、元数据、格式、解析状态、作业租约及向量参数。切片按 `(document_id, version, position)` 定位，证据 ID 形如 `document_id/v1/1`。`qa_turns` 以 `(session_id, request_id)` 唯一，`inputs` 冻结文档范围，`events` 保存帧序列。账本受理、索引完成和轮次终态分别在短事务内落库，外部调用由 Worker 在事务外执行。PostgreSQL 任务认领采用行锁和 `SKIP LOCKED`，SQLite 测试路径使用 `BEGIN IMMEDIATE` 串行写入。[账本表](../../../src/preflight_ai/platform/qa_sync_ledger.py#L10) · [轮次表](../../../src/preflight_ai/platform/qa_turn_store.py#L134) · [索引表](../../../src/preflight_ai/platform/qa_index_store.py#L22)

新库先初始化 QA 表，再推全量并确认 FAQ 发布。旧库按 003 盘点、预演、执行及对账，保留历史帧、合法原件索引、在途任务和回调状态。迁移已受理操作可凭回执重发，历史版本水位用于阻止重用旧编号；退役文档也逐版本核对内容、状态、租约及版本集合。新业务推送、联想、新问答及 Worker 启动有数据库结构门禁，请求路径成功的检查缓存 10 秒，失败不缓存；已保存轮次可走原样重放路径。[结构门禁与迁移](../../../src/preflight_ai/platform/qa_migration.py) · [迁移步骤](migration-003.md)

## 6. 本机调试、技术边界及验证

| 调试台模式 | 数据源及能力 |
|---|---|
| 合成演示 | 临时 SQLite，使用正式 QA 路由和 Worker 编排，替身提供模型结果、业务文件及状态接收 |
| 本机持久库 | 只读检索本机持久 QA 索引，问答轮次保存在单独的临时 SQLite。用离线摘录回答有限问题。可按版本和页浏览切片。显式配置上传目录后，可通过专用管理入口上传、换件、改名改类及启停删除，复用同步账本和索引流程 |
| 联调转发 | 调试台持有服务凭证，只转发问答和联想。远端目标使用 HTTPS，HTTP 目标限回环。正式业务内网 HTTP 下载和回调遵循第 1 节的配置规则 |

调试台和真实业务服务的路由与数据边界各自独立。上传测试使用专用库或 schema 与原件目录；工作台认领仅限自己原件目录对应的前缀，正式 Worker 认领索引和回调时排除保留原件源 `https://qa-workbench-originals.invalid`。正式新轮的检索范围、显式旧范围的切片查询和补向量范围也排除该源，避免误共用 schema 时调试原文进入正式问答或外部向量服务；本机工作台明确允许读取自己的调试文档。该源只作本机原件标识，不发 HTTP 请求。管理入口加锁后核对当前原件目录前缀及对象键，仅允许修改本目录内的文档；其他来源只读，修改请求返回 `403`。仍须使用专用测试库或 schema。PostgreSQL 读写连接固定回环数值地址及显式端口，省略端口固定为 5432，避免环境变量重定向。浏览器在同一提问入口发问，按当前模式呈现帧、结果和来源。实际上传记录及解析结果在工作台文档管理中核对。[调试台服务](../../../tools/qa_workbench/server.py) · [本机问答](../../../tools/qa_workbench/library_chat.py) · [本机文件管理](../../../tools/qa_workbench/uploads.py) · [调试台验收记录](../../ai-work/tasks/qa-debug-workbench.md)

当前运行时默认采用本地无 OCR 解析器（PDF 用 `pymupdf`，DOCX 用标准库 XML 解析，无需依赖 WeKnora `QA_DOCREADER_ADDRESS`），应用侧由 Python 实现语义/结构切片、`jieba` + BM25 词项精排（含 `section`/`clause` 加权）、可选向量双路召回与重排、有限补查及严格引文校验。仓库现有 PostgreSQL 环境可带 `pgvector` 扩展，当前 QA 索引的物理列仍是 JSON 向量和文本词项。可选 Embedding 与 Reranker 只在获准的 dev 和测试环境使用。

**升级迁移与存量重推提示：** 由于检索分词已从早期单字/双字切分升级为 `jieba` 分词与 `1,000` 字符硬上限切块，存量已部署环境升级后应通过业务接口重新推送既有文档，以刷新 `qa_index_chunks` 中的 `terms` 词项与 `1,000` 字符切片边界。

**已知限制与合规提示：** `pymupdf` 采用 AGPL-3.0 双许可，对外商业或正式生产交付前须完成法务/商业授权核查或替换方案确认；若部署仍显式配置外部 `QA_DOCREADER_ADDRESS`，其远端 gRPC 路径的 Markdown 表格表头重复行为保持原样未改（仅本地 `_text_chunks` 的 `md` 解析路径支持表头重复）。WeKnora 原生 Agent、向量索引（如 HNSW）、PageIndex 类目录检索以及跨页表格重建是独立评测候选，采用前需要用同组样本对照召回、答案引用、时延和调用成本，验证内容版本切换及原件定位。[上游版本](https://github.com/Tencent/WeKnora/releases/tag/v0.9.1) · [上游 DocReader IDL](https://github.com/Tencent/WeKnora/blob/v0.9.1/docreader/proto/docreader.proto) · [早期设计与选型](../../ai-work/tasks/qa-agentic-rag.md)

已有自动回归覆盖同步回执、启停和索引切换、引文、SSE 重放、迁移及与 SOP／纪要同入口。真实文档解析验收覆盖本地 `DocReader()` 对真实手册的解析与 Gate-2 实网验收；业务验收需另行核对实际原件下载、状态落库、版本预览授权及真实模型效果。当前部署状态以环境核验为准。[合成与真实解析器测试](../../../tests/test_qa_integration.py) · [运行回归记录](../../ai-work/tasks/qa-v08-runtime.md) · [本地 dev 集成交接](../../ai-work/handoffs/qa-local-dev.md)
