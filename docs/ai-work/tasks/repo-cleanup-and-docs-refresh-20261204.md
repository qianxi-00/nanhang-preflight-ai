# 仓库清理、编排归位与文档对齐记录（2026-12-04）

## 目标

清理仓库长期迭代积攒的临时产物、废弃 worktree、缓存、过时历史文件，将根目录 10 个 Compose 编排文件精简并归入 `deploy/`，并全面刷新入口文档、正式模块手册与 `docs/ai-work/` 索引。

## 执行内容

1. **废弃 Worktree 与分支清理**：
   - `git worktree remove --force "C:/Users/15146/orca/workspaces/NanHang/abc-dev-integration-20261202"` 并 `git branch -d agent/abc-dev-integration-20261202`（已与 `dev/test/prod/main` 同在 `3b3121a`），释放约 1.11 GB。
   - 清空 `.agents/worktrees/` 内 1.20 GB 旧分支磁盘残留（剩余少量 Windows 沙箱 ACL 锁定的 0 MB 空目录已加入 `.gitignore`，待管理员终端一键移除）。
2. **本地临时产物与缓存清理**：
   - 清理根目录 `runtime/` 下 61 项历史实验与 `dify-local` 缓存（约 1.75 GB），保留最新 6 份脱敏验收报告（`console-e2e-verify.json`、`gate1-hiagent-*.json`、`gate2-server69-report.json`、`qa-real-manuals-report.json`、`review-fix-verify.json`，合计 0.17 MB）。
   - 删除根目录误建文件 `CON`（同步清理 `.git/info/exclude`）、旧 SQLite `preflight.db`、`.dsh-ops/`、`.apifox/`、空壳目录 `tools/qa_workbench/` 与 `tools/sop_coverage/`、以及全仓 `__pycache__` / `.pytest_cache`。
   - 保留所有保护资产：`音频/`、`.runtime/local-dev/`、`.env`、`.venv/`、`docs/知识源文件/`、`docs/daily-reports/`、`docs/智能体接口文档/..._files/`，并将未跟踪本地资料目录纳入 `.gitignore`。
3. **过时跟踪文件与编排目录整理**：
   - `git rm` 移除过时的 `SOP覆盖率结果_20261123/` 及 `.rar`、`tools/weknora-v0.9.1-qa-pdf.patch`、`compose.hiagent-mock.yaml` 及 `docs/资料同步/` 3 个旧文件（`0919语音转写.rar`、`ipad端.html`、`后台V5.html`）。
   - 将其余 9 个 `compose.*.yaml` 与 `ingress.nginx.conf` 统一 `git mv` 至 `deploy/`，修正所有相对路径（`../`）、更新 `evals/sop_review/v08_synthetic_e2e.py` 引用并新增 `deploy/README.md`。
4. **文档全面刷新与瘦身**：
   - 重写 `AGENTS.md`、`README.md`、`docs/architecture/README.md`、`docs/ai-work/README.md`、`docs/ai-work/memory/sop-boundaries.md`。
   - 修复 `docs/modules/sop_review/`（`design.md`、`acceptance.md`、`api.md`、`push-draft.md`、`demo-runbook.md`）与 `docs/modules/qa/`（`design.md`、`runbook.md`）中的断链、旧 `V0.2` / `qa_workbench` / `weknora` / Dify 过时内容与编排路径。
   - 清理 `docs/ai-work/handoffs/`（8 份已合并分支旧交接）、旧 Dify 模板及 39 份早期中间任务记录（历史均保留在 Git 提交记录中）。

## 验证命令与结果

- `docker compose -f deploy/compose.v07.yaml -f deploy/compose.pgvector.yaml -f deploy/compose.qa.yaml -f deploy/compose.primary.yaml -f deploy/compose.ingress.yaml -f deploy/compose.hiagent-net.yaml -f deploy/compose.console.yaml config -q` → 退出码 `0`
- `docker compose -f deploy/compose.hiagent-mock.standalone.yaml config -q` → 退出码 `0`
- 离线 Markdown 断链扫描（18 份入口、架构、模块与生产工作流文档）→ **0 broken local links**
- `node --test tools/test_console/web_test.mjs` → **10 passed / 0 failed**
- `PYTHONDONTWRITEBYTECODE=1 uv run --no-env-file --locked pytest -q -p no:cacheprovider` → **1107 passed / 26 skipped / 0 failed**（116.96s，无缓存残留）

## 未验证项与下一步

- 本次仅清理仓库、整理编排路径并更新文档，未重启本地 Docker 或修改 `192.168.16.69` 运行环境。
- 下次同步 `192.168.16.69` 检出前，须将 `/data/caoke/.nanhang-sop-v07/deploy.sh` 中的 `-f compose.*.yaml` 更新为 `-f deploy/compose.*.yaml`。
