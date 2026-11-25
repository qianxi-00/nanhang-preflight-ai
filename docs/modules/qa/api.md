# AI 智能问答接口契约

**V0.7 联调评审稿 · 2026-11-24**

业务后端维护标准 QA 和知识文档，算法服务定期拉取 QA、维护账号会话、处理提问并流式返回结果。机器可读的 OpenAPI 3.1 IDL 为 [openapi.json](openapi.json)，覆盖路径、头、查询参数、请求与响应字段、SSE 数据结构及示例。文中的标识、内容和地址用于联调演示。

## 1. 需求和原型的对应关系

V0.2 的问答助手章节已提出推荐、联想和引用，后台管理和正式问答接口留待后续展开。V0.7 明确了后台标准 QA 与知识文档的维护流程、离线标准 QA 优先、账号历史、关闭弹窗继续运行，以及文档依据的充分、部分和无依据分支。[V0.2 问答助手章节](../../需求文档/航前协作需求规格说明书V0.2.docx)

| 来源与操作 | 原型及需求口径 | 接口数据流 |
|---|---|---|
| 后台「问答知识」 | V6 展示问题、问题分类、标准答案和启用状态，以及筛选、编辑、删除、批量导入。XLSX 模板列为「问题分类 / 问题 / 标准答案」。V0.7 还规定启停、批量维护、标准问重名校验，并提及关键词、关联 SOP 和案例 | 后台保留管理权限、草稿校验和发布职责。成功发布后，后台将 `name`、`category`、`answer` 映射为快照字段。仅有效且可分发的条目进入快照。关键词和完整同义问分别映射为 `keywords` 和 `aliases`，可为空数组。关联 SOP 和案例留在后台维护 |
| 后台「知识文档」 | V6 提供文档名、分类、状态筛选和上传、禁用、删除。文件格式为 PDF、Word、TXT、Markdown。原型将文件写入 IndexedDB、将列表写入浏览器本地存储 | 业务后端承接上传、解析、发布和权限。算法按账号搜索可读的已发布版本，并按片段读取原文。上传成功与正文可检索各自有独立条件 |
| iPad 问答弹窗 | V3 提供悬浮入口、快捷问题、输入联想和对话区，命中逻辑基于内置数组、题目包含匹配及延时展示。V0.7 要求任意会议阶段可打开，关闭后可以恢复同一会话，交互不影响会议录音、计时和 SOP 流程 | iPad 通过业务后端获取快捷项和会话历史，使用 ID 与版本发问。发送语音时由业务端取得转写文本后走同一个接口 |
| V0.7 问答流程图与正文 | 标准 QA 优先，未命中再按网络状态分支。在线文档回答分充分、部分、无依据，系统故障单独提示 | 算法输出统一 SSE 终态及真实出处。设备断连时使用本地 FAQ 副本，恢复连接后补记离线轮次 |

核对材料为 V0.7 §2.5「AI知识问答」流程图及正文、§3.3「AI问答助手」、「AI知识库-问答管理」，以及后台原型的 QA 与文档分页、iPad 悬浮组件和本地问答处理函数。[V0.7 需求书](../../航前协作需求规格说明书V0.7.docx) · [后台 V6](<../../原型/后台V6(1).html#L1927>) · [iPad V3](<../../原型/ipad端V3(1).html#L56932>)

## 2. 调用方与接口

所有下列调用走 HTTPS。JSON 与 SSE 使用 UTF-8，时间使用 UTC RFC 3339。业务后端按当前登录会话校验账号，再传 `Authorization: Bearer <服务凭证>` 和 `X-User-ID`。同步专用调用使用独立权限，按发布快照取数。业务后端仅将应由终端消费的结果转发给 iPad，服务间凭证由服务端保管。`X-Request-ID` 是可选链路跟踪标识，业务幂等以对应 JSON 中的 `request_id` 为准。

| 提供方 | 方法与路径 | 作用 |
|---|---|---|
| 业务后端 | `GET /api/v1/qa-provider/faq/snapshot` | 算法定期拉取后台有效 QA |
| 业务后端 | `POST /api/v1/qa-provider/documents/search` | 搜索账号当前有权读取的已发布文档片段 |
| 业务后端 | `POST /api/v1/qa-provider/documents/read` | 读取精确版本的原文片段，供算法取证及业务端出处核对 |
| 算法 | `GET /api/v1/qa/faq/questions` | 获取快捷词条或输入联想 |
| 算法 | `GET /api/v1/qa/faq/snapshot` | 经业务后端向 iPad 分发离线快照 |
| 算法 | `POST /api/v1/qa/conversations` | 幂等创建账号问答会话 |
| 算法 | `GET /api/v1/qa/conversations` | 分页查询账号历史会话 |
| 算法 | `POST /api/v1/qa/conversations/{conversation_id}/messages` | 提问并以 SSE 获取回答 |
| 算法 | `GET /api/v1/qa/conversations/{conversation_id}/messages` | 分页读取会话问题及结果 |
| 算法 | `GET /api/v1/qa/conversations/{conversation_id}/messages/{turn_id}/events` | 恢复 SSE，或重连后补取未见事件 |
| 算法 | `POST /api/v1/qa/conversations/{conversation_id}/offline-messages` | 连接恢复后补记设备在断连期间的回合 |

带路径参数的联调示例使用 `conversation_id=conv-101`、`turn_id=turn-101`。

| 场景 | 请求示例 | 预期响应 |
|---|---|---|
| 首次同步后台 QA | `GET /api/v1/qa-provider/faq/snapshot` | `200` 完整快照，`ETag: "faq-20261124-03"` |
| 更新 iPad 副本 | `GET /api/v1/qa/faq/snapshot`，头 `If-None-Match: "faq-20261124-03"` | `304` 继续使用本地副本，或 `200` 全量换版 |
| 快捷问题、输入联想 | `GET /api/v1/qa/faq/questions?limit=10`。联想时追加 `query=演示资料` 并进行 URL 编码 | `200` 带快照版本的候选项 |
| 创建及恢复账号会话 | `POST /api/v1/qa/conversations`，体 `{"request_id":"create-101"}`。恢复时 `GET /api/v1/qa/conversations?limit=20` | `201` 新建，`200` 重发或查询 |
| 发问与查询历史 | `POST /api/v1/qa/conversations/conv-101/messages`，体 `{"request_id":"send-101","question":"如何查看演示签到记录和导出权限？","network_mode":"online"}`。历史用同路径 `GET ?limit=20` | `200` SSE 或历史分页 |
| 关闭弹窗后续收 | `GET /api/v1/qa/conversations/conv-101/messages/turn-101/events`，头 `Last-Event-ID: 3` | `200` 从第 4 帧开始。已收到终态时 `204` |
| 完全断连期间的发问补记 | `POST /api/v1/qa/conversations/conv-101/offline-messages`，体 `{"request_id":"send-103","question":"如何打开演示资料？","snapshot_version":"faq-20261124-03","occurred_at":"2026-11-24T06:00:00Z","selected_faq_id":"faq-101","selected_faq_version":"faq-101-v3"}` | `201` 存入原快照对应结果，`200` 复用已存记录 |
| 查文档、读出处 | `POST /api/v1/qa-provider/documents/search`，体 `{"query":"演示 签到 导出权限","limit":10}`。按候选调用 `POST /api/v1/qa-provider/documents/read`，体 `{"document_id":"doc-201","document_version":"rev-4","fragment_id":"section-8"}` | 各返回 `200`，先给候选定位，再给同版本原文 |

```mermaid
flowchart TD
    Admin["后台保存并发布标准 QA"] --> Sync["算法定期拉取并启用有效快照"]
    Sync --> Server["算法侧 FAQ 匹配"]
    Sync --> Cache["业务后端向 iPad 下发快照"]
    Ask["iPad 提交问题"] --> Reach{"算法服务可达？"}
    Reach -->|可达| Server
    Reach -->|不可达| Local["iPad 本地匹配 FAQ 或显示离线提示"]
    Cache --> Local
    Local --> Record["恢复连接后补记原轮次"]
    Server -->|明确命中| Faq["原样返回标准答案与版本"]
    Server -->|未命中| Mode{"本轮允许查在线知识？"}
    Mode -->|离线| Hint["返回固定离线提示"]
    Mode -->|在线| Read["搜索授权文档并读取原文"]
    Read --> Result["完整支持、部分支持、无依据或失败"]
    Faq --> Stream["SSE 与账号历史"]
    Hint --> Stream
    Result --> Stream
    Record --> History["账号历史"]
```

## 3. FAQ 发布与本地副本

1. 后台在保存和发布成功后形成不可变快照。新增、编辑、启停、删除或导入导致有效集合变更时生成新版本，停用或删除的条目从完整有效集合中移除。首版采用完整快照加条件请求，算法按可配置周期拉取。`ETag` 是带双引号的 `snapshot_version`，`304` 表示上次已同步版本仍有效。后台明确发布的空快照返回 `200` 和 `entries: []`。条件请求仅传一个先前成功收到的 ETag。
2. 算法校验版本、行 ID 唯一性、正文和必填字段，在完整落库后原子切换当前版本。超时、格式错误或拉取失败沿用最近一次成功快照。业务后端向 iPad 转发当前有效快照，iPad 原子替换账号缓存，退出登录后按设备账户策略清除或隔离缓存。离线生效时间以最后一次成功同步为准。
3. 快捷和联想使用已启用条目的标题、同义问法和关键词。点击携带 `selected_faq_id`、`selected_faq_version` 及该项标准问题。算法有可用快照时核对版本、启用状态和标准问题，过期或不一致时返回 `409 FAQ_SELECTION_STALE`，前台刷新候选。重复传输优先复用已经受理的轮次。
4. 自由输入对标准问题和业务维护的**完整同义问**做唯一匹配。首版两端共享同一规则与用例：NFC 正规化，首尾去 Unicode White_Space，ASCII 字母统一小写，移除结尾一个 `?`、`？` 或 `。` 后再去首尾空白。保留中间空白、数字、否定词和条件。零匹配或多条匹配视为未命中。关键词与部分字符串用于联想，任何明确命中都原样返回标准答案和其版本。

## 4. 网络模式与结果

`network_mode` 由已鉴权业务调用链传入，`online` 表示本轮允许访问在线知识服务。`offline` 在算法服务仍可达时同样可以用 SSE 返回结果，并严格限定在已同步 QA，本轮对文档提供方和模型的调用次数均为零。已按 `online` 受理后发生依赖超时，按实际故障输出。

| 情况 | 结果与前台动作 |
|---|---|
| 任一模式明确命中 FAQ | `faq_answered`，逐字显示标准答案，并标记标准问答来源 |
| 离线且未命中或本地没有可用快照 | `offline_faq_miss`，固定显示「对不起，您当前处于离线状态，知识问答暂不可用。」联网后可重新提交 |
| 在线且找到充分证据 | `supported`，显示正文和实际引用 |
| 在线且仅支持部分问题 | `partially_supported`，显示有证据的回答、实际引用及 `uncovered` 中的未覆盖问题 |
| 在线检索成功且无可用依据 | `unsupported`，固定显示「不好意思，无法回复您的问题」 |
| 在线检索失败 / 生成失败 | `retrieval_error` / `generation_error`，保留问题并显示重试 |
| 在线尚无已同步 FAQ / 轮次执行中断 | `faq_unavailable` / `execution_error`，提示稍后重试 |
| iPad 无法访问算法服务 | iPad 使用最后一份可用快照本地执行 FAQ；未命中或无快照时显示同一离线文案。该轮由设备产生，恢复连接后才补记到算法服务 |

设备按账号保存待补记请求的 `request_id`、问题、快照版本及发生时间。已有会话继续使用其 ID，断网期间新建的本地会话恢复后先用稳定的建会 `request_id` 换取服务端会话 ID。算法在快照保留期内按原快照重放匹配并保存结果，记录 `execution=device_cache`。原快照缺失且已超过补记窗口时返回 `410 FAQ_SNAPSHOT_EXPIRED`，设备保留原显示结果。设备没有有效快照时用 `snapshot_version: null` 补记固定离线回复，此时省略两个快捷项字段。算法的快照回溯窗口须覆盖约定的设备补记窗口。

业务后端遇到发问回执未知时首先使用同一 `request_id` 和同一请求体重试。若已在终端给出本地结果，恢复后补记仍复用同一 `request_id`。两条提交路径共享同一个会话级幂等空间，服务器以首次成功受理的记录为准，存在原轮次时通过历史中的 `request_id` 对账。

## 5. 文档检索与出处

仅在线且标准 QA 未命中后进入文档分支。算法可按证据缺口在预算内追加关键词或目录搜索，再读取选中的原文片段。业务知识服务在搜索和每次读取时校验账号、可选航班上下文、已发布状态和版本。航班上下文由业务后台绑定，涉及本班的事实须有该范围内的证据。

模型使用算法分配的本轮 `source_id`。最终文档来源包含 `document_id`、`document_version`、`fragment_id`、文档名、可得位置和实际原文引文。SSE 正文增量通过 `source_ids` 关联支持它的证据，前端可在对应正文下展示出处。点击出处由业务后端按当前账号重新读取同一版本；若权限撤销、文档禁用或版本不可读，显示出处不可用。算法存档原答案和出处，输出文档历史或重放文档结果前复核当前授权；无权时历史保留问题并返回 `result_hidden=true`、`result=null`，续流或重复发问的文档事件重放返回 `403`。

## 6. SSE、历史与重试

- 发问通过参数和身份检查并持久化后返回 `200 text/event-stream`。首帧 `accepted` 带轮次 ID。之后发送 `progress`、实际引用的 `source`、`answer_delta` 和 `done`。每帧用空行结束，`data` 为一行 JSON。浏览器端由业务层负责转发与消费。[SSE 编码及续连规范](https://html.spec.whatwg.org/multipage/server-sent-events.html)
- 只有已通过证据核验的正文可出流，`source` 先于引用它的增量，引用不完整的内容留在生成端审核。无依据、离线未命中可直接发送固定文本。下列示例以离线未命中作为最短完整路径，IDL 还包含部分支持和各种异常的完整流。
- `done` 在最终结果提交成功后发送，且恰好一次。失败时界面按 `done.status` 呈现，并以 `done.answer` 替换本轮临时内容。响应头发出前的参数、身份和受理错误使用 HTTP 与 JSON 错误体。传输中断视为回执未知。
- 关闭弹窗只停止当前展示，后台继续处理。重连请求用已应用事件号恢复，重放按 `turn_id + id` 去重。超过该轮最大已发布帧号的游标返回 `422`。流过期后从历史读取。会话一次允许一条运行中的问答，下一条可以在收到 `409 CONVERSATION_BUSY` 后按原请求重试。
- 同一会话的不同提交内容使用不同 `request_id`。显式重试用新 ID 和 `retry_of_turn_id`，关联同一问题的旧轮次，保留旧失败记录。允许重试已标记 `retryable=true` 的终态或恢复联网后的 `offline_faq_miss`，重试问题文本与原轮次一致。历史分页使用返回的 `next_cursor`，每条轮次保留原始问题、处理状态及实际使用的版本。模型上下文仅读取同账号会话内最近的必要且当前可见的成功轮次。

```text
id: 1
event: accepted
data: {"turn_id":"turn-104","request_id":"send-104","seq":4}

id: 2
event: progress
data: {"stage":"faq_match"}

id: 3
event: answer_delta
data: {"text":"对不起，您当前处于离线状态，知识问答暂不可用。","source_ids":[]}

id: 4
event: done
data: {"status":"offline_faq_miss","answer":"对不起，您当前处于离线状态，知识问答暂不可用。","sources":[],"uncovered":[],"retryable":false}

```

## 7. 联调确认项

业务后端的 `qa-provider` 路径、身份透传方式、标准 QA 分发范围、快照历史和终端使用期限、流式事件保留窗口及会话留存期限按本稿与各端确认。知识文档原件与真实检索数据到位后，通过 PDF、Word 和文本定位样本验证原文与版本一致性，并用真实文档评估无向量检索质量。首轮可使用合成数据核对 FAQ 同步、两种离线分支、账号隔离、幂等和 SSE 结构。
