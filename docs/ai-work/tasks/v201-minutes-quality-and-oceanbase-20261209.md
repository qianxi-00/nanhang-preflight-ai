# v2.0.1 纪要证据/路由质量跃升、外接数据库精简交付与真实 OceanBase 迁移验收记录（2026-12-09）

## 目标与背景

在 `v2.0.0`（`04d3433`）基础上聚焦四项核心任务并完成全链路闭环验收：
1. **协作纪要证据与结构质量跃升（纯非思考模式）**：恢复 `≤260` 字整段原文直引、`0` 块内同段重复引文、`100%` `qa`/`case` 逐轮 `turn.evidence` 归属（含测试控制台逐轮引文展示）、宏观议题（`sop-base-07`）纯 `paragraph` 护栏、安全案例（`二次开门`→`sop-base-09`、锂电池/电子设备冒烟→`sop-base-11`）精准路由、主会已覆盖规则 `main_baseline` 锚点防塌陷兜底，以及 SOP 8 要点分组 + 实质性深度复核预算收敛。
2. **内网生产交付精简为纯应用外接 OceanBase/MySQL 形态**：移除 `deploy/intranet/` 内嵌 MySQL 容器与附加包分支，收敛为单一外接 `DATABASE_URL` 应用交付包。
3. **测试服 `192.168.16.69` 实机直连公司真实 OceanBase CE 4.2.1.11**：切换至 `192.168.16.105:2881`（库 `icc_collab_test`，用户 `icc_app`），捕获并根因修复 OceanBase MySQL 5.7 协议兼容项，完成 QA 知识库入库与问答、AI 风险解读、3 场标准 SOP+纪要标杆全链路实测。
4. **置顶标杆刷新与旧库清理**：备份原 `118c07d` 置顶归档后刷新为 `v2.0.1-OB` 实测结果，并在全绿验证后清理 `69` 上本项目遗留的本地 MySQL/PostgreSQL 容器与镜像。

---

## 一、代码与配置变更清单（`dev`：`dd5f5d9..e2baf73`）

| 提交 | 变更概要 |
|---|---|
| `dd5f5d9` | 升级协作纪要证据溯源（`≤260` 整段原文、去重合并、Stage 1.5 `±1` 邻段精准提升、中阿数字归一）、`sop-base-07` 路由仲裁、非思考 `case`/`qa` 提示词与 SOP 8 要点分组（`group_max_points=8` / `final_group_max_points=8`）。 |
| `15e35d9` | 测试控制台 `tools/test_console/web/meeting.mjs` & `styles.css` 新增 `qa`/`case` 逐轮 `turn.evidence` 溯源展示与 `web_test.mjs` 单测。 |
| `235c79e` | 闭环第 1 轮双线独立深度审查全部 P1/P2（证据溯源边界、SOP 深度复核重分组、`minutes/v11` 缓存版本隔离、控制台 UI 安全与样式）。 |
| `a8060c5` | 闭环第 1 轮实测暴露的 3 项质量缺口：① `_v07_coverage.py` 主会已覆盖规则丢失主会锚点时回退 `main_baseline`（防止 `02` `sop-base-13` / `03` `sop-base-07` 塌陷）；② `_v07_content.py` 强化 `二次开门`→`sop-base-09`、电子设备冒烟→`sop-base-11` 安全路由及 `sop-base-07` 纯 `paragraph` 护栏；③ 补录确认对话转 `qa`、`sop-base-11` 拆分双 QA，且仅在实质未覆盖要点（`≥2` 项或命中核心风险关键词）时触发高危深审。 |
| `3f6512b` | 精简 `deploy/intranet/`（`docker-compose.yaml`、`deploy.sh`、`pack_offline.sh`、`.env.example`、`docs/deployment/intranet-production-deploy.md`）为外接 OceanBase/MySQL 纯应用交付，移除 `embedded-mysql`、`DB_MODE` 与 `mysql:8.0.39` 打包逻辑，新增 `database_url_issue()` 校验。 |
| `e2baf73` | **真实 OceanBase CE 4.2.1.11 兼容根因修复**：① `db_compat.supports_skip_locked()` 对 `server_version_info < (8, 0, 1)`（含 OB CE 4.2.1.11 上报 `5.7.25`）自动回退标准 `FOR UPDATE`，避免 `SKIP LOCKED` 触发 Error `1064`（覆盖 `v08_sender.py`、`v07_queue.py`、`qa_index_store.py`、`qa_turn_store.py`）；② `db_compat.mysql_table_indexes()` 在活连接上改查 `information_schema.STATISTICS`，绕过 OceanBase `BLOCK_SIZE 16384 LOCAL` DDL 语法对 `SHOW CREATE TABLE` 反射的干扰（覆盖 `ensure_index` 与 `sop_v07_store._drop_stale_mysql_index`）。 |

---

## 二、真实 OceanBase CE 4.2.1.11 兼容实测笔记

- **目标库信息**：`192.168.16.105:2881` · `5.7.25-OceanBase_CE-v4.2.1.11` · 库 `icc_collab_test`（`utf8mb4` / `utf8mb4_general_ci`，`lower_case_table_names=2`，`max_allowed_packet=16 MiB`）。
- **权限与建表**：账号 `icc_app` 对 `icc_collab_test` / `icc_collab_dev` 拥有 `ALL PRIVILEGES`（无全局 `CREATE DATABASE` 权限）；`migrate` 与 `qa-migrate` 在 `icc_collab_test` 中自动创建全部 **21 张**预飞算法表（与现有业务表 `0` 命名冲突），容器启动与全链路实测全程 **`0` Traceback / `0` 真实 SQL 错误**。
- **已验证兼容现象**：
  1. `FOR UPDATE SKIP LOCKED`：OceanBase CE 4.2.1.11 报 `1064` 语法错误，已通过 `e2baf73` `supports_skip_locked()` 在源头统一降级为 `FOR UPDATE`。
  2. `SHOW CREATE TABLE` 索引反射：OceanBase 输出 `BLOCK_SIZE 16384 LOCAL`，已通过 `e2baf73` `mysql_table_indexes()` 改查 `information_schema.STATISTICS` 消除索引探测问题（`qa_migration.py` / `qa_index_store.py` 仍有少量 SQLAlchemy `get_columns()` 良性 `SAWarning`，不影响列反射与功能）。
  3. `SELECT GET_LOCK(...)`：OceanBase 返回 `1305: FUNCTION GET_LOCK does not exist`，`db_compat.schema_lock` 按既有容错设计记录一次性 `WARNING` 并降级为幂等建表，无报错。
  4. 大手册上传注意：当前 OceanBase 实例 `max_allowed_packet=16 MiB`，生产环境如需写入更大单行载荷可建议 DBA 上调至 `64 MiB`。

---

## 三、`192.168.16.69` 实机全链路验收结果（数据源：`bench_v201_oceanbase.json`）

> 部署镜像：`nanhang-sop-primary:e2baf73`；运行配置：`group_max_points=8`、`final_group_max_points=8`、全 7 项能力 `thinking: disabled`、`output_tokens: 16384`、纯词法 QA（关闭 Embedding/Rerank）；模型后端：`hiagent-mock`（`deepseek-flash`）；数据库：真实 OceanBase `icc_collab_test`。

### 3.1 QA 知识库入库、问答与 AI 风险解读冒烟（OceanBase）

| 验证项 | 结果 | 关键实测指标 |
|---|---|---|
| 两本真实手册入库与关系倒排 | **PASS** | `doc-ob-cabin-crew-docx`（`1,181` 片 / `106,692` 倒排，max `600` 字）+ `doc-ob-cabin-ops-pdf`（`35` 片 / `2,921` 倒排，max `545` 字），合计 **`1,216` 片 / `109,613` 条 `qa_index_postings`**，`over_limit=0`，`postings_ready=1` |
| 标准 FAQ 同步 | **PASS** | `3` 条标准 FAQ（`faq-synth-01/02/03`）同步完成 |
| QA FAQ 命中（`ob-smoke-faq-01`） | **HTTP 200** | `qa_status=faq_answered`，`stages=["faq_match"]`，命中 `faq-synth-01`，`elapsed_ms=1,593.0`（冷态首问），0 LLM 调用 |
| QA 手册问答（`ob-smoke-doc-01` · Q1） | **HTTP 200** | `qa_status=supported`，`3` 条 `doc-ob-cabin-crew-docx` 原文来源，`answer_len=592`，`elapsed_ms=5,388.7` |
| AI 风险解读（`risk-ob-smoke-01`） | **HTTP 200** | `rule-door-coop-new-crew`，`processing_duration_ms=2,109`，`risk_summary_len=83`，`briefing_points=3`，`references=3`，`knowledge_truncated=false` |
| OceanBase 留痕核验 | **PASS** | `qa_sessions=2`、`qa_turns=2`、`risk_interpretation_runs=1`，5 个在线容器全程 **`0` Traceback / `0` 真实 OceanBase SQL 错误** |

### 3.2 3 场标准 SOP + 协作纪要质量对比（`118c07d` vs `v2.0.0` vs `v2.0.1-OB`）

| 场次 | 版本 | `main_final` / `supp` / `minutes` (`proc_ms`) | LLM Calls（全非思考） | 规则覆盖 | 块结构（`para`/`case`/`qa`） | 证据精确率 & `≤260` 整段直引 | `dup_same_seq` | `turn.evidence` 完整率 |
|---|---|---:|---:|---|---|---|---:|---|
| **01 · 0919-23**（CZ3105，82+10 段） | `118c07d`（含思考 `low`） | `9.55s` / `16.35s` / `154.30s` | — | `12/13`（缺 `12`） | `20` / `2` / `2` | `100.0%`（`72/72` 整段） | `0` | `6/6 (100%)` |
| | `v2.0.0`（`d5316fc`） | `5.08s` / `3.43s` / `18.78s` | `28` | `12/13`（缺 `12`） | `23` / `1` / `3` | `100.0%`（`38/70 = 54.3%` 整段） | `8` | `10/10 (100%)` |
| | **`v2.0.1-OB`（`e2baf73`）** | **`5.14s` / `3.43s` / `18.60s`**（总 wall `29.37s`） | **`31`**（100% 非思考） | **`12/13`（缺 `12`）** | **`16` / `2` / `6`**（含 3 补录 QA） | **`65/65 (100.0%)` 全整段** | **`0`** | **`20/20 (100%)`** |
| **02 · 0919-15**（CZ3101，72+9 段） | `118c07d`（含思考 `low`） | `9.38s` / `2.85s` / `164.72s` | — | `11/13`（缺 `03,04`） | `17` / `2` / `4` | `100.0%`（`73/73` 整段） | `0` | `16/16 (100%)` |
| | `v2.0.0`（`d5316fc`） | `5.03s` / `2.07s` / `20.88s` | `28` | `11/13`（缺 `03,04`） | `21` / `2` / `3` | `100.0%`（`20/71 = 28.2%` 整段） | `9` | `15/15 (100%)` |
| | **`v2.0.1-OB`（`e2baf73`）** | **`10.33s` / `2.04s` / `21.03s`**（含 1 次 3s 重试总 wall `80.56s`） | **`39+7=46`**（首轮 `39`，重试复用缓存仅 `+7`，100% 非思考） | **`11/13`（缺 `03,04`）** | **`19` / `2` / `7`**（含 1 补录 QA + `11` 双 QA） | **`69/69 (100.0%)` 全整段** | **`0`** | **`26/26 (100%)`** |
| **03 · 0919-33**（CZ3537，67+13 段） | `118c07d`（含思考 `low`） | `5.28s` / `3.10s` / `162.53s` | — | `11/13`（缺 `03,04`） | `15` / `0` / `4` | `100.0%`（`49/49` 整段） | `0` | `10/10 (100%)` |
| | `v2.0.0`（`d5316fc`） | `6.52s` / `4.96s` / `15.35s` | `26` | `11/13`（缺 `03,04`） | `18` / `0` / `3` | `100.0%`（`21/46 = 45.7%` 整段） | `2` | `9/9 (100%)` |
| | **`v2.0.1-OB`（`e2baf73`）** | **`7.06s` / `2.10s` / `16.63s`**（总 wall `27.56s`） | **`34`**（100% 非思考） | **`11/13`（缺 `03,04`）** | **`15` / `1` / `6`**（含 3 补录 QA） | **`47/47 (100.0%)` 全整段** | **`0`** | **`14/14 (100%)`** |

**R1 质量缺口全部闭环验证**：
- **Gap 1（覆盖锚点防塌陷）**：`02` `sop-base-13` 与 `03` `sop-base-07` 均触发 `minutes_coverage_anchor_fallback_main_baseline`，`02` `sop-base-13` 稳定保留 `1` 个主会块（`main_seqs=[36]`，`117` 字），三场无任何已覆盖规则塌陷为 0 块。
- **Gap 2（安全案例路由与宏观议题护栏）**：`01`「二次开门」案例稳定归属 `sop-base-09`（`case`，2 轮，`M69-M72`）；三场 `sop-base-07` 均为 **100% 纯 `paragraph`**（`4` / `3` / `3` 块，`0` `case`/`qa` 膨胀）；`02` `sop-base-09`/`sop-base-11` 与 `03` `sop-base-09` 安全案例全部精准归位。
- **Gap 3（补录 QA 与 `sop-base-11` 拆块）**：`01` `6` QA（含 `3` 补录 QA）、`02` `7` QA（含 `sop-base-11` 拆分「通信员报告要素」+「火情可控性判断」双 QA 与 `1` 补录 QA）、`03` `6` QA（含 `3` 补录 QA，`≥4`）。
- **三场证据总览**：**`181/181 = 100.0%`** 精确子串且 `≤260` 字整段原文直引、**`0`** `dup_same_seq_in_block`、**`60/60 = 100.0%`** 逐轮 `turn.evidence` 完整率（`84/84` 轮次引文 100% 精确整段）、**`39/39`** 规则覆盖 100% 一致。

---

## 四、置顶标杆刷新与旧 PG/MySQL 清理验证（`192.168.16.69`）

1. **置顶标杆备份与刷新**：
   - 原 `118c07d` 标杆归档已完整备份至 `/data/caoke/.nanhang-sop-v07/console-data/history-backup-118c07d/arch-benchmark-0{1,2,3}-*.json`。
   - `/data/caoke/.nanhang-sop-v07/console-data/history/arch-benchmark-0{1,2,3}-*.json` 已原子刷新为 `v2.0.1-OB`（`e2baf73`）实测结果（保留原 `schema_version=1`、`pinned=true`、`meeting_info`、`rules`、`main_segments`、`supplement_segments` 与 `10001:10001` `0600` 权限）。
   - 临时 OceanBase 凭证文件 `/data/caoke/.nanhang-sop-v07/ob_target.env` 已在切换后立即物理删除（`rm -f` 验证 `exists=no`）。
2. **旧本地数据库容器与镜像清理**：
   - 已停止并删除 `nanhang-sop-v07-mysql-1`（本项目已无任何本地 `mysql` 或 `postgres` 容器）。
   - 已无 `-f` 安全删除 `mysql:8.0.39`（`573 MB`）、`postgres:18-alpine`（`304 MB`）并移除 `pgvector/pgvector:0.8.2-pg16` 标签（宿主机其他团队运行中的 `WeKnora`/`complaint-dedup-validator`/`la-postgres`/`yuyi-asr`/`voice*` 容器与镜像均未触碰）。
3. **清理后在线探活复验（全部 `HTTP 200`）**：
   - `GET https://192.168.16.69:18117/healthz` → `200 {"status":"ok"}`
   - `GET http://127.0.0.1:18118/healthz` → `200 {"status":"ok"}`
   - `GET http://127.0.0.1:18118/api/sop/history` → `200`（3 条置顶 `v2.0.1-OB` 标杆去重正常，单条详情接口 `3/3 HTTP 200`）
   - `GET http://127.0.0.1:18118/api/qa/library/faqs` → `200`（`connected=true`, `total=3`）
   - `GET http://127.0.0.1:18118/api/qa/library/documents` → `200`（`connected=true`, `2` 本手册共 `1,216` 片）
   - `GET http://127.0.0.1:18118/api/history/counts` → `200`（`db_connected=true`）

---

## 五、本地自动化验证汇总与下一步

- **自动化门禁记录**：
  - `a8060c5` 全量离线单测：`uv run --locked pytest -q` → **`1129 passed, 36 skipped, 0 failed`**（`154.10s`）
  - `3f6512b` 内网精简编排门禁：`uv run --locked pytest -q tests/test_intranet_deploy_and_logging.py tests/test_config_yaml.py` → **`50 passed`**，`bash -n deploy/intranet/deploy.sh deploy/intranet/pack_offline.sh` exit `0`
  - `e2baf73` OceanBase 兼容单测：`uv run --locked pytest -q tests/test_db_compat.py` → **`13 passed in 0.23s`**
- **未执行项 / 下一步（待用户确认后推进）**：
  1. 确认 `v2.0.1` 验收无异议后，合并 `dev → test`、推送远端并按外接 OceanBase/MySQL 精简形态打包交付 `v2.0.1` 纯应用内网离线包（`pack_offline.sh --no-split --version v2.0.1`）。
  2. 现场生产 OceanBase 上线前，建议向 DBA 确认独立数据库/租户及 `max_allowed_packet >= 64M`。
  3. 后续按需清理 `qa_migration.py` / `qa_index_store.py` 在 OceanBase 下由 SQLAlchemy `get_columns()` 触发的少量良性 `SAWarning`。
