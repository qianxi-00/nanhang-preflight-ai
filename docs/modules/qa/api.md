# AI 智能问答接口说明（V0.7 评审稿）

本说明面向业务后端，适用于在线调用。所有系统使用者共用一套由算法侧维护的文档知识库。算法服务负责标准 QA 匹配、语义联想、文档问答及会话上下文。业务侧负责页面交互、快捷词条和对话展示，点击快捷词条或联想候选时按所选 FAQ 展示对应标准答案。以下示例使用合成数据。 [OpenAPI 3.1 文件](openapi.json) · [Apifox 导入说明](https://docs.apifox.com/import-openapi-swagger)

## 调用顺序

| 场景 | 方向 | 方法与路径 | 响应 |
|---|---|---|---|
| 定期同步标准 QA | 算法定时 → 业务 | `GET /api/v1/qa-provider/snapshot` | `200` 标准 QA 快照或 `304` |
| 后台上传文件成功 | 业务 → 算法 | `PUT /api/v1/qa/documents/{document_id}/versions/{version}` | `202` 处理中或 `200` 已有终态 |
| 文件入库完成或失败 | 算法 → 业务 | `POST /api/v1/qa-provider/document-status` | `204` 状态已接收 |
| 后台禁用或删除文件 | 业务 → 算法 | `DELETE /api/v1/qa/documents/{document_id}/versions/{version}` | `204` 已停止检索 |
| 在线输入时获取标准问题联想 | 业务 → 算法 | `POST /api/v1/qa/suggestions` | `200` 标准问题候选列表 |
| 在线提交自由提问或接回中断的流 | 业务 → 算法 | `POST /api/v1/qa/ask` | `200` SSE |

双向调用各用独立的 Bearer 服务凭证，使用 HTTPS 与 UTF-8。文档检索自动使用本轮开始时已启用且索引就绪的共享知识。iPad 断网时由业务侧处理已同步快捷问答及提示。在线问答与 SOP、录音、计时和纪要任务独立。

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
| `done` | `error` | 失败时必填，含 `code` 与 `message` |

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
          "preview_url": "https://files.example.com/qa/doc-demo/v1.pdf"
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
| `quote` | `document`，必填 | 支撑对应正文的原文片段，容许解析造成的空白差异 |
| `preview_url` | `document`，必填 | 绑定原件版本的系统内只读预览地址，由算法入库时登记 |

正文的 `[1]` 对应 `sources[0]`，跨页时每个实际支撑页一条来源。业务端用 `preview_url` 打开对应版本。PDF 按 `page` 跳转，TXT 和 Markdown 按行号显示，Word 使用可核实的章节及引文定位。已完成轮次保留当时的文字和引用版本，供会话展示与重放。

| `done.status` | 响应说明 |
|---|---|
| `faq_answered` | 线上语义明确命中，返回标准答案原文及一条 FAQ 来源 |
| `supported` | 有充分依据，返回带实际引文的完整答案 |
| `partially_supported` | 返回有依据的内容、实际引文及未覆盖项 |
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
| `KNOWLEDGE_NOT_READY` | 尚无成功同步的标准 QA 快照，或文档分支所需的共享索引尚未就绪 |
| `FAQ_MATCH_FAILED` | 标准 QA 匹配服务故障 |
| `RETRIEVAL_FAILED` | 文档查询、向量召回或重排服务故障 |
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

## 3. 拉取标准 QA 快照

`GET /api/v1/qa-provider/snapshot` 由业务后端提供。算法启动时拉取，之后默认每 5 分钟检查更新。业务端返回全部已启用的标准 QA。算法校验快照并将有效 FAQ 写入算法侧 PostgreSQL，提交后记录该 ETag。某条记录禁用或删除后，从下一份快照移除。

| 字段 | 位置 | 中文说明 |
|---|---|---|
| `If-None-Match` | 请求头，选填 | 上一次成功提交的强 ETag，首次请求省略 |
| `ETag` | `200`/`304` 响应头 | 当前完整快照的强 ETag，有效内容有变更时必须更换 |
| `faqs` | 响应，必填 | 当前全部已启用的标准 QA，可为空 |
| `faqs[].faq_id` | 响应，必填 | 标准 QA 稳定 ID，全快照唯一 |
| `faqs[].version` | 响应，必填 | 标准问题、答案或参与匹配的元数据变更时更新 |
| `faqs[].question` / `answer` | 响应，必填 | 后台维护的标准问题和标准答案原文 |
| `faqs[].category` | 响应，选填 | 后台配置的问题分类 |
| `faqs[].keywords` | 响应，选填 | 后台已有的关键词标签，用作候选召回线索 |

后续请求头示例为 `If-None-Match: "qa-demo-v7"`。快照未变时返回 `304` 及同一 ETag，响应体为空。变更时返回 `200`，下例响应头为 `ETag: "qa-demo-v8"`。

```json
{
  "faqs": [
    {
      "faq_id": "faq-demo",
      "version": "v3",
      "question": "在哪里查看演示手册？",
      "answer": "请在资料页打开演示手册。",
      "category": "操作指导类",
      "keywords": [
        "演示手册"
      ]
    }
  ]
}
```

## 4. 提交知识文档入库

`PUT /api/v1/qa/documents/{document_id}/versions/{version}`。业务后端先保存上传原件及后台记录，再提交该文件版本。算法保存入库任务后返回 `202` 和 `processing`，业务据此展示「处理中」。算法 worker 随后下载原件、解析、分块并建立索引。

| 字段 | 位置 | 中文说明 |
|---|---|---|
| `document_id` | 路径，必填 | 后台分配的稳定文档 ID，用于后台记录、算法索引和引用对账 |
| `version` | 路径，必填 | 同一文档递增的不可变版本，格式为 `v1`、`v2` 等 |
| `file_name` | 请求体，必填 | 原文件名，含 `.pdf`、`.txt`、`.md`、`.docx` 或 `.doc` 后缀 |
| `file_url` | 请求体，必填 | 业务文件服务的内网 HTTPS 下载地址，须可读取该固定版本并在本次任务终态前保持有效 |
| `sha256` | 请求体，必填 | 原件字节的 SHA-256 小写十六进制摘要，用于核对下载内容和幂等提交 |

**请求示例** `PUT /api/v1/qa/documents/doc-demo/versions/v1`

```json
{
  "file_name": "演示手册.pdf",
  "file_url": "https://business.example.com/qa-files/doc-demo/v1",
  "sha256": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
}
```

**受理示例** `202 Accepted`

```json
{
  "document_id": "doc-demo",
  "version": "v1",
  "status": "processing"
}
```

相同文档和版本按原请求重发时复用已有任务。仍在处理返回 `202`，该版本已经可检索或已处理失败返回 `200` 和对应状态。同版文件信息冲突、旧版本重新提交或同一文档已有另一版本正在处理时返回 `409`。业务更换原件或重新发起已失败的入库时提交下一版本。

## 5. 回传文档入库结果

`POST /api/v1/qa-provider/document-status` 由业务后端提供。算法在文档索引生效或最终失败后主动回调。处理中的初始状态取提交接口的回执。业务后端按 `document_id` 和 `version` 更新后台记录，持久化后返回 `204`。

| 字段 | 位置 | 中文说明 |
|---|---|---|
| `document_id` | JSON，必填 | 与提交该文件时一致的后台文档 ID |
| `version` | JSON，必填 | 本次状态所属的文件版本 |
| `status` | JSON，必填 | `processing` 处理中，`completed` 已完成且可以被问答检索，`failed` 处理失败。回调只发送后两种终态 |
| `error.code` | JSON，失败时必填 | 故障阶段，取 `FILE_FETCH_FAILED`、`PARSE_FAILED` 或 `INDEX_FAILED` |
| `error.message` | JSON，失败时必填 | 可在业务后台展示的简明中文原因 |

**完成回调**

```json
{
  "document_id": "doc-demo",
  "version": "v1",
  "status": "completed"
}
```

**失败回调**

```json
{
  "document_id": "doc-demo",
  "version": "v1",
  "status": "failed",
  "error": {
    "code": "PARSE_FAILED",
    "message": "未能从文件读取可用正文。"
  }
}
```

算法只有在合法分块和索引已写入、检索版本生效后才发送 `completed`。后台的「已启用」是业务管理状态，「已完成」是该版本的入库状态。回调超时或未收到 `204` 时，算法用原状态重试。业务接到重复回调、已淘汰版本回调或禁用、删除后的迟到回调时返回 `204`，保留当前记录。终态先于提交回执到达时，保留先收到的终态。

## 6. 停用或删除文档

`DELETE /api/v1/qa/documents/{document_id}/versions/{version}`。路径字段与提交一致，业务使用该文档当前最新版本。算法将该版本及其更早版本移出共享检索范围，作业仍在进行时阻止其发布。成功或重复通知返回 `204`，响应体为空。较早版本的迟到停用请求不会影响更新版。业务后台负责管理列表及上传原件，算法依据引用保留规则处理旧索引和已完成问答的出处。

**请求示例** `DELETE /api/v1/qa/documents/doc-demo/versions/v1`

现有安全管理手册作为首批已知原件。运行时通过同一入库流程接收后台后续上传的支持格式。 [入库设计](design.md)

## HTTP 错误

适用于未进入 SSE 的失败。HTTP 错误体统一含 `code` 和 `message`，SSE 已建立后的业务失败使用 `done.error`。

| HTTP | `code` | 中文说明 |
|---|---|---|
| `401` | `UNAUTHENTICATED` | 服务凭证缺失或无效 |
| `403` | `FORBIDDEN` | 调用方凭证缺少相应的服务权限 |
| `409` | `REQUEST_ID_CONFLICT` / `CONVERSATION_BUSY` | 同一轮次 ID 对应不同问题，或该会话有另一轮正在处理 |
| `409` | `DOCUMENT_VERSION_CONFLICT` / `DOCUMENT_BUSY` | 文档版本冲突，或同一文档的另一版本正在处理 |
| `422` | `INVALID_REQUEST` | 入参错误，例如会话 ID 格式无效或问题为空 |
| `415` | `UNSUPPORTED_FILE_TYPE` | 提交的文件后缀超出当前支持范围 |
| `503` | `SERVICE_UNAVAILABLE` | 受理、联想或快照读取所需的依赖暂不可用 |

```json
{
  "code": "CONVERSATION_BUSY",
  "message": "当前会话已有问题正在处理。"
}
```

设备到业务端或业务端到算法的连接中断由业务端提示。请求已受理但流中断时复用原发送 ID，成功结束且没有资料支持时才展示无依据文案。
