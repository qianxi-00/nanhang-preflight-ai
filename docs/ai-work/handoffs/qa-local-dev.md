# 给本地 dev 集成 Agent 的智能问答交接

2026-11-27。请在新工作树合并两个已提交的版本，从**合并工作树**启动服务并记录验证结果，最后快进本地 `dev`。本文负责 QA。SOP 审查、协作纪要及共同的 Git 操作步骤见另一分支 `agent/sop-minutes-next` 中同目录的 `sop-minutes-local-dev.md`。

## 1. 固定合并输入

| 用途 | 本轮核验值 |
|---|---|
| 项目 | `C:/Users/15146/Job Coding/NanHang`，根工作树 `agent/dev-wip-before-primary-alignment` 保有旧改动 |
| 共同基线 | `57045f95eada23659eb1738b0fb410b202388af0`。交接时本机 `dev/test` 和 `git ls-remote origin` 返回的 `dev/test` 均为此值 |
| QA | `agent/qa-next`，代码锚点 `9ef90584f0f74d9261577e522e84f7556471eafd`，其后提交本交接文档及索引。QA 源工作树在 `$ROOT/.agents/worktrees/agent/qa-next` |
| SOP 与纪要 | `agent/sop-minutes-next`，交接时含交接文档的 HEAD 为 `4db597ec5d24f6e785204e35fb442b4d9f092252` |

QA 运行时、编号迁移与工作台已在代码锚点交付，后续 `agent/qa-next` 补上了内网 HTTP 的运行实现和契约。以本次交付的分支提交为合并输入。运行凭证、原件、私有辅助脚本、Apifox 客户端本地状态留在原环境。**合并输入取 QA 分支含本文的提交**。新 Agent 在 Git Bash 执行下段，与交付消息的完整 SHA 核对，然后沿用 SOP 交接的 `worktree add`、先合 SOP 再合 QA 的步骤。若 `dev` 或源分支已推进，先列差异，再确定合并起点。

```bash
ROOT='C:/Users/15146/Job Coding/NanHang'
QA_WT="$ROOT/.agents/worktrees/agent/qa-next"
QA_BASE=ada2d2b90f87001f0f7aea6379ca2fbc69b762ec
QA_SHA=$(git -C "$ROOT" rev-parse agent/qa-next)
git -C "$ROOT" merge-base --is-ancestor "$QA_BASE" "$QA_SHA"
git -C "$ROOT" log --oneline "$QA_BASE..$QA_SHA"
git -C "$ROOT" diff --stat "$QA_BASE" "$QA_SHA"
git -C "$ROOT" show -s --format='%H %s' "$QA_SHA" agent/sop-minutes-next dev
```

两边相对共同基线的文件交集只有三项。保留工作索引中的两组链接。依赖声明取交集能满足两边的版本 `jsonschema>=4.23,<5`，保留 SOP 的 `rfc3339-validator>=0.1.4,<0.2`。先核对合并声明与锁，再执行 `uv sync --locked`。如锁冲突或失配，在集成工作树内按合并后的声明执行 `uv lock`、审阅变动、再执行锁定同步。[工作索引](../README.md) · [依赖声明](../../../pyproject.toml) · [锁文件](../../../uv.lock)

另有两项行为依赖。SOP 调整了共用的 `StructuredModel` HTTP 客户端，QA Worker 用它完成语义 FAQ、改写和回答。统一入口测试还导入 SOP 测试的建会与纪要辅助函数。合并后既要跑同入口回归，也要用正式 QA Worker 做一次有证据的模型问答。[QA Worker](../../../src/preflight_ai/app/qa_worker.py) · [共享入口测试](../../../tests/test_qa_integration.py)

## 2. 从合并 SHA 跑回归

进入集成工作树。第一组给出锁与默认运行结果，第二组覆盖真实 PostgreSQL 与 WeKnora。每次记录 `git rev-parse HEAD`、通过数、跳过原因和失败测试名。

```bash
uv sync --locked
uv run --locked pytest -q -rs
node --test tools/qa_workbench/*.test.mjs
```

```bash
# 在同一台 Windows 机器，从合并工作树执行。脚本只给本次 pytest 进程注入本机 PG 测试连接。
export QA_TEST_DOCREADER_ADDRESS=127.0.0.1:15122
uv run --locked python "$QA_WT/.runtime/qa_pg_pytest.py" -q -rs
```

该私有辅助脚本使用当前 Python 与当前工作目录，测试连接指向本机 `nanhang-qa-pgvector`（`127.0.0.1:15432`）。换机器时，从本机授权配置向进程注入 `QA_TEST_INDEX_DATABASE_URL`、`SOP_V07_TEST_POSTGRES` 和 `QA_TEST_DOCREADER_ADDRESS`，直接 `uv run --locked pytest -q -rs`。SQLAlchemy 使用 `postgresql+psycopg`，测试账号可创建临时 schema。物理页依赖专用 `nanhang-qa-workbench-reader`、引擎 `opendataloader`，原版镜像需另验页码。测试按独立 schema 运行，清理范围限本次临时资源。[解析器补丁与测试说明](../../modules/qa/runbook.md#首版范围与联调)

| QA 单分支交接前实测 | 结果与覆盖 |
|---|---|
| `uv sync --locked` 与默认全仓 pytest | 340 passed、5 skipped。3 项依赖真实 PDF，2 项依赖 PostgreSQL |
| 同一代码，注入上述三项配置后全仓 pytest | **345 passed、0 skipped**，101.54 秒。含真实 PG、WeKnora PDF、共享 API、SOP 和纪要。业务服务及测试回答器用替身 |
| Node 工作台测试 | **17 passed**。输入联想、问答 SSE、版本引文定位、文档上传与状态管理 |
| 既有真实手册和浏览器 | 原件 16 个物理页、16 片。输入「颠簸风险 是什么」返回 `supported`，引用 v1 第 5 页，整句在该页唯一命中，旧轮数据帧相同。[浏览器与原件验收记录](../tasks/qa-debug-workbench.md#持久知识库问答) |

QA 工作树的旧工作台在 `http://127.0.0.1:18122/`。它使用本机 `nanhang_preflight_dev.qa_knowledge_v08` 和离线原文摘录。该库保留手册。复查合并代码时，在新端口起工作台。普通离线启动命令是 `uv run --locked python -m tools.qa_workbench --port 18123`。手册只读复查可从授权环境给 `QA_WORKBENCH_LIBRARY_URL` 指定上述本机 schema，并保持上传开关关闭。做上传、换件、停用或删除测试，另选专用 0.8 测试 schema 和原件目录。[工作台配置](../../modules/qa/runbook.md#本机问答调试台)

## 3. 用正式 QA Worker 和合成资料做真实调用

1. **隔离测试数据。** 选一个新的本机 PostgreSQL 测试 schema，在 API 与 Worker 进程通过 `DATABASE_URL` 指向同一库及显式 `search_path`，清除会指向旧库的 `QA_DATABASE_URL` 覆盖。正式 Worker 只接触本次合成问答和文件。原手册的复查留在上面的本机离线工作台。配置本机 HTTP 文件服务和状态接收器，如 `http://127.0.0.1:18125`。联调内网用 HTTP，通过 `QA_FILE_ORIGIN` 和 `QA_PROVIDER_BASE_URL` 分别配置文件源和回调源。前者按版本固定地址返回文件字节，后者接收 `POST /api/v1/qa-provider/document-status` 并返回 `204`。模型使用允许接收合成输入的端点和项目凭证。Embedding 为可选项，记录本次是否启用。入站 QA、SOP 与回调的 Bearer 分开，由授权环境注入。[配置字段与 TLS](../../modules/qa/runbook.md#080-运行配置)
2. **启动合并代码。** 新库在仓库根分别运行 `uv run --locked python -m preflight_ai.app.v07_worker --init-db` 和 `uv run --locked python -m preflight_ai.app.qa_worker --init-db`。为统一 API 设 `QA_ENABLED=true`，需要同测 SOP V0.8 时设 `SOP_PROTOCOL=0.8.0` 并加载 SOP 交接配置。在独立终端执行 `uv run --locked uvicorn preflight_ai.app.v07_api:create_app --factory --host 127.0.0.1 --port 18124` 和 `uv run --locked python -m preflight_ai.app.qa_worker`。端口冲突选另一个回环端口。配置 `QA_DOCREADER_ADDRESS=127.0.0.1:15122`、`QA_DOCREADER_ENGINE=opendataloader`。已有 0.7.3 数据的迁移专项从副本执行 `inventory → plan → apply → reconcile`。[003 迁移](../../modules/qa/migration-003.md)
3. **推送并首次发布。** 从 API 推一条自制 FAQ 和一份合成双页 PDF，使用两个 `/api/v1/qa/sync/…` POST，每个 ID 依次 `create v1 → enable v2`。文件的 `category`、含后缀的 `file_name`、匹配配置文件源的固定版本 `file_url` 均必填。检查每条 `result=ok`，接收器收到内容 `v1` 的 `processing` 和 `completed`。初次从同一时点清单确认，其中 `content_version=v1`、`enabled=true`。在进程内配置 `QA_MIGRATION_DATABASE_URL`，运行 `uv run --locked python -m tools.qa_confirm_faq --postgres-schema "$QA_SCHEMA" --manifest "$QA_MANIFEST"`，核对结果后追加 `--confirm` 及其返回值。若联想 503 或问答 `KNOWLEDGE_NOT_READY`，先查首次发布、文档启停与生效版本。[请求示例](../../modules/qa/api.md#3-后台推送知识变更) · [首次发布](../../modules/qa/runbook.md#新库首次发布)
4. **同一入口发送三轮。** 精确 FAQ 须返回 `faq_answered` 及原标准答案。用词项有重叠的同义问检查正式模型 `faq_match`。再问一个只有合成 PDF 第 2 页才有的问题，检查 `document_search`、`answer_generation`、`delta`、最终 `done.status`、`sources[].version/page/quote`。模型 `answer` 应实际被调用。比对引用原句和物理页，记录模型名称、可取得的请求标识或调用计数、耗时及失败码。精确 FAQ 单独成功只能作为精确路径的证据。可选联想只给标准问题候选，改写在问答内部执行。[问答与 SSE 契约](../../modules/qa/api.md#1-在线提问与重连)
5. **复验版本和重放。** 同 URL 改名、改分类至操作 `v3`，下载、解析、切片、向量、进度通知的新增次数均为 0，新轮用新标题、内容仍为 v1。停用后新请求不再返回该来源。原 `session_id/request_id/question` 三字段原样重发，比较原持久化数据帧、旧标题、页码和引文，忽略传输心跳。另用合成换件和失败样本核对成功切换与失败保留旧成功版。[验收表](../../modules/qa/runbook.md#目标联调用例)

下例在本机回环统一 API 发送合成问题。`QA_SERVICE_TOKEN` 从进程环境读取，将问题替换成双页样本实际包含的内容。首次保存请求，重放复用同一份文件。

```bash
mkdir -p .runtime/qa-merge
uv run --locked python -c "import json,uuid; from pathlib import Path; Path('.runtime/qa-merge/ask.json').write_text(json.dumps(dict(session_id=str(uuid.uuid4()),request_id='doc-01',question='合成校验单要求把记录保存在什么位置？'),ensure_ascii=False),encoding='utf-8')"
curl --fail-with-body --no-buffer --silent --show-error 'http://127.0.0.1:18124/api/v1/qa/ask' \
  -H "Authorization: Bearer $QA_SERVICE_TOKEN" -H 'Content-Type: application/json' -H 'Accept: text/event-stream' \
  --data-binary @.runtime/qa-merge/ask.json -o .runtime/qa-merge/first.sse
```

## 4. 交付本地 dev 时的判据

- 记录两个源 SHA、合并 SHA、合并后全仓及前端统计、真实 DocReader 页码、模型实际调用及引用结果。注明是否使用本机 HTTP 接收器或真实业务后端。18117 的已知 QA 是 0.7.3，服务器业务连接及部署由项目方在本地验收后安排。
- 无词项重叠的同义 FAQ 仍可能在候选阶段漏召回。真实业务下载鉴权、回调进度落库和历史授权预览仍待业务联调。如当前环境缺少可用的模型端点或业务服务，写清具体依赖及受影响项。[首次缺陷复现](../tasks/qa-next-first-pass.md) · [仓库 OpenAPI 0.8.0](../../modules/qa/openapi.json)
- 本分支的 OpenAPI 已描述 HTTP。Apifox 项目 `9082858`、A08 分支 `8909508`、QA 模块 `8958788` 的内网 HTTP 契约待后续同步和读回。原件与凭证留在授权环境，Apifox 只用合成示例与本地变量。[前次契约读回记录](../tasks/qa-push-contract-v08.md)
- 验收通过后按 SOP 交接在干净的 `dev` 工作树执行 `git merge --ff-only "$TESTED"`。核对 `git rev-parse dev` 等于实际测试的 SHA，并以 `git merge-base --is-ancestor` 分别确认两个交付 SHA 已包含在本地 `dev`。若 `dev` 在测试期间前进，先吸收增量并复测。
