# QA 调试台实施计划

**目标**　可在本机从浏览器测试问答 SSE、重放、联想和来源定位，并看到合成文档的入库回执、状态通知和停用反馈。

**架构**　由独立的 `python -m tools.qa_workbench` 绑定回环地址，使用网页原生 HTML/CSS/JS。合成模式用临时 SQLite、现有 QA API 和 Worker，以及可控的业务和模型替身。联调模式仅代理固定目标的问答和联想，使用本机环境变量提供算法服务凭证。发布服务、业务协议与 IDL 沿用 0.7.3。

## 契约与验证入口

- [x] 复核 `docs/modules/qa/api.md`、`docs/modules/qa/openapi.json`、`src/preflight_ai/app/qa_api.py` 与 API/Worker 集成用例。`ask` 使用恰好三个字段；重连重发原 JSON 并清空该轮正文。`suggestions` 成功但结果为空也说明当前有可用快照视图。实际输出为校验后的段落增量。
- [x] 在 `tests/test_qa_workbench.py` 从调试台 HTTP 入口验证页面、联想与问答、入库回执和通知、停用与旧轮重放。用本机替身校验联调代理的请求路径、凭证、错误和流透传。
- [x] 在 `tools/qa_workbench/sse.test.mjs` 验证按字节分段的 UTF-8、跨分片空行、心跳、合法终帧和无终帧中断。先运行测试观察功能缺失，再实现。
- [x] 实现 `tools/qa_workbench/__main__.py`、`server.py`、`demo.py` 和 `web/`。页面区分请求未受理、连接或协议错误和流内 `done.error`。展示逐帧数据、当前阶段、版本、引文、物理页或行区间。
- [x] 用浏览器验收合成联想、入库、部分覆盖、行定位与重放。测试 PDF 链接的物理页片段，检查桌面和窄屏。

## 验收结果（2026-11-27）

- `uv sync --locked` 成功。`uv run --locked pytest -q --basetemp=.runtime/pytest-workbench-final` 为 `219 passed, 4 skipped`，本轮使用本机默认测试环境。`node --check tools/qa_workbench/web/app.mjs` 成功，`node --test tools/qa_workbench/sse.test.mjs` 为 `3 passed`。
- Chromium 实测合成 FAQ 联想与命中，文档提交后业务替身收到 `completed`。文档问答先到达 `progress`，正文随后分两次 `delta` 到达，终帧为 `partially_supported`。引用 `[1]` 对应 `demo-handbook` `v1`，索引块范围第 1–3 行，原件高亮引文第 3 行，并显示未覆盖的导出问题。
- 停止接收后用同一请求 ID 重放，正文和结果一致。停用返回 204，旧轮仍可重放，使用同一问题发起的新轮为 `KNOWLEDGE_NOT_READY`。浏览器在 1264 像素为并排双栏，390 像素为单列，控件均在视口内。
- PDF 物理页验证了 `#page=N` 和带签名查询参数的 URL 保留。联调代理使用 HTTP 替身验证。使用实际业务后端、实际模型或浏览器内的业务 PDF 预览验收，需在获准的联调环境进行。

## 知识库浏览补充计划（2026-11-27）

- [x] 从正在运行的旧实例复现截图中的两条文档问题，均返回 `KNOWLEDGE_NOT_READY`。测试库的 `demo-handbook/v1` 已停用，同期标准 FAQ 仍返回 `faq_answered`。
- [x] 启动时沿用 QA 文档入库流程装载示例。停用后可提交新版本，旧版本切片和旧轮仍可查看。知识库浏览查询同一 SQLite 中的 FAQ 快照、文档版本和切片，每页 20 条。版本状态和检索状态分开显示，并显示通知状态。
- [x] 在「文档知识库」卡片增加浏览入口。答案来源可跳到对应版本的切片。流内错误码直接显示在对话。联调模式提示库内查看条件。
- `uv run --locked pytest -q tests/test_qa_workbench.py --tb=short` 为 `2 passed`。`uv run --locked pytest -q --basetemp=.runtime/pytest-workbench-browse` 为 `219 passed, 4 skipped`。`node --check tools/qa_workbench/web/app.mjs` 成功，`node --test tools/qa_workbench/sse.test.mjs` 为 `3 passed`。
- Chromium 实测启动时 v1 可检索，浏览入口显示 v1 切片、行区间和标准 FAQ 答案。连续收到三帧 `progress`、两帧 `delta` 和一帧 `done`。停用 v1 后新轮直接显示错误码，提交 v2 后新轮引用 v2，历史 v1 切片仍可查看，旧轮用原请求 ID 重放且仍引用 v1。浏览面板在 390 像素视口内没有横向溢出。
- 在可见终端启动 `uv run --locked python -m tools.qa_workbench --port 18121`。从该地址重新打开浏览器，验证首次文档问答即可返回 v1 来源，并可跳到切片 `demo-handbook/v1/1`。标准 FAQ 示例返回 `faq_answered`，行李托运示例返回 `unsupported`。本次测试使用本机合成库和业务、模型替身。

## 本机持久库前端

- 复现时 `18122` 没有监听，PostgreSQL 持久库有 1 份解析成功的手册及 16 个切片。原页面的浏览按钮只读取演示库。
- 从调试台首页点击「浏览持久知识库」可进入 `/library`。Chromium 在本机 `18122` 读到了手册 v1，分类为「安全管理」，状态为「解析成功、已启用」。页面列出物理第 1 至 16 页，实际展开第 1 个切片可见正文及 `/v1/1` 切片标识。首页模拟对话保留演示数据。
- `uv sync --locked` 成功。`uv run --locked pytest -q --basetemp=.runtime/pytest-library-final` 结果为 295 passed、5 skipped。`node --test tools/qa_workbench/sse.test.mjs` 结果为 3 passed。本机已配置的启动入口为 `uv run --locked python .runtime/qa_local_manual.py workbench`，使用 18122，复用持久库并以只读连接展示内容。

## 持久知识库问答

- 原问题在首页产生两条进度事件和终帧 `RETRIEVAL_FAILED`，来源数为零。首页问答连接演示库，演示回答器在没有召回时提供了空改写。持久库内同一查询可召回手册的定义段。
- 对照 V0.7 的在线问答流程、iPad V3 输入联想和后台 V6 文档列表。首页直接输入并发送，浏览器从已载入的有效标准问题筛选候选。问答用原有的 FAQ、文档检索、引文校验、SSE 链路。持久库模式使用离线原文摘录，语义 FAQ、跨段推理及真实模型质量仍需另验。
- 18122 实测「颠簸风险 是什么」得到 `supported`，5 帧，有 1 条手册 v1 引文。以 PyMuPDF 独立逐页比对，仅物理第 5 页命中整句。浏览器点击出处后在新页自动展开「切片 5 · 物理第 5 页」。相同请求重放的数据帧一致。
- Chromium 从后台「新增文档」上传自制 TXT 并填写分类，列表自动更新为「解析成功、已启用」，共 1 片。在首页直接问合成样本存放地点，回答与原句一致并指向该文件。回到管理页确认停用，再开新轮提问，结果为 `unsupported`、来源为 0。测试同时复现过一次旧进程文件名校验报错，切换到通过回归的最终版本后重新从页面上传成功。
- 从同一管理接口启用合成文件，改名与分类后保留内容 v1；再换成合成双页 PDF，实际本机 WeKnora DocReader 与 PostgreSQL 得到两片，分别对应物理第 1、2 页，终态通知已送达本机接收器。删除该测试记录后，手册仍是 v1、已启用、16 片。当前问答和文件管理共用本机专用 schema。
- `uv sync --locked` 成功。全仓使用本机隔离 PostgreSQL schema、SOP 数据库回归和真实 DocReader，345 项通过。`uv run --locked pytest -q tests/test_qa_workbench_extract.py tests/test_qa_workbench_chat.py tests/test_qa_workbench_uploads.py` 43 项通过。`node --test tools/qa_workbench/*.test.mjs` 17 项通过。重启本机服务后再次复验原问题、物理页逐字引文与重放。

[运行说明](../../modules/qa/runbook.md#本机问答调试台)
