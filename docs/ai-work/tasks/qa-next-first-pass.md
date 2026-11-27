# QA 首轮接手与回归

## 计划与基线

- [x] 直接查询公司 GitLab 的 `dev`、`test`，与本机 `dev`、`test`、`origin/dev`、`origin/test` 和 `agent/sop-primary-18117` 核对。均为 `57045f95eada23659eb1738b0fb410b202388af0`，从该提交创建独立 worktree 和 `agent/qa-next`。
- [x] 对照交接、工作索引、架构、V0.7 需求、iPad V3、后台 V6 和 QA 0.7.3 契约，走查 FAQ、联想、问答、入库、通知、引用与停用。
- [x] 用 `uv sync --locked` 和 `uv run --locked pytest` 建立基线。在本机 PostgreSQL 上为各集成用例创建唯一临时 schema，测试结束删除对应 schema。
- [x] 用合成问法和合成 PDF 复现两处缺陷。本轮选 PDF 列表引文，先在真实解析器上确认回归失败，再用专用 DocReader 补丁修复。
- [x] 重跑完整回归，记录本地替身、真实解析器与后端联调状态。

## 调用链和边界

| 链路 | 行为 |
|---|---|
| FAQ 快照与联想 | QA Worker 用强 ETag 拉取完整已启用快照，`304` 延用最后有效快照。联想做词项筛选并返回最多五项。精确问法返回快照中的标准答案。语义判断只在候选范围内选择唯一同义 FAQ。见 [`qa_provider.py`](../../../src/preflight_ai/platform/qa_provider.py#L57)、[`turns.py`](../../../src/preflight_ai/modules/qa/turns.py#L302)。 |
| 问答 SSE | API 在发流前受理请求并冻结 FAQ 快照和文档范围。Worker 先查 FAQ，再查文档并校验引用。相同请求从持久化的第一帧重放。见 [`qa_api.py`](../../../src/preflight_ai/app/qa_api.py#L89)、[`qa_turn_store.py`](../../../src/preflight_ai/platform/qa_turn_store.py#L114)、[`turns.py`](../../../src/preflight_ai/modules/qa/turns.py#L388)。 |
| 入库与通知 | Worker 校验同源文件及 SHA-256，解析并按文档版本写入索引。版本状态与通知记录同事务落库，回调任务独立重试并以 HTTP `204` 确认。见 [`knowledge.py`](../../../src/preflight_ai/modules/qa/knowledge.py#L178)、[`qa_index_store.py`](../../../src/preflight_ai/platform/qa_index_store.py#L175)。 |
| 引用和停用 | 模型只接收正文与分块 ID。应用核对逐字引文并组装版本预览地址，PDF 引用采用从 1 开始的物理页。停用版本退出新问答范围，已经持久化的旧轮可原样重放。见 [`turns.py`](../../../src/preflight_ai/modules/qa/turns.py#L198)、[`qa_index_store.py`](../../../src/preflight_ai/platform/qa_index_store.py#L132)。 |

业务负责 FAQ 与文档管理、角色权限、预览和页面跳转。当前算法使用共享启用文档集，按用户授权缩小知识范围需要业务明确范围如何随请求传递及冻结。

## 缺陷复现与修复

- **同义 FAQ，保留为独立缺陷。** 标准问题「怎样防范乱流隐患？」的合成答案按原样返回。问「如何规避颠簸风险？」时，无共同中文二元词项，候选为空，`faq_match` 没有调用。文档尚未入库时，这轮以 `KNOWLEDGE_NOT_READY` 结束。检索扩展留到独立一轮，使用固定样本建立召回、引文及延迟基线后，再与私有归档中的 SiliconFlow 原型比较。
- **PDF 列表引文，本轮修复。** WeKnora v0.9.1 的 OpenDataLoader PDF `2.4.7` 在真实合成文件第 2 页输出 `- • Record the voltage.` 和 `- • Retain the signed receipt.`。引用横跨两条时，新增的 `-` 被发布到引文中。模型按页面可见原文引用时得到 `SOURCE_VALIDATION_FAILED`。另一份合成 PDF 的原件印有 `- •`，说明单靠 Markdown 无法分辨符号来源。纯文本转换试验又丢失了整段列表。
- 补丁随 QA 专用解析器运行。从同次转换的结构化正文读取简单列表页，核对整页非空白字符，只有在差异全部可解释为解析器追加的 `-` 时才采用结构化文本。其他页面按现有解析输出处理。物理页号仍来自原分页，分块偏移基于最终文本生成。既有索引版本和已存 SSE 保留原样。若要更新既有文档的引文，按现有不可变版本流程重新提交。见[补丁](../../../tools/weknora-v0.9.1-qa-pdf.patch)及[运行说明](../../modules/qa/runbook.md)。

## 验证记录

| 环境 | 命令或用例 | 结果 |
|---|---|---|
| 锁定依赖 | `uv sync --locked` | 成功。CPython `3.13.15`，安装 67 个包。 |
| 全仓修复前 | `uv run --locked pytest -q --tb=line --basetemp=.runtime/pytest-base-full` | `217 passed, 2 skipped`。最初限权进程因 Windows pytest 临时目录权限失败，经会话权限更新后通过。 |
| 本机真实 PostgreSQL，业务与模型替身 | 设置 `QA_TEST_INDEX_DATABASE_URL`、`SOP_V07_TEST_POSTGRES` 后，`uv run --locked pytest -q tests/test_qa_integration.py tests/test_qa_knowledge.py tests/test_qa_turns.py tests/test_sop_v07_postgres.py` | `34 passed`。覆盖精确 FAQ、联想、TXT 入库及通知、原文引文、SSE 重放、停用后旧轮重放和 SOP 数据库恢复。 |
| 本机真实 DocReader | 按运行说明设置 `QA_TEST_DOCREADER_ADDRESS`，运行[真实解析器回归](../../../tests/test_qa_weknora_pdf.py)。补丁从 WeKnora `71c32af9273482e0dad013d0e3bea2f4d719516c` clean 源码应用 | 原解析器 `1 failed, 1 passed`，修复版两项均通过。保留原件自身的 `- •`，正确返回两页定位。补丁应用结果与实际测试挂载文件逐字节一致。 |
| 真实解析器加本机 PostgreSQL，业务与模型替身 | 隔离 schema 跑 FastAPI 和 QA Worker，使用合成 PDF 与签名预览 URL，使用相同请求 ID 重放 | 修复后按索引摘录和按原件原文引用均 `supported`。引文匹配第 2 页可见文本，预览地址仅出现在应用组装的引用里。收到入库完成回调。停用后旧轮仍完整重放，新问答不再拿到该文档。完整 HTTP 探针保留在当前工作树的本地运行目录。 |
| 本地联合全仓复测 | 设置上述三个测试环境变量后，`uv run --locked pytest -q --tb=line --basetemp=.runtime/pytest-qa-final` | `221 passed in 37.69s`。 |
| 实际业务后端与服务器 | 18117 的业务 FAQ 快照、原件与预览、回调、带物理页的 DocReader 和 Worker | 待本轮部署与联调指示。真实模型、复杂布局及扫描件需另行验收。 |

API 维持 0.7.3 契约，本轮无需同步 Apifox。共享启动配置、数据库迁移和检索排序沿用基线。
