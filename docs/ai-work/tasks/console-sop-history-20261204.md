# 任务记录：统一测试控制台 SOP 会议历史测试记录与标杆导入（2026-12-04）

## 目标与范围

在离线统一测试控制台（`tools/test_console`，测试服 `http://192.168.16.69:18118`）新增「历史测试记录」功能，支持在不重跑流水线的前提下随时回溯查看历史 SOP 审查与协作会议纪要结果，并将三场 `118c07d` 定型版实测结果导入持久化归档作为置顶标杆。

- **发布状态**：经用户确认验收通过，已按单向规则 `dev → test → prod → main` 晋级并打标 `release-20261204-3`，四分支及 `release-*` 标签已同步推送至内网 `origin` 与 GitHub 私密仓库 `qianxi-00/nanhang-preflight-ai`。

## 关键设计与实现

1. **双源合并架构（只读数据库 + 持久化文件归档）**
   - `tools/test_console/db_reader.py` 新增 `list_sop_meetings` 与 `get_sop_meeting_detail`：沿用只读 SQLAlchemy 连接读取同环境 `sop_v07_meetings`、`sop_v07_segments`、`sop_v07_tasks`，优先选取各阶段最新成功任务并按 `ended_at - started_at` 计算真实处理耗时（毫秒）。
   - `tools/test_console/history_store.py` 实现 `HistoryStore`（默认路径跟随挂载卷 `/var/lib/test-console/history`，支持 `CONSOLE_HISTORY_DIR` 覆盖，已在 `deploy/compose.console.yaml` 与 `deploy/compose.local.yaml` 中补齐配置）：严格校验 `record_id`、原子写入（同目录临时文件 + `fsync` + `os.replace`）、限流 10 MiB、统一覆盖率与时长摘要提取。
   - 合并按 `meeting_id` 去重（已归档快照优先并置顶展示）；自定义目标环境（请求带 `X-Target-Url`）下自动隔离本地只读 DB，仅返回本地持久化归档记录。

2. **BFF REST API（`tools/test_console/server.py`）**
   - `GET /api/sop/history`（支持 `q` / `source=all|archived|db` / `has_minutes` / `limit`）
   - `GET /api/sop/history/{record_id}`（支持归档 ID 与 `db:<meeting_id>` 只读回放）
   - `POST /api/sop/history/archive`（支持从同环境 DB 收藏或导入标准 `schema_version: 1` 快照 JSON）
   - `DELETE /api/sop/history/{record_id}`（仅允许删除本地归档快照，拒绝删除 `db:` 实时库记录）

3. **前端工作台与三阶段回放交互（`tools/test_console/web/`）**
   - 顶栏 `.topbar-right` 在「当前同环境」左侧新增「历史测试记录」入口与数量徽章；
   - 侧滑抽屉 `#history-drawer` 支持搜索、来源筛选（全部 / 已归档标杆 / 实时库）、仅看已生成纪要、导入/导出 JSON、DB 记录归档收藏与归档删除（并修复 `[data-close-drawer]` 与 `Escape` 对多抽屉的关闭隔离）；
   - 点击查看后在工作台顶部展示只读回放横幅 `#history-banner`，回灌 Step 1–4 全套状态（默认定位到已有最新阶段，历史模式下禁用写操作按钮，支持一键退出重置新测试）；
   - Step 2 SOP 覆盖明细卡片头部新增三阶段切换（`主会末检` / `补录末检` / `纪要终审`），可直接在单场会议内对比各阶段覆盖率与证据演变。

## 命令与验证结果

1. **后端契约与单测（合成数据）**
   - `uv run --no-env-file --locked --isolated pytest --basetemp="C:\Users\15146\.gemini\antigravity\brain\014e6f7a-7c1a-4155-b0fc-d5293aa5d9b6\scratch\pytest_tmp_history_final" tests/test_console_bff.py -v` → **`14 passed`**（`0 failed`）。
2. **前端单测与语法校验**
   - `node --test tools/test_console/web_test.mjs` → **`13 passed, 0 failed`**。
   - `tools/test_console/web/*.mjs` 全量 `node --check` 通过；`docker compose -f deploy/compose.local.yaml config --quiet` 退出码 `0`。
3. **测试服部署与三场 `118c07d` 标杆导入**
   - 在 `192.168.16.69` 拉取 `test`（`d9edc20`）并重启 `nanhang-sop-v07-test-console-1`（healthy），确认 `/var/lib/test-console/history` 可写。
   - 通过 `/api/sop/history/archive` 导入 `runtime/real_meeting_eval_20261204/` 下三场 `118c07d` 标杆至测试服 `/var/lib/test-console/history/` 及本地离线目录 `.runtime/local-dev/console-data/history/`（真实转写与快照文件不入 Git）：
     - `arch-benchmark-01-0919-23`（`7/13 → 10/13 → 12/13`）
     - `arch-benchmark-02-0919-15`（`10/13 → 11/13 → 11/13`）
     - `arch-benchmark-03-0919-33`（`6/13 → 11/13 → 11/13`）
   - `GET /api/sop/history` 核验返回 `total=78`（`archived_count=3` 置顶，`db_count=75` 且与同名 `eval-20261204-latest-153050-*` 库记录自动去重）。
4. **实机浏览器端到端验收（`http://192.168.16.69:18118`）**
   - 0 条 console error、0 条 page error、0 条 failed HTTP 请求（`19/19` 正常）；
   - 验证顶栏按钮排版、78 条列表/「已归档标杆」过滤、标杆 01 Step 4 三区纪要回放、Step 2「主会末检（7/13）/ 补录末检（10/13）/ 纪要终审（12/13）」三阶段切换、Step 1 只读禁用态以及「退出历史 / 开始新测试」状态复位全部通过。

## 未验证项与下一步

- **未验证项**：本地 Docker（`nanhang-local-*`）按要求保持停止状态未在线验证；测试控制台登录鉴权弹窗路径仅通过 `tests/test_console_bff.py` 401 单元测试验证（因 `192.168.16.69` 当前环境设置 `auth_required=false`）。
- **下一步**：已晋级 `prod` / `main`（`release-20261204-3`）并完成双远端全分支对齐；后续重点为推进内网生产真实 HiAgent 工作流导入联调与 `pymupdf` 合规评估。
