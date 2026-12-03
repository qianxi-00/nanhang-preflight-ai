# 统一测试控制台与独立解耦 HiAgent 模拟代理（2026-12-03）

基线提交：`ad759f9`（分支 `agent/abc-dev-integration-20261202`）。目标：在保持 SOP 与 QA 正式 OpenAPI 零变更的前提下，交付 100% 离线的统一测试控制台（`tools/test_console`，覆盖会议流程联调、智能问答与资料库管理、HiAgent 调用日志抽屉）、多源 `QA_FILE_ORIGIN` 白名单支持、独立解耦的三容器运行拓扑，并清理旧版 `tools/qa_workbench`。

## 1. 架构与实施清单

### 1.1 三容器解耦部署拓扑

1. **独立共享 HiAgent 2.6 模拟代理**（`compose.hiagent-mock.standalone.yaml` + `tools/hiagent_mock_proxy.py`）：
   - 独立项目名 `nanhang-hiagent-mock`，创建并维护共享 Docker 网络 `nanhang-hiagent-net`，主服务栈与测试控制台均通过 `http://hiagent-mock:18095` 访问，生命周期与主服务解耦（重启主栈不中断代理）。
   - 新增 JSONL 审计落盘（`HIAGENT_MOCK_LOG_FILE=/var/log/hiagent-mock/runs.jsonl`，仅记录脱敏元数据，不落盘密钥或转写原文）与 `GET /logs` / `GET /healthz` 观测端点。
2. **主服务栈轻量挂载与多源下载白名单**（`compose.hiagent-net.yaml`、`src/preflight_ai/platform/qa_provider.py`、`src/preflight_ai/modules/qa/sync.py`、`src/preflight_ai/app/qa_worker.py`）：
   - 主栈通过 `compose.hiagent-net.yaml` 仅将 `worker` 与 `qa-worker` 接入外部 `nanhang-hiagent-net`，替代旧内联 `compose.hiagent-mock.yaml`（后者仍保留兼容）。
   - `QA_FILE_ORIGIN` 支持逗号分隔多个合法 Origin（例如 `http://192.168.16.102:8088,http://test-console:18118`），同时兼容业务后端文件主机与测试控制台本地上传托管，拒绝未授权 Origin。
3. **统一测试控制台**（`compose.console.yaml`、`tools/test_console/`、`tests/test_console_bff.py`）：
   - **BFF**（`server.py`、`parsers.py`、`presets.py`、`storage.py`、`db_reader.py`、`__main__.py`）：纯标准库流式 multipart 上传（上限 100 MB、扩展名白名单与路径穿越防护）、只读数据库查询（PG `default_transaction_read_only=on` / SQLite `mode=ro`）、可选口令会话 Cookie 保护、环境切换头校验、SOP/纪要与 QA SSE 代理、有界回调记录器、HiAgent 日志聚合与脱敏配置下发。
   - **离线前端 SPA**（`web/{index.html,styles.css,app.mjs,api.mjs,utils.mjs,meeting.mjs,qa.mjs}` + `web_test.mjs`）：零外链 CDN，内置 3 套合成航前协作会预置与 3 题 QA 预置（其中 Q2 表述已对齐《客舱机组操作手册》第 3 章「机型手册或客舱乘务员手册」冲突优先级），支持本地转写文件解析（`transcript.txt`、`asr_result.json`、纯文本）、<=20 条分批推送、补录、协作纪要渲染、知识文档上传/切片查看、FAQ 同步与 SSE 问答。
   - **清理旧工作台**：移除已废弃的 `tools/qa_workbench/` 与 `tests/test_qa_workbench*.py`，确保零残留导入。

## 2. 验证命令与实测结果（Stage 1–2）

以下验证在统一工作树 `agent/abc-dev-integration-20261202`（基于 `ad759f9`）通过，全程纯 HiAgent 通道（`MODEL_BACKEND=hiagent_workflow`、`HIAGENT_TRANSPORT_MODE=async` → `hiagent_mock_proxy` → `deepseek-flash`），零密钥与零真实转写泄漏；脱敏 E2E 报告归档于根仓库运行目录 `runtime/console-e2e-verify.json`：

- **静态、契约与安全检查**：
  - `uv lock --check --offline` → 退出码 `0`（87 个锁包）；
  - `node --test tools/test_console/web_test.mjs` → **`10 passed, 0 failed`**；
  - `uv run --no-env-file --locked pytest -q -p no:cacheprovider -rs --basetemp ".runtime/swarm-deploy-ops" tests/test_console_bff.py` → **`10 passed`**（含 Q2 预置表述校准后复测）；
  - 保护文件（`docs/modules/sop_review/openapi.json`、`docs/modules/qa/openapi.json`、`src/preflight_ai/app/qa_api.py`、`src/preflight_ai/contracts/sop_v07.py`）相对 `ad759f9` 差异 = `0`；
  - `git ls-files tools/qa_workbench tests/test_qa_workbench*` 为空，密钥与真实转写扫描命中 = `0`。
- **全量 PostgreSQL 回归**（`nanhang-qa-pgvector` `127.0.0.1:15432`）：
  - `uv run --no-env-file --locked pytest -q -p no:cacheprovider -rs --basetemp ".runtime/console-verify-pg" --tb=short` → **`1129 passed, 4 skipped, 0 failed`**（`184.68s`）。
- **纯 HiAgent 端到端实测（经 `test_console` BFF + 多源 `QA_FILE_ORIGIN` + `hiagent_mock_proxy`）**：
  - **真实 `0919` 转写格式解析**：`POST /api/sop/parse-transcript` 解析 `0919/1/transcript.txt` → `format=timestamped_txt`，**`59` 段**有效分句（`valid_timings=59/59`，`total_audio_ms=1145320`）；
  - **合成会议全流程**（`preset-main-and-supplement`）：`main_final` **`6.75s`**（`processing_ms=5680 <= 60s`、`succeeded`），`supplement_final` `3.06s`（遗漏清零），`minutes_generate` `49.88s`（`5` 章节，`MinutesResult` / `MinutesDocument` 零 OpenAPI 校验错误，`原文摘录：` = `0`）；
  - **QA 知识上传、扫描件拒识与 SSE 问答**：上传真实 1116 PDF → `completed`（`chunk_count=25`，`max_chunk_chars=620 <= 1000`，`over_1000=0`）；空白扫描件 PDF → `failed`（`PARSE_FAILED` 中文报错）；FAQ 同步与推荐命中；Q2 SSE 问答 → `status='supported'`（`3.44s`，`7` 条来源，物理页 `[1, 3]`，OpenAPI `Done` 错误 = `0`）；
  - **健康探活与 HiAgent JSONL 日志审计**：`POST /api/env/health` 返回 `api.ok=True` / `db.ok=True` / `hiagent_mock.ok=True`；`GET /api/hiagent/logs` 与落盘 JSONL 均记录 **`33/33` 成功、`0` 失败**（`thinking={disabled:23, enabled:10}`），JSONL 格式合法且零密钥/原文泄漏；SPA 首页与全部 `/assets/*` 静态资源均返回 `200`。

## 3. 未验证项与下一步

1. **Stage 3 合入与双环境上线**：合入内网 `origin/dev` 与 `origin/test`（不动 `prod`、`main` 与 `github`），在本地 Docker（`127.0.0.1:18117` + `18118` + 独立 `hiagent-mock`）与 `192.168.16.69`（`18117` + `18118` + 独立 `hiagent-mock`）部署并执行实网纯 HiAgent 验收。
2. **真实内网 HiAgent 工作流切换**：待真实 HiAgent 2.6 工作流地址与凭证就绪后，将 `worker` / `qa-worker` 配置由独立 `hiagent-mock` 指向真实内网工作流。
