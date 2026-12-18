# AI 智能问答接口说明（0.8.0）

本分支的算法实现按 0.8.0 契约受理业务推送。业务按同一时点完成存量同步和对账，再依次推送增量。18117 自 2026-11-30 起按 0.8.0 运行，同一端口接受 HTTP 和 HTTPS；切换步骤见[运行说明](runbook.md)。

本说明面向业务后端，适用于在线调用。所有系统使用者共用一套由算法侧维护的文档知识库。算法服务负责标准 QA 匹配、语义联想、文档问答及会话上下文。业务侧负责页面交互、快捷词条和对话展示，点击快捷词条或联想候选时按所选 FAQ 展示对应标准答案。以下示例使用合成数据。 [OpenAPI 3.1 文件](openapi.json) · [Apifox 导入说明](https://docs.apifox.com/import-openapi-swagger)

## 调用顺序

| 场景 | 方向 | 方法与路径 | 响应 |
|---|---|---|---|
| 后台变更标准问答 | 业务 → 算法 | `POST /api/v1/qa/sync/faqs` | `200` 逐条操作回执 |
| 后台变更文件或分类 | 业务 → 算法 | `POST /api/v1/qa/sync/documents` | `200` 逐条操作回执 |
| 获取已推送的固定版本原件 | 算法 → 业务文件服务 | `GET {file_url}`，地址由业务提供 | `200` 原件字节 |
| 文件开始解析、成功或失败 | 算法 → 业务 | `POST /api/v1/qa-provider/document-status` | `204` 已接收 |
| 在线输入时获取标准问题联想 | 业务 → 算法 | `POST /api/v1/qa/suggestions` | `200` 标准问题候选列表 |
| 在线提交自由提问或接回中断的流 | 业务 → 算法 | `POST /api/v1/qa/ask` | `200` SSE |
| 只读查询知识库就绪诊断状态 | 业务 / 运维 → 算法 | `GET /api/v1/qa/readiness` | `200` FAQ 与文档就绪统计 |

联调内网使用 HTTP 与 UTF-8，问答和 SOP 入站默认使用独立的 Bearer 服务凭证；受控的单一凭证测试部署可设置 `QA_SHARE_SOP_INGRESS_TOKEN=true`，使问答 API 与 SOP API 均只接受 `SERVICE_TOKEN`，拒绝旧问答入站 token。此选项只影响算法入站。QA 状态回调仍由 `QA_PROVIDER_TOKEN` 鉴权，原件下载仍由 `QA_FILE_TOKEN` 鉴权，互不替代。业务环境若已配置 HTTPS，也可沿用。文档检索自动使用本轮开始时已启用且索引就绪的共享知识。iPad 断网时由业务侧处理已同步快捷问答及提示。在线问答与 SOP、录音、计时和纪要任务独立。

## 1. 在线提问与重连

`POST /api/v1/qa/ask` · `Content-Type: application/json` · `Accept: text/event-stream`

| 请求字段 | 类型 | 必填 | 中文说明 |
|---|---|---|---|
| `session_id` | string | 是 | 业务后端在首次提问前生成的小写 UUID v4。继续当前会话时复用，开启新会话时重新生成 |
| `request_id` | string | 是 | 会话内唯一的一次发送 ID。传输重连复用 |
| `question` | string | 是 | 用户实际提交的文字，包括经业务侧确认后的语音转写。去掉首尾空白后须有内容，最长 2,000 字符 |

```json
{
  "session_id": "c2dabdf0-42fb-4e77-8edf-31100da5d800",
  "request_id": "ask-demo-01",
  "question": "怎么查看演示记录，能导出吗？"
}
```

算法在首次发问时建会话，并按 `session_id` 读取近期有效问答来理解追问。同一会话同一时间受理一个未完结轮次。关闭弹窗后重新打开时继续使用同一会话 ID。流断开后问答作业继续，业务后端原样重发三个字段即可接回原轮。重放从该轮开头开始，业务侧先清空该轮的临时正文。用户主动重试已失败的轮次时，在原会话内分配新的 `request_id`。会话 ID 由业务后端生成并与当前聊天绑定，作为服务间内部标识。

上一轮结束后，追问使用同一个 `session_id` 和新的 `request_id`。算法用已经受理的问答解析「这份记录」的指代。

```json
{
  "session_id": "c2dabdf0-42fb-4e77-8edf-31100da5d800",
  "request_id": "ask-demo-02",
  "question": "这份记录可以在哪一页查看？"
}
```

### SSE 帧

实际传输按 `event: <名称>` 和 `data: <单行 JSON>` 发送，每帧以空行分隔。处理期间可收到注释心跳。收到 `done` 后本轮结束。文档答案通过整轮依据校验后按段发送正文，业务端拼接 `delta.text` 并用 `done.answer` 对齐最终展示。

| 事件 | 数据字段 | 中文说明 |
|---|---|---|
| `progress` | `stage` | `faq_match` 匹配标准 QA，`document_search` 检索文档，`answer_generation` 组织及核验答案 |
| `delta` | `text` | 正文增量，原样拼接，包含必要换行 |
| `done` | `request_id` | 关联本轮发送 ID |
| `done` | `status` | 问答结果，取值见下表 |
| `done` | `answer` | 完整正文或固定提示。部分覆盖时正文包含未覆盖提示 |
| `done` | `sources` | FAQ 来源或按正文首次引用顺序排列的实际文档来源 |
| `done` | `uncovered` | 资料未覆盖的问题点。部分覆盖时至少一项，其余为空数组 |
| `done` | `error` | 失败时必填，含 `code` 与 `message`；当 `code=KNOWLEDGE_NOT_READY` 时可附带诊断 `detail`（`faq_snapshot_missing` / `no_active_documents` / `documents_processing`） |

**部分覆盖示例，按事件顺序展开**

```json
[
  {"event": "progress", "data": {"stage": "faq_match"}},
  {"event": "progress", "data": {"stage": "document_search"}},
  {"event": "progress", "data": {"stage": "answer_generation"}},
  {"event": "delta", "data": {"text": "进入演示记录页即可查看。[1]"}},
  {"event": "delta", "data": {"text": "\n\n资料未覆盖：演示记录能否导出。"}},
  {
    "event": "done",
    "data": {
      "request_id": "ask-demo-01",
      "status": "partially_supported",
      "answer": "进入演示记录页即可查看。[1]\n\n资料未覆盖：演示记录能否导出。",
      "sources": [
        {
          "type": "document",
          "document_id": "doc-demo",
          "version": "v1",
          "title": "演示手册.pdf",
          "format": "pdf",
          "section": "演示记录",
          "clause": "2.1",
          "page": 2,
          "quote": "进入演示记录页即可查看。",
          "preview_url": "http://files.example.com:8080/qa/doc-demo/v1.pdf"
        }
      ],
      "uncovered": ["演示记录能否导出"]
    }
  }
]
```

| 来源字段 | 适用类型 | 中文说明 |
|---|---|---|
| `type` | 全部，必填 | `faq` 表示标准 QA，`document` 表示文档引文 |
| `faq_id` | `faq`，必填 | 标准 QA 的稳定 ID |
| `document_id` | `document`，必填 | 后台分配并登记至算法知识库的文档稳定 ID |
| `version` | 全部，必填 | 实际返回答案所用的 FAQ 版本或所引用文档的不可变版本 |
| `title` | `document`，必填 | 文档名称 |
| `format` | `document`，必填 | 文件格式，取 `pdf`、`txt`、`md`、`docx`、`doc` |
| `section` / `clause` | `document`，选填 | 原文可核实的章节标题和条款号 |
| `page` | PDF 必填 | 从 1 开始的原 PDF 物理页序号 |
| `start_line` / `end_line` | TXT 和 Markdown 必填 | 原文本起止行号，从 1 开始，含两端。单行时两值相同 |
| `quote` | `document`，必填 | 所引用知识切片的完整原文（经内部引文核验通过后按片级归并回传） |
| `preview_url` | `document`，必填 | 绑定原件版本的系统内只读预览地址，由算法入库时登记 |

正文的 `[1]` 对应 `sources[0]`，同一知识切片在整轮回答内按首次引用顺序归并为 1 条来源并共享同一编号（`[N]`），不按子句拆散重复回传。业务端用 `preview_url` 打开对应版本。PDF 按 `page` 跳转，TXT 和 Markdown 按行号显示，Word 使用可核实的章节及引文定位。已完成轮次保留当时的文字和引用版本，供会话展示与重放。

| `done.status` | 响应说明 |
|---|---|
| `faq_answered` | 线上整问语义明确命中，原样返回标准答案及一条 FAQ 来源 |
| `supported` | 有充分依据，返回带实际引文的完整答案（来源可为文档 `type=document`、启用标准 QA 正文 `type=faq` 或二者组合） |
| `partially_supported` | 返回有依据的内容、实际引文及未覆盖项（来源可为文档、标准 QA 正文或二者组合） |
| `unsupported` | 已完成判断且无知识支撑，固定回复「不好意思，无法回复您的问题」 |
| `failed` | 返回失败提示及错误对象，来源和未覆盖项为空 |

**标准 QA 命中时的 `done.data`**

```json
{
  "request_id": "ask-demo-02",
  "status": "faq_answered",
  "answer": "请在资料页打开演示手册。",
  "sources": [{"type": "faq", "faq_id": "faq-demo", "version": "v3"}],
  "uncovered": []
}
```

**生成失败时的 `done.data`**

```json
{
  "request_id": "ask-demo-03",
  "status": "failed",
  "answer": "知识问答暂不可用，请稍后重试。",
  "sources": [],
  "uncovered": [],
  "error": {"code": "GENERATION_FAILED", "message": "答案生成失败，请稍后重试。"}
}
```

| 流内 `error.code` | 处理场景 |
|---|---|
| `KNOWLEDGE_NOT_READY` | 标准 QA 尚未完成初始化，或文档分支所需的共享索引尚未就绪。`error.detail` 区分：`faq_snapshot_missing`（FAQ 快照缺失）、`documents_processing`（尚无生效文档且存在解析中文档）、`no_active_documents`（无生效文档，如尚无启用 FAQ 或所有已导入文档已停用/失败）。当已发布且存在启用的 FAQ 且知识库中未配置任何未删除文档（纯 FAQ 模式）时，未命中 FAQ 将直接返回 `unsupported` 而非 `KNOWLEDGE_NOT_READY` |
| `FAQ_MATCH_FAILED` | 标准 QA 匹配服务故障 |
| `RETRIEVAL_FAILED` | 文档检索或查询改写失败。可选的向量召回和重排服务故障时自动降级，不单独报错 |
| `GENERATION_FAILED` | 答案生成服务故障或结果格式无效 |
| `SOURCE_VALIDATION_FAILED` | 实际引文无法定位或与来源不一致 |
| `TURN_TIMEOUT` | 已受理轮次超过服务端时限 |

## 2. 在线标准问题联想

`POST /api/v1/qa/suggestions`。业务端输入防抖后调用，按响应顺序显示最多 5 条有效问题。候选携带 FAQ ID 与版本，以便业务端在点击时核对当前有效版本并展示其标准答案。联想请求独立于发送轮次，业务侧按最新输入消费响应。

| 字段 | 位置 | 中文说明 |
|---|---|---|
| `query` | 请求，必填 | 当前输入文本，去掉首尾空白后须有内容，最长 200 字符 |
| `items` | 响应，必填 | 按相关度降序排列的候选。成功且无候选时为空数组 |
| `items[].faq_id` | 响应，必填 | 有效标准 QA 的稳定 ID |
| `items[].version` | 响应，必填 | 此候选对应的标准 QA 版本 |
| `items[].question` | 响应，必填 | 后台维护的标准问题原文 |

```json
{"query": "手册在哪里"}
```

```json
{
  "items": [
    {"faq_id": "faq-demo", "version": "v3", "question": "在哪里查看演示手册？"}
  ]
}
```

## 3. 后台推送知识变更

算法提供 `POST /api/v1/qa/sync/faqs` 和 `POST /api/v1/qa/sync/documents`。业务将后台记录和待发送操作一起保存，提交后立即推送。`items` 至少包含一条操作，建议每批最多 100 条。单条变更放进长度为 1 的数组。对同一业务 ID 按操作版本顺序发送。

### 请求字段

| 字段 | 适用操作 | 约定 |
|---|---|---|
| `faq_id` 或 `document_id` | 全部，必填 | 对应接口的稳定业务 ID。删除后重建分配新 ID |
| `operation` | 全部，必填 | `create` 新增、`update` 修改、`enable` 启用、`disable` 停用、`delete` 删除 |
| `version` | 全部，必填 | 该 ID 的操作版本。新记录从 `v1` 开始，每次加一，最多九位数字，超时重发沿用原值 |
| `question`、`answer` | FAQ 新增、修改，必填 | 完整标准问题与标准答案。`category`、`keywords` 可选，表示 FAQ 分类与标签 |
| `file_name`、`file_url` | 文件新增、修改，必填 | 展示文件名（含对应格式后缀）和固定版本 HTTP 或 HTTPS 原件地址。支持 PDF、TXT、Markdown、DOCX 和 DOC |
| `category` | **文件新增、修改，必填** | 后台当前文件分类，字符串。缺失、`null`、空串、纯空白均返回该条错误。修改时传修改后的完整值 |

启用、停用和删除只传 ID、`operation`、`version`。新增初始停用，保存时选择启用的记录可以同批按序发 `create` 和 `enable`。修改继承已有启停状态。FAQ 保存完整新内容，启用的 FAQ 在受理后即供新联想和问答使用。

```json
{"items":[
  {"faq_id":"faq-demo","operation":"create","version":"v1","question":"演示手册在哪里？","answer":"在资料页打开演示手册。"},
  {"faq_id":"faq-demo","operation":"enable","version":"v2"}
]}
```

### 文件改名、改分类和换件

文件服务为每份原件分配稳定的 `file_url`。同一地址始终返回同一份字节，替换原件必须分配新地址。对同一 `document_id`，算法将请求中的 `file_url` 与**最新受理的原件地址**比较。这里比较最新受理版本，即使该版本尚在解析、此前的旧版仍在服务。业务直接提供原件地址，下载凭证单独配置，不要求业务计算或传摘要。

| 后台操作 | 同步处理 | 问答与状态 |
|---|---|---|
| 新增文件，或 `update` 带新原件地址 | 以这次操作版本登记新内容，入队下载、解析、切片并建立索引 | 已启用文档普通换件时继续用上一生效版，新版成功后一次切换。新版失败时上一生效版继续服务 |
| `update` 沿用原件地址，仅改名、分类或两者一起改 | 事务内更新最新内容版本及当前检索版本的展示元数据和操作版本；新版在途或失败、旧成功版仍在服务时也更新旧版展示名和分类。保留不可变原件、内容版本、切片、物理页定位和向量。额外下载、解析、切片、向量化和索引作业均为零 | 保留该内容版本的解析进度与启停状态。后续新轮次使用更新后的适用标题，已受理轮次保留其冻结的标题，已完成轮次重放原回答和来源 |
| `enable` / `disable` | 启用当前内容版本的成功索引，内容仍在处理时等完成。停用立即移出新轮次检索范围 | 后到的解析回调只改变解析进度。重新启用时复用已有索引 |
| `delete` | 移出新轮次检索范围，记录删除操作版本，阻止旧作业发布 | 已完成轮次按历史保留规则重放 |

**合成示例**：先新增 `v1`、启用 `v2`，之后同时改文件名和分类。后端发送以下 `v3`，沿用新增时的原件地址与文件格式。

```json
{"items":[{"document_id":"doc-demo","operation":"update","version":"v3","file_name":"资料使用说明.pdf","file_url":"http://files.example.com:8080/qa/doc-demo/v1.pdf","category":"培训资料"}]}
```

此时操作回执对应 `v3`，索引、预览与引文仍绑定内容 `v1`。如果 `v1` 正在解析，原作业继续，完成时回调 `v1`。随后使用新地址替换原件（例如 `v4`）才产生下一内容版本和新一轮解析。紧急撤回旧内容时先推停用，收到受理结果后换件。

### 逐条回执与重试

合法批次返回 `200`，`items` 与请求逐项、同序对应。`ok` 表示已持久化，需入库的任务也已登记。文件是否解析成功由状态回调报告。

```json
{"items":[{"document_id":"doc-demo","version":"v3","result":"ok"}]}
```

| `result` | 附加字段 | 业务处理 |
|---|---|---|
| `ok` | 业务 ID、`version` | 结束本次发送。已受理的同版同内容请求重发返回原成功结果 |
| `retry` | 业务 ID、`version`、`expected_version` | 有版本缺口。先补期望版本，再重发当前操作 |
| `error` | `message`，合法可回显的 ID 和 `version` | 单条字段、生命周期或同版内容冲突。按位置定位错误，修正未受理项后用原待接收版本重发 |

合法的其他项分别生效。整批响应丢失可原样重发，已受理的旧事件不会重写当前状态。只有本条操作受理后才推进其期望版本。

## 4. 业务文件服务与状态回调

**读取原件。** `GET {file_url}` 由业务文件服务提供。算法按配置的文件源和凭证获取固定版本字节，校验非空、大小及实际格式。提交地址的协议、主机和端口须匹配 `QA_FILE_ORIGIN`，支持携带查询参数，地址不能含用户信息或片段。下载和状态回调均不跟随跳转。文件名供展示，改名应保留原格式后缀。前端通过授权预览定位到问答引用的固定版本，PDF 使用物理页号。历史预览在引用保留期内可用。

**回传进度。** `POST /api/v1/qa-provider/document-status` 由业务后端提供。解析进度与启停分别维护。业务新建原件或换件时将该内容版本置为 `pending`，算法发送后续三种状态。

| 显示 | `status` | 落库时机 |
|---|---|---|
| 待同步 | `pending` | 业务已保存新原件，等待投递或 Worker 领取 |
| 解析中 | `processing` | Worker 开始读取与处理该内容版本 |
| 解析成功 | `completed` | 切片及索引持久化成功。只有当前已启用的就绪内容才向新问答发布 |
| 解析失败 | `failed` | 终态失败，附 `error.code`（`FILE_FETCH_FAILED`、`PARSE_FAILED`、`INDEX_FAILED`）及可展示的 `error.message` |

```json
{"document_id":"doc-demo","version":"v1","status":"completed"}
```

业务用 `document_id` 和**内容版本**更新解析状态。改名、改分类和启停本身均不触发解析状态回调。已收到终态时忽略迟到的 `processing`，重复通知、旧内容或已删除记录的通知也返回 `204`。回调成功确认或忽略后返回空体，未收到 `204` 时算法重试同一通知。

## 5. 只读知识就绪诊断

`GET /api/v1/qa/readiness`（测试台 BFF 代理路径：`GET /api/qa/readiness`），使用与在线问答相同的 Bearer 服务凭证鉴权，不修改任何数据库状态。用于业务侧、运维脚本或测试台排查 `KNOWLEDGE_NOT_READY` 根因。

| 响应字段 | 类型 | 中文说明 |
|---|---|---|
| `ready` | boolean | 问答服务当前是否具备可用知识（文档就绪或仅 FAQ 模式就绪时为 `true`） |
| `faq_etag` | string \| null | 当前生效且快照行存在的 FAQ 快照 ETag；快照缺失时为 `null` |
| `enabled_faq_count` | integer | 当前生效快照中的已启用标准问答条数 |
| `active_doc_count` | integer | 已启用且存在已完成索引版本的生效文档数 |
| `processing_doc_count` | integer | 最新版本处于 `pending` / `processing` 状态的未删除文档数 |
| `failed_doc_count` | integer | 最新版本处于 `failed` 状态的未删除文档数 |
| `detail` | string | 就绪诊断码：`ready`、`faq_only`、`faq_snapshot_missing`、`documents_processing`、`no_active_documents` |

```json
{
  "ready": true,
  "faq_etag": "push:demo",
  "enabled_faq_count": 3,
  "active_doc_count": 2,
  "processing_doc_count": 0,
  "failed_doc_count": 0,
  "detail": "ready"
}
```

## HTTP 错误

适用于未进入 SSE 的失败。HTTP 错误体统一含 `code` 和 `message`，SSE 已建立后的业务失败使用 `done.error`。

| HTTP | `code` | 中文说明 |
|---|---|---|
| `401` | `UNAUTHENTICATED` | 服务凭证缺失或无效 |
| `403` | `FORBIDDEN` | 调用方凭证缺少相应的服务权限 |
| `409` | `REQUEST_ID_CONFLICT` / `CONVERSATION_BUSY` | 同一轮次 ID 对应不同问题，或该会话有另一轮正在处理 |
| `422` | `INVALID_REQUEST` | 入参错误，例如会话 ID 格式无效或问题为空 |
| `503` | `SERVICE_UNAVAILABLE` | 受理、联想或推送存储所需的依赖暂不可用 |

```json
{
  "code": "CONVERSATION_BUSY",
  "message": "当前会话已有问题正在处理。"
}
```

设备到业务端或业务端到算法的连接中断由业务端提示。请求已受理但流中断时复用原发送 ID，成功结束且没有资料支持时才展示无依据文案。
