# QA 0.8.0 运行改造

## 计划

以已确认的 0.8.0 HTTP 推送、问答与联想、业务下载及状态回调为验收入口，在独立 SQLite 数据库和 PostgreSQL schema 执行合成场景。

1. 先运行红色测试，覆盖逐 ID 操作回执、并发重发、FAQ 标准答案与轮次重放。
2. 实现文档内容版本、启停及索引切换，验证改名和分类的额外调用为零，在途、失败和晚到回调按内容版本对账。
3. 接入 API、Worker、编号迁移和本机调试台。保留旧轮次引用，核对存量映射与初始化边界。
4. 审阅实现，运行锁定依赖全仓测试、独立 PostgreSQL 与 SOP 回归，记录实际覆盖和待联调事项。

## 实施与回归

- 两个正式同步入口的初次 HTTP 红测均返回 404。实现逐 ID 事务和持久回执后，测试覆盖同版并发重发、异载冲突、补号、停用、删除，以及同批合法项继续受理。中文批次曾受原问答请求体上限影响而返回 422。现同步请求可由 `QA_SYNC_MAX_BYTES` 配置，默认 1 MiB，已测恰好等于和超出一字节的边界。既有成功操作在文件源地址配置轮换后仍能重放。
- 新建 FAQ 和文件默认停用，业务推送 `enable` 后发布。文件改名、改分类沿用最新原件 URL 时，仅更新元数据和操作版本。单测核对下载、解析、向量调用、切片、作业及进度通知。换件按内容版建索引，成功时切换，失败时继续服务旧成功版。停用或删除立即影响新轮次，检索时仍能定位历史原件。
- 并发回归复现了先取文档、再取 FAQ 时可能取得从未同时生效的组合。正式问答现用同一条 SQL 读取 FAQ、文档内容版本及展示名，并将结果随请求持久化。原问题、原请求 ID 重放原答案、原标题和来源。旧库升级前的新问答、联想及推送受结构检查保护，已保存的轮次仍可重放。
- 新库用[首批发布工具](../../../tools/qa_confirm_faq.py)核对业务清单。存量库用[003 迁移工具](../../../tools/qa_migrate.py)盘点、演练、事务迁移并对账。覆盖旧快照、历史引用、在途作业、待送回调、已删 ID、编号预留和原样重发。正式操作步骤见[迁移说明](../../modules/qa/migration-003.md)。

| 验证环境与命令 | 结果 |
|---|---|
| `uv sync --locked`，`uv run --locked pytest -q -rs` | 新增迁移 HTTP 重放断言后最终全仓 278 通过、5 个外部依赖用例跳过，27.62 秒 |
| 注入 `QA_TEST_INDEX_DATABASE_URL`、`SOP_V07_TEST_POSTGRES` 和 `QA_TEST_DOCREADER_ADDRESS` 后运行同一全仓测试 | 本机隔离 PostgreSQL schema 和 WeKnora v0.9.1 实例，282 通过、0 跳过，161.15 秒。覆盖 QA、SOP 与纪要。合成 PDF 经过正式推送入口、下载、物理页解析、进度回调、问答与重放。业务服务及模型使用替身 |
| 补充迁移验收：`uv run --locked pytest -q tests/test_qa_v08_migration.py tests/test_qa_v08_faq_confirm.py tests/test_qa_v08_gate.py`，在 PostgreSQL 上另含 SOP 专项 | SQLite 17 通过，隔离 PostgreSQL 及 SOP 18 通过。直接对同一 `/ask` 请求比较迁移前后的 `progress`、`delta`、`done` 三帧，响应字节、原标题、页码及预览地址一致 |
| `uv run --locked pytest -q tests/test_qa_v08_sync.py` | 中文批量及字节上限、混合回执、配置轮换和历史重发，4 通过 |
| `node --check tools/qa_workbench/web/app.mjs`、`node --test tools/qa_workbench/sse.test.mjs` 与本机浏览器 | 3 项前端测试通过。合成文档经 `create v1 → enable v2` 就绪，改名改类操作 `v3` 仍引用内容 `v1`，停用 `v4`、启用 `v5` 后恢复同一切片 |

## 内网 HTTP 联调

2026-11-27 确认后端与算法在联调内网使用 HTTP。独立分支 `agent/qa-next` 完成文件推送、固定版本原件下载、业务状态回调、SSE 引用和调试台 HTTP 预览。部署可继续使用 HTTPS。`QA_FILE_ORIGIN` 按协议、主机和端口匹配，`QA_PROVIDER_BASE_URL` 单独配置，下载和回调均禁止跟随跳转。双向 Bearer 各自配置。业务可用 Nacos 注入算法地址和凭证，算法进程从环境变量读取源地址与凭证。

- 先复现 HTTP 文件推送返回 `503`、文件创建和更新的契约校验失败，以及调试台拒绝 HTTP PDF 预览。修复后覆盖精确 FAQ、HTTP 文件入库、处理和完成回调、物理页引用、同 URL 改名、停用与旧轮重放。HTTPS TXT 仍有回归覆盖。
- `uv sync --locked` 成功。`uv run --locked pytest -q -rs --tb=line` 得到 342 通过、5 跳过，已包含真实回环 HTTP 下载和回调。`node --test tools/qa_workbench/*.test.mjs` 得到 17 通过。
- 同一套 pytest 启用 `QA_TEST_INDEX_DATABASE_URL`、`SOP_V07_TEST_POSTGRES` 和 `QA_TEST_DOCREADER_ADDRESS`，使用本机隔离 PostgreSQL schema 及 WeKnora v0.9.1 DocReader，347 通过、0 跳过，耗时 138.69 秒。正式接口到 Worker 的合成 PDF 场景覆盖 HTTP 下载、进度回调、第二页引文、停用与重放，并回归同一入口下的 SOP 和纪要。该场景使用业务与模型替身。真实回环 HTTP 的原件下载和状态回调由 `test_http_provider_uses_loopback_and_does_not_follow_redirects` 独立验证。
- [正式 API](../../modules/qa/api.md)、[OpenAPI](../../modules/qa/openapi.json)和[本地 dev 集成交接](../handoffs/qa-local-dev.md)已更新。待集成 Agent 合并本地 `dev`，项目方实际测试后再安排服务器更新和 A08 契约同步。

## 联调交接

调试台可通过 `uv run --locked python -m tools.qa_workbench --port 18122` 使用。浏览知识库、逐帧问答和新旧标题对照使用合成样本。服务端 18117 的已知版本为 0.7.3。后续按切换指示，在授权环境核对业务真实存量、原件下载、物理页解析、进度落库与历史版本授权预览。真实模型召回质量和既有无词项重叠的同义 FAQ 漏召回仍待单独评测。内网 HTTP 示例以本分支的 [OpenAPI](../../modules/qa/openapi.json) 为准。
