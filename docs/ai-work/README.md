# 工作索引

## 当前基线与发布状态

- **最新正式基线**：`release-20261204-3`（`prod` / `main` 对齐至 `ac6f726`，已同步内网 `origin` 与 GitHub 私密仓库 `qianxi-00/nanhang-preflight-ai`）。
- **最新开发与测试进度（`dev` / `test` / `v1.1.0`）**：[v1.1.0 MySQL / OceanBase 全面迁移、深度复审、69 真机验证与双模式发布记录（2026-12-08）](tasks/v110-mysql-oceanbase-migration-20261208.md) —— 全仓主存储层（`db_compat.py`、SOP 审查与纪要、智能问答、AI 风险解读、测试控制台、历史清理与一体化启动器）全面支持 **MySQL 8.0 / OceanBase（MySQL 模式）** 并保持 PostgreSQL / SQLite 零退化；交付一套编排双模式离线包（`DB_MODE=external` 外接单 `app` 核心包 + `DB_MODE=embedded` 可选 `mysql:8.0.39` 镜像附加包）；独立深度复审 **2 P0 + 4 P1 + 4 P2** 全部闭环修复（`24addb8`）；全量门禁 Python **`1307 passed, 34 skipped, 0 failed`**、前端 Node **`20/20 passed`**、真实 MySQL 8.0.39 集成测试 **`8/8 passed`**；`192.168.16.69` 无损切至 MySQL 8.0.39（保留原 PG 卷）并完成三模块全链路真实 E2E 验证通过（0 Traceback / 0 MySQL Error / 0 密码泄露），待明日现场直连内网真实 OceanBase 实测验收。
- **上轮开发与测试进度（`test` / `v1.0.1`）**：[v1.0.1 稳定性加固、全仓深审闭环与发布交接记录（2026-12-08）](tasks/v101-hardening-and-release-20261208.md) —— 完成 HiAgent DSL `OutputFormat: json` 切换与模型网关 JSON 抽取/Schema 归一化/脱敏告警、SOP 扫描拆组重试与标点空白唯一对齐、Worker/纪要/Sender 竞态与死循环修复、全新空库 QA `ensure_fresh_faq_ready()` 自愈、Risk Singleflight 取消隔离与内网 `--app-only` 增量升级加固，二轮独立复审 3 项发现全部闭环；全量门禁 `pytest` **`1265 passed, 26 skipped, 0 failed`**、`web_test.mjs` **`20 passed`**、`bash -n` 与 `compose config` 全部通过。
- **上轮内网交付进度（`dev` / `v1.0.0`）**：[内网双容器离线部署形态、全链路日志增强与生产部署测试手册（2026-12-08）](tasks/intranet-deploy-and-logging-20261208.md) —— 交付内网生产方案 B 双容器离线编排（`deploy/intranet/`：一体化 `app` 容器 + 无宿主机端口私有 `postgres` + 参数化 `deploy.sh`/`pack_offline.sh`）、全模块统一滚动脱敏日志（`logging_setup.py` + 6 个分模块日志文件）、三模块统一 `SERVICE_TOKEN` 与可选 `AUTH_DISABLED` 开关，以及完整生产部署与前台测试手册 [intranet-production-deploy.md](../deployment/intranet-production-deploy.md)。
- **上轮开发进度（`test` @ `45dc5ae`）**：[全仓缺陷修复、100x 性能重构与 69 真实 HiAgent 标杆实测记录（2026-12-08）](tasks/full-audit-100x-impl-20261208.md) —— 完成全仓四线 P0/P1 安全与稳定性修复、第一性原理 100x 性能重构（PG `LISTEN/NOTIFY`、长连接池与原生异步、HiAgent sync 短链路、SOP KV Prefix Cache + 流式并发终审/投机起草、QA 紧致矩阵 + `tsvector`/GIN + 短锚点引用、Risk 内容哈希 LRU + Singleflight + 异步审计、控制台 SQL 投影下推）、二轮独立复审 2×P0+7×P1 闭环及上线暴露的 3 处实机缺陷修复（`.dockerignore`、`pgvector` JSON `'null'` `CASE WHEN` 短路、`v08_sender` 阻塞事件空载忙等）。本地门禁 `pytest` **`1230+ passed`**、`web_test.mjs` **`20 passed`**；`192.168.16.69`（`dev` @ `6add1f5`）全容器升级与 10 个标杆真实 HiAgent 实测全部通过：SOP 纪要耗时 **`154–165s → 48–78s`（2.1–3.4x 加速，39/39 规则覆盖 100% 一致）**、QA 总耗时 **`3.1–4.8s`（词法温检索 `14–17ms`）**、Risk 冷启动 **`1.17–2.45s` / LRU 温命中 `5.98ms` / 4 路 Singleflight `1.64s`**、`qa-worker` 空载 CPU **`14% → 0.3%`**、PG 空载降至 **`2.9 xact/s`**，已合并推送 `test`。
- **上轮开发进度（`dev`）**：[统一三模块历史测试记录、风险解读留痕入库与 69 清库标杆化（2026-12-07）](tasks/unified-history-and-prune-20261207.md) —— 新增 AI 风险解读可选 PG 轻量留痕表 `risk_interpretation_runs`（`risk_interpretation.record_history` 开关、非阻断写入）、升级测试控制台统一历史抽屉支持「会议流程 / 智能问答 / AI 风险解读」三模块回放/标杆归档/风险报错一键重试，并交付安全清库工具 `tools/prune_test_history.py`。本地门禁 `pytest` **`1175 passed, 26 skipped`**、`web_test.mjs` **`17 passed`**；`192.168.16.69`（`dev` @ `d9c991c`）已完成 `pg_dump` 备份、SOP 清理（`86 → 20` + 原 3 标杆）、QA 旧会话清空（`19 → 0`，知识库零影响）及 QA 3 条 + Risk 4 条实时标杆预置，待页面验收后合入 `test`。
- **上轮开发进度（`test` @ `30c2e57`）**：[AI 风险解读模块实现、控制台接入与测试服验收记录（2026-12-07）](tasks/risk-interpretation-impl-20261207.md) —— 完成 `POST /api/v1/risk/interpret` 后端无状态同步模块（默认 `enabled=false`、`RISK_SERVICE_TOKEN` 留空回退 `SERVICE_TOKEN` 且支持独立配置、32k UTF-8 预算裁剪、4 级防幻觉校验 + 单次定向纠错重试）、Compose `api` 挂载 `model.env`/`hiagent_net`、测试控制台第 3 Tab（4 组 `SYN` 合成预设 + 4 路并发实测）及 Apifox 项目 `9082858`（`main` 分支）7 条自动化测试用例。
- **上轮开发/测试进度（`test`）**：[智能问答片级引用归并与语义切片重构（2026-12-04）](tasks/qa-chunking-and-source-consolidation-20261204.md) —— 在 `turns.py` 实现片级 `chunk_id` 引用归并（同片共享 `[N]`、保留严核验、对外返回整片原文），并在 `qa_docreader.py` 实现条款整块前瞻分块、`<80` 碎片吸收、续片原标题锚点及 PDF 表格转 Markdown。QA 与控制台全量单测 **`321 passed / 6 skipped / 0 failed`**；`192.168.16.69`（`nanhang-sop-primary:30b5cf0`）两本手册已重切激活 `v3`（`<80` 碎片 `20→0`、`true_mid_list` `0`、PDF Markdown 表 `0→16`），实测 Q1 引用由 `16` 条收敛至 `4` 条并消除原跨片漏句误报，待用户验收后晋级 `prod` / `main`。
- **上轮控制台发布记录**：[统一测试控制台 SOP 会议历史记录与标杆导入（2026-12-04）](tasks/console-sop-history-20261204.md) —— 在 `tools/test_console` 新增双源（只读 Postgres + 持久化 `/var/lib/test-console/history` 归档）历史测试记录抽屉、工作台只读回放与 Step 2 三阶段覆盖对比，测试服 `http://192.168.16.69:18118` 已导入 3 场 `118c07d` 置顶标杆并与 75 条实时库记录合并去重（`total=78`），pytest `14 passed`、`node:test` `13 passed` 及实机浏览器端到端验收全部通过。
- **上轮质量基线记录**：[SOP 与协作纪要质量优化及三场实会回归记录（2026-12-04）](tasks/sop-minutes-quality-opt-20261204.md) —— 四轮 `118c07d` 采用分级思考策略（`sop_live_review`/`sop_review` 关闭思考 + `sop_final_review`/`minutes_compose` 开启 `low`，`6` 要点分组、`10/20` 并发），并在 V0.8 对齐模式过滤纯补录规则泄漏蓝区及禁止 `sop-base-04` 跨规则借用。14 个核心单测 **`267 passed / 0 failed`**，`192.168.16.69` 实测 `146/146` 代理零失败、`9/9` OpenAPI 校验通过、`0` 正文错词；主会 `5.28–9.55s`（`3/3 ≤30s`）、纪要 `154.3–164.7s`（`3/3 ≤180s`）、补录 `2.85–3.10s`（`0919-23` 上游尾抖 `16.35s`）（报告 [runtime/real_meeting_eval_20261204/](../../runtime/real_meeting_eval_20261204/测试总结.md)）。

## 近期里程碑记录

- [AI 风险解读设计方案与接口契约定稿（2026-12-07）](tasks/risk-interpretation-design-20261207.md)：对标最新 V0.7 需求（`\\192.168.16.99\Share\航前协作需求规格说明书V0.7.docx`）与《风险因子详情-20261204.xlsx》（14 个一期有效因子 + 4 个暂缓橙色因子），锁定**同步单条无状态直返**（`POST /api/v1/risk/interpret`、`factor_code` 可选、`factors[].source_data` schema 无关）、**仅消费透传关联知识不耦合 `qa` 知识库**、**32k 非思考 HiAgent 预算与句段安全裁剪**及 **4 级反幻觉核验 + 单次纠错重试**方案，交付 [risk_interpretation 契约三件套](../modules/risk_interpretation/design.md)，待 Apifox 导入并评审后实现代码。

- [仓库清理、编排归位与文档对齐记录（2026-12-04）](tasks/repo-cleanup-and-docs-refresh-20261204.md)：清理废弃 worktree、缓存与历史归档，将 9 个在役 Compose 文件与 `ingress.nginx.conf` 统一迁入 [deploy/](../../deploy/README.md)，并全面刷新仓库入口文档与模块手册。

- [统一测试控制台与独立解耦 HiAgent 模拟代理（2026-12-03）](tasks/test-console-and-standalone-hiagent.md)：交付三容器解耦拓扑（独立 `hiagent-mock` + `nanhang-hiagent-net` + 离线统一测试控制台 `tools/test_console` `18118`），下线旧 `qa_workbench`，纯 HiAgent E2E `33/33` 通过（脱敏报告 `runtime/console-e2e-verify.json`）。
- [审查修复、文档对齐与 Apifox 同步（2026-12-03）](tasks/review-fixes-20261203.md)：修复 HiAgent 超时/异常停止防孤儿运行、`MAIN_FINAL` 60 秒 0 重跑、纪要多窗起草与证据严格化、DOCX `128 MiB` 解压防炸弹及引文数字/否定词校验，全量 PG `1168 passed / 4 skipped`，Gate-1 实模 `45/45` 通过（报告 `runtime/review-fix-verify.json`）。
- [ABC 三线统一 dev 集成与实网验收（2026-12-02 ~ 12-03）](tasks/unified-dev-integration.md) · [方案](plans/2026-12-02-unified-dev-integration.md)：完成 SOP/纪要架构重构、`config.yaml` + `.env` 配置分层、QA 本地无 OCR 解析（`chunk_max_chars=1000`）与 `jieba` BM25 检索，连续通过 Gate-1 与 `192.168.16.69` Gate-2 全链路验收（报告 `runtime/gate2-server69-report.json`）。
- [SOP 与协作纪要工作流改造方案](plans/2026-12-03-sop-minutes-workflow-redesign.md)：记录动态分组、累计优先+滑窗回退及工作流中间层适配设计。
- [公司 GitLab 仓库迁移参考](tasks/gitlab-migration.md)：记录内网 GitLab `origin` 与分支约定。

## 长期决策与正式契约

- **长期决策记忆**：[已确认项目边界与决策](memory/sop-boundaries.md)
- **HiAgent 工作流**：[生产导入与测试用例指南](../生产HiAgentDSL/生产导入与测试用例指南.md) · [南航航前协作.yaml](../生产HiAgentDSL/南航航前协作.yaml)（工作流名 `南航航前协作`，全模块统一非思考模式，覆盖 SOP 审查/终审、纪要路由/生成、智能问答与 AI 风险解读，`DeepSeek-V4-1-Flash-1017-Non-Thinking` + `OutputFormat: json`）
- **SOP 审查与协作纪要契约**：[设计](../modules/sop_review/design.md) · [接口](../modules/sop_review/api.md) · [OpenAPI](../modules/sop_review/openapi.json) · [后端接收](../modules/sop_review/backend-result-receiver.md) · [验收表](../modules/sop_review/acceptance.md) · [运行手册](../modules/sop_review/demo-runbook.md)
- **AI 智能问答契约**：[设计](../modules/qa/design.md) · [接口](../modules/qa/api.md) · [OpenAPI](../modules/qa/openapi.json) · [运行说明](../modules/qa/runbook.md) · [003 迁移](../modules/qa/migration-003.md)
- **AI 风险解读契约（0.1.0，已实现）**：[设计](../modules/risk_interpretation/design.md) · [接口](../modules/risk_interpretation/api.md) · [OpenAPI](../modules/risk_interpretation/openapi.json)

## 当前待办（下一步）

1. **内网生产 HiAgent 实测与切换**：协调内网真实 HiAgent 工作流（目标模型 `DeepSeek-V4-Flash-0731-w8a8` 128k，按自部署 ~30 tps 留足 3 倍超时与 `MaxTokens` 余量）导入验证，就绪后替换 `hiagent-mock`。
2. **69 服务器编排路径同步**：下次更新 `192.168.16.69:/data/caoke/nanhang-preflight-ai` 检出前，同步把 `/data/caoke/.nanhang-sop-v07/deploy.sh` 中的 `-f compose.*.yaml` 更新为 `-f deploy/compose.*.yaml`。
3. **合规确认**：对外商业或正式生产交付前完成 `pymupdf`（AGPL-3.0）法务/商业授权确认或替换评估。
