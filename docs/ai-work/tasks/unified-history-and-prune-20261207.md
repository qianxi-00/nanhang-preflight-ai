# 统一三模块历史测试记录、风险解读留痕入库与 69 清库标杆化（2026-12-07）

## 目标与变更摘要

1. **AI 风险解读可选留痕入库（非阻断）**：
   - 新增 `src/preflight_ai/platform/risk_store.py` 定义单表 `risk_interpretation_runs`（`RiskRunStore`，幂等建表，兼容 PostgreSQL 与 SQLite）。
   - `config.py` / `config.example.yaml` 新增 `risk_interpretation.record_history`（默认 `true`，联调/测试留痕便于回看与报错重试；生产可设为 `false` 一键关闭）。
   - `service.py` / `risk_api.py` / `v07_api.py` 复用现有数据库引擎，在 `200` 成功及 `422/429/502/503/504` 失败时以 `asyncio.to_thread` 最佳努力写入留痕表，写库异常仅记脱敏 warning 不影响主响应。
2. **测试控制台三模块统一历史记录**：
   - `tools/test_console/history_store.py` 保留 SOP 现有 `arch-*.json` 向后兼容，新增 `QaHistoryStore`（`history/qa/`）与 `RiskHistoryStore`（`history/risk/`）。
   - `tools/test_console/db_reader.py` 保持严格只读连接，新增 `list_qa_sessions` / `get_qa_session_detail` 与 `list_risk_runs` / `get_risk_run_detail`。
   - `tools/test_console/server.py` 新增 `/api/qa/history*` 与 `/api/risk/history*` BFF 路由（合并去重、搜索筛选、从实时库设为标杆、导入导出、拒绝删 `db:`）。
   - `tools/test_console/web/{index.html,api.mjs,app.mjs,qa.mjs,risk.mjs}` 升级统一 `#history-drawer` 为 3 模块 Tab（会议流程 / 智能问答 / AI 风险解读，打开时自动聚焦当前主模块），QA 与 Risk 工作区均支持历史回放、一键存为标杆，Risk 回放报错/历史记录可直接修改或一键重试。
3. **安全清库工具与 69 数据清理/标杆化**：
   - 新增 `tools/prune_test_history.py`（默认 `--dry-run`，`--apply` 按外键安全顺序删除 SOP 旧会议、QA 旧会话与 Risk 旧留痕，严格不触碰 QA 知识库/FAQ 表）及单测 `tests/test_prune_test_history.py`。

## 验证证据

- **本地全量门禁**：
  - Python 全量测试：`pytest -q` → **`1175 passed, 26 skipped in 124.20s`**（0 failed）
  - 前端单测：`node --test tools/test_console/web_test.mjs` → **`17 passed, 0 failed`**
- **`192.168.16.69` 部署与清库验证（`dev` @ `d9c991c`、`nanhang-sop-primary:d9c991c`）**：
  - 全库备份：`/data/caoke/.nanhang-sop-v07/backups/preflight-before-prune-20261207.sql.gz`（`11M`）。
  - 清理前后对比：
    - `sop_v07_meetings`：`86 → 20`（删除 66 条旧会议及级联子表；原有 3 个 SOP 标杆归档完好）
    - `qa_sessions / qa_turns`：`19 / 21 → 0 / 0`
    - QA 知识库零变动：`qa_index_documents=17`、`qa_index_chunks=3245`、`qa_faq_current=9`
  - 实时跑通并归档新标杆：
    - **QA 3 标杆**（`arch-qa-benchmark-01..03`）：`Q1`（`supported`, 3 来源）、`Q2`（`supported`, 2 来源）、`Q3`（`partially_supported`, 1 来源 + 1 未覆盖）。
    - **AI 风险解读 4 标杆**（`arch-risk-benchmark-01..04`）：4 组预设全 `200 OK`（`4105–5662 ms`），全部自动写入 `risk_interpretation_runs` 并置顶归档。
  - 最终三模块历史接口实测：
    - `GET /api/sop/history`：`total=20`（`archived=3`, `db=17`, `db_connected=True`）
    - `GET /api/qa/history`：`total=3`（`archived=3`, `db=0`, `db_connected=True`）
    - `GET /api/risk/history`：`total=4`（`archived=4`, `db=0`, `db_connected=True`）

## 未验证项与下一步

- `dev` 已推送至 `origin/dev`，`test` 分支暂留在 `30c2e57`；待用户在 `http://192.168.16.69:18118` 页面验收三个模块的历史抽屉、回放与报错重试交互后，再决定是否快进合入 `test`。
