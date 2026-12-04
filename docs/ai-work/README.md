# 工作索引

## 当前基线与发布状态

- **最新正式基线**：`release-20261204`（`prod` / `main` 对齐至 `26c4e3b`）；`dev` / `test` 与测试服 `192.168.16.69` 已进一步升级至 `cfe7859`（待确认时延权衡后晋级）。
- **本轮工作（`dev` / `test`）**：[SOP 与协作纪要质量优化及三场实会回归记录（2026-12-04）](tasks/sop-minutes-quality-opt-20261204.md) —— 二轮 `cfe7859` 开启 `sop_review(high)` + `sop_final_review(medium)`、`phase_downgrade`/`revoked` 冲突防线、代理传输层重试及 `27` 词 ASR 词表（新增 `PSI/五个`）。定向单测 **`256 passed / 10 skipped`**，`192.168.16.69` 3 场真实会议 `120/120` 代理零失败、`0` 正文错词、`0919-33` `sop-base-11` 修复生效（报告 `runtime/real_meeting_eval_20261204/`）。

## 近期里程碑记录

- [仓库清理、编排归位与文档对齐记录（2026-12-04）](tasks/repo-cleanup-and-docs-refresh-20261204.md)：清理废弃 worktree、缓存与历史归档，将 9 个在役 Compose 文件与 `ingress.nginx.conf` 统一迁入 [deploy/](../../deploy/README.md)，并全面刷新仓库入口文档与模块手册。

- [统一测试控制台与独立解耦 HiAgent 模拟代理（2026-12-03）](tasks/test-console-and-standalone-hiagent.md)：交付三容器解耦拓扑（独立 `hiagent-mock` + `nanhang-hiagent-net` + 离线统一测试控制台 `tools/test_console` `18118`），下线旧 `qa_workbench`，纯 HiAgent E2E `33/33` 通过（脱敏报告 `runtime/console-e2e-verify.json`）。
- [审查修复、文档对齐与 Apifox 同步（2026-12-03）](tasks/review-fixes-20261203.md)：修复 HiAgent 超时/异常停止防孤儿运行、`MAIN_FINAL` 60 秒 0 重跑、纪要多窗起草与证据严格化、DOCX `128 MiB` 解压防炸弹及引文数字/否定词校验，全量 PG `1168 passed / 4 skipped`，Gate-1 实模 `45/45` 通过（报告 `runtime/review-fix-verify.json`）。
- [ABC 三线统一 dev 集成与实网验收（2026-12-02 ~ 12-03）](tasks/unified-dev-integration.md) · [方案](plans/2026-12-02-unified-dev-integration.md)：完成 SOP/纪要架构重构、`config.yaml` + `.env` 配置分层、QA 本地无 OCR 解析（`chunk_max_chars=1000`）与 `jieba` BM25 检索，连续通过 Gate-1 与 `192.168.16.69` Gate-2 全链路验收（报告 `runtime/gate2-server69-report.json`）。
- [SOP 与协作纪要工作流改造方案](plans/2026-12-03-sop-minutes-workflow-redesign.md)：记录动态分组、累计优先+滑窗回退及工作流中间层适配设计。
- [公司 GitLab 仓库迁移参考](tasks/gitlab-migration.md)：记录内网 GitLab `origin` 与分支约定。

## 长期决策与正式契约

- **长期决策记忆**：[已确认项目边界与决策](memory/sop-boundaries.md)
- **生产 HiAgent 工作流**：[生产导入与测试用例指南](../生产HiAgentDSL/生产导入与测试用例指南.md)（含 01 非思考 / 02 深度思考两份可直接导入 YAML，以及可选单工作流试探模板 [hiagent-unified-workflow.yaml](plans/workflows/hiagent-unified-workflow.yaml)）
- **SOP 审查与协作纪要契约**：[设计](../modules/sop_review/design.md) · [接口](../modules/sop_review/api.md) · [OpenAPI](../modules/sop_review/openapi.json) · [后端接收](../modules/sop_review/backend-result-receiver.md) · [验收表](../modules/sop_review/acceptance.md) · [运行手册](../modules/sop_review/demo-runbook.md)
- **AI 智能问答契约**：[设计](../modules/qa/design.md) · [接口](../modules/qa/api.md) · [OpenAPI](../modules/qa/openapi.json) · [运行说明](../modules/qa/runbook.md) · [003 迁移](../modules/qa/migration-003.md)

## 当前待办（下一步）

1. **内网生产 HiAgent 实测与切换**：协调内网真实 HiAgent 工作流（目标模型 `DeepSeek-V4-Flash-0731-w8a8` 128k，按自部署 ~30 tps 留足 3 倍超时与 `MaxTokens` 余量）导入验证，就绪后替换 `hiagent-mock`。
2. **69 服务器编排路径同步**：下次更新 `192.168.16.69:/data/caoke/nanhang-preflight-ai` 检出前，同步把 `/data/caoke/.nanhang-sop-v07/deploy.sh` 中的 `-f compose.*.yaml` 更新为 `-f deploy/compose.*.yaml`。
3. **合规确认**：对外商业或正式生产交付前完成 `pymupdf`（AGPL-3.0）法务/商业授权确认或替换评估。
