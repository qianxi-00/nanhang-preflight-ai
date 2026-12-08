# v1.0.1 稳定性加固、全仓深审闭环与发布交接记录（2026-12-08）

## 目标与背景

面向内网生产 `v1.0.0 → v1.0.1` 轻量增量升级与 69 测试服三模块统一 Token 验收，对模型网关、SOP 审查/纪要链路、QA 全新空库初始化、AI 风险解读、测试控制台及内网双容器升级脚本进行根因修复与全仓深度复审。

## 核心改动清单

### 1. HiAgent DSL 与模型网关加固
- **HiAgent DSL 切换为 JSON 输出**（`docs/生产HiAgentDSL/南航航前协作.yaml`、`docs/生产HiAgentDSL/生产导入与测试用例指南.md`）：
  - 将单节点 `大模型_非思考` 的 `OutputFormat` 由 `text` 切换为 `json`（保留单节点、`raw_output`、`Temperature: 0`、`MaxTokens: 32768`、`TimeoutSeconds: 180` 不变），补齐 `minutes_route` 说明及原位切换/重导指引；同步更新 `tests/test_config_yaml.py` 断言。
- **JSON 抽取 + Schema 安全归一化 + 脱敏日志**（`src/preflight_ai/platform/hiagent_model.py`、`src/preflight_ai/platform/sop_v07_model.py`）：
  - 新增字符串字面量与转义感知的尾逗号清理（`_strip_trailing_commas`）与平衡 `{...}` 扫描提取（`_iter_balanced_objects`，含未闭合上限保护），兼容前后自然语言与未包围栏输出，严格拒绝多顶层对象歧义与顶层数组。
  - 新增 `_coerce_for_schema`：仅在严格 `schema.model_validate` 失败后执行一次且归一化后仍须完整通过 `schema.model_validate`；支持递归剔除良性多余键、纯数字字符串转 `int`（严拒 `bool`/小数）、非可空 `list` 字段 `None → []`、`Literal` 去首尾空白、`str | None` 的 `"null"/"None"/""` 归一为 `None`（不放宽必填约束）。
  - sync/async 双路径与 `StructuredModel` 均补齐脱敏失败告警（仅输出 `capability`/`schema`/`stage`/安全白名单 `loc:type`/`raw_len`，绝不输出原文或密钥）。

### 2. SOP 审查、会议纪要与 Worker / Sender 稳定性加固
- **SOP 扫描拆组与单点纠错重试**（`src/preflight_ai/modules/sop_review/v07_review.py`）：
  - `_findings` 将 `WindowBudgetError` 与 `reserve()` 前置分离；当 `len(expected) > 1` 遇 `MODEL_INVALID_OUTPUT`/`MODEL_OUTPUT_LIMIT` 时自动触发二分拆组并发重跑（严格受 `quota['repair']` 守恒保护）；单点或畸形输出触发 1 次定向 JSON 纠错重试并记录脱敏日志。
  - `_visible_refs` 证据容错增强：短段省略 `quote` 回填容差放宽至 `<=240` 字；新增 `_align_verbatim_quote`，仅在规范化全/半角标点与空白后于锁定段落内唯一连续命中时贴回原文子串，改字/删标点/歧义仍严格拒识。
- **Worker / 纪要 / Sender 深审修复**（`src/preflight_ai/app/v07_worker.py`、`src/preflight_ai/modules/meeting_minutes/v07.py`、`src/preflight_ai/app/v08_sender.py`）：
  - 修复多组拆分规则误触发 `on_rule_confirmed` 竞态，使用 `draft_lock` 快照与异常时主动取消未启动投机 Future；补齐 `_deep_verify_uncovered` 单窗合并与可降级错误保护（租约/超时/网络异常照常上抛）。
  - 修复多批规则路由 `verified_key` 缓存碰撞；补齐 `_route_window`/`_draft_window` 脱敏重试日志。
  - 修复 `Sender._pump` 瞬时 DB 异常导致失败 Future 滞留 `active` 的死循环风险，并在 PG LISTEN 循环增加完成态即时唤醒。

### 3. QA 全新空库自愈与 Risk / 控制台 / 内网部署加固
- **P0 全新空库 QA `KNOWLEDGE_NOT_READY` 根治**（`src/preflight_ai/platform/qa_turn_store.py`、`src/preflight_ai/app/qa_worker.py`、`src/preflight_ai/app/allinone.py`）：
  - 新增 `TurnStore.ensure_fresh_faq_ready()`：单事务（PG 持 `pg_advisory_xact_lock(1176505607)`）仅在 `qa_faq_snapshots` 为 0 行且 `qa_faq_head` 无任何非空 `etag` 时调用 `complete_faq_sync(conn)` 发布首版权威快照，同时 100% 保留老库 003 `begin_faq_sync()` 隔离语义。
  - `qa_worker --init-db --bootstrap-empty-faq` 与 `allinone.py` 启动迁移联动，首启或 `v1.0.0` 卡住库升级后自动输出 `qa_fresh_faq_bootstrapped`。
- **QA / Risk / 控制台 / 内网脚本深度修复**：
  - `modules/qa/turns.py` & `platform/qa_index_store.py`：兼容省略 `uncovered`、过滤空白/标点 `uncovered`、归一化 `_FaqMatch.faq_id`、修复 `_ground_quote` 极短块边界、`lexical()` SQL 回退统一经 `_public_row` 过滤内部 `terms`。
  - `modules/risk_interpretation/service.py` & `platform/risk_store.py`：修复 Singleflight leader `CancelledError` 误取消 follower 请求、畸形 dict 未触发修复重试、`risk_store.setup()` PG 并发 DDL 竞态与 `prune_old_runs` 批量上限保护。
  - `allinone.py` & `tools/test_console/server.py`：`supervise()` 捕获 `Popen` `OSError` 并按指数退避恢复，不阻塞 `api`/`test-console` 健康检查；`/api/qa/upload` 上游 `>=400` 统一清理暂存文件。
  - `deploy/intranet/{deploy.sh,pack_offline.sh}` & `docs/deployment/intranet-production-deploy.md`：统一纯 LF 行尾与 `100755` 权限、`pack_offline.sh --app-only` 跳过 `.env` 防覆写线上配置、`deploy.sh upgrade` 支持直传增量包目录并清理 `.env.bak`、`cmd_backup` 失败清理残缺文件，手册统一使用 `bash deploy.sh`。

## 二轮独立复审 3 项发现与闭环

1. **QA 校验错误日志脱敏**（`src/preflight_ai/modules/qa/turns.py`）：`_validation_error_summary` 改用 `exc.errors(include_url=False, include_input=False)`，逐段以 ASCII 白名单 `^[A-Za-z0-9_.-]{1,40}$` 清洗 `loc`/`type`（中文/换行/异常键替为 `<key>`，总长 `<=200`），已补单测回归。
2. **内网增量升级目录模式误选镜像**（`deploy/intranet/deploy.sh`）：`cmd_upgrade` 移除无前缀 `"${target}/images/"*.tar` 兜底，仅按 `${APP_IMAGE}-*.tar` 查找并在多于 1 个候选时 `[ERROR]` 报错退出，防止误选 `pgvector-*.tar` 或错版本，已补单测回归。
3. **纪要路由非法 `rule_id` 流入 `task_failure` 日志**（`src/preflight_ai/modules/meeting_minutes/v07.py`、`src/preflight_ai/app/v07_worker.py`）：双层防线（`_validate_route_output` 固定文案不拼入模型 `rule_id` + `_safe_failure_detail` 对 `MinutesError` 仅输出 `MinutesError:{exc.code}`），已补中/英文转写混入 `rule_id` 零泄漏回归测试。

## 全量自动化门禁结果

- **Python 全量单测**（`pytest tests/ -q`）：**1265 passed, 26 skipped, 0 failed**（110.77s）
- **测试控制台前端单测**（`node --test tools/test_console/web_test.mjs`）：**20 passed, 0 failed**
- **内网部署脚本检查**：`bash -n deploy/intranet/deploy.sh deploy/intranet/pack_offline.sh` **exit 0**，纯 LF（`CRLF=0`），Git 模式 `100755`
- **双容器编排配置检查**：`docker compose --env-file deploy/intranet/.env.example -f deploy/intranet/docker-compose.yaml config -q` **exit 0**
- **密钥卫生扫描**：全量 diff 零真实 API Key / Token 落盘

## 下一步（发布与验收）

1. 合入 `test` 分支并打标推送 `v1.0.1`（不动 `prod`/`main`）。
2. 更新 `192.168.16.69` 测试服并统一三模块 Token 为 `NH-Preflight-AI-2026`，完成三模块真实端到端验收。
3. 在 69 构建 `v1.0.1` `--app-only` 轻量增量升级包并执行 `v1.0.0 → v1.0.1` 隔离无损升级冒烟。
4. 分发增量包（含 95MB 分卷与回读校验）至共享盘，并发布内网 GitLab `v1.0.1` Release。
