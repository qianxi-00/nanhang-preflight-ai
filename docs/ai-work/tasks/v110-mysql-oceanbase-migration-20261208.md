# v1.1.0 MySQL / OceanBase 全面迁移、深度复审、69 真机验证与双模式发布记录（2026-12-08）

## 目标与背景

面向内网生产环境对接 **OceanBase（MySQL 兼容模式）** 与可选私有内置 **MySQL 8.0.39** 的双形态交付需求，完成全仓主存储层（SOP 审查与纪要、智能问答、AI 风险解读、测试控制台、历史清理、一体化启动器与离线部署编排）从 PostgreSQL 独占平滑升级为 **MySQL 8.0 / OceanBase 主力兼容 + PostgreSQL / SQLite 零退化并存**，并在 `192.168.16.69` 完成 MySQL 8.0.39 真机全链路集成与 E2E 验收。

## 核心改动清单

### 1. 公共多方言数据库底座（`3cf96ac`）
- **依赖与驱动**（`pyproject.toml`、`uv.lock`）：新增 `pymysql`（`1.2.4`）与 `cryptography`（`46.0.7`），支持 MySQL 8.0 `caching_sha2_password` 与 OceanBase MySQL 协议直连。
- **方言兼容层**（`src/preflight_ai/platform/db_compat.py`、`tests/test_db_compat.py`）：
  - 统一实现 `dialect_name()`、`is_mysql()` / `is_postgres()` / `is_sqlite()`、`EPOCH_FLOAT`（`DOUBLE(asdecimal=False)` 避免 `Decimal` 污染与 32 位精度损失）、`LONG_TEXT`（`LONGTEXT`）、`upsert_stmt()`（PG `ON CONFLICT` / MySQL `ON DUPLICATE KEY UPDATE`）、`ensure_index()`（兼容 MySQL 1061 幂等）、`server_engine_kwargs()`（`charset=utf8mb4`、`pool_pre_ping`、`pool_recycle=1800`、`connect_timeout` 与 `isolation_level="READ COMMITTED"`）、`schema_lock()`（PG `pg_advisory_xact_lock` / MySQL `GET_LOCK` 及 OceanBase 降级）。

### 2. SOP 审查、会议纪要与异步推送适配（`7242d71`）
- **文件**：`src/preflight_ai/platform/sop_v07_store.py`、`src/preflight_ai/modules/sop_review/v07_queue.py`、`src/preflight_ai/app/v07_worker.py`、`src/preflight_ai/app/v08_sender.py`、`src/preflight_ai/app/v07_api.py`、`tests/test_sop_mysql_dialect.py`。
- 全部表结构采用显式 `VARCHAR` 长度与 `utf8mb4_unicode_ci` 键宽约束（单索引键严格 `<= 3072B`）、去 `RETURNING` 改用跨方言查询/Upsert、`FOR UPDATE SKIP LOCKED` 兼容 MySQL 8.0 / OceanBase；非 PG 模式自动降级为可中断 `Event.wait()` 轻量轮询（保留 PG `LISTEN/NOTIFY` 零退化）。

### 3. 智能问答存储、索引、台账与 Worker 适配（`dec1b85`）
- **文件**：`src/preflight_ai/platform/qa_index_store.py`、`src/preflight_ai/platform/qa_turn_store.py`、`src/preflight_ai/platform/qa_sync_ledger.py`、`src/preflight_ai/app/qa_worker.py`、`tests/test_qa_mysql_dialect.py`。
- 兼容 MySQL/OceanBase 下 `qa_faq_snapshots`、`qa_faq_head`、`qa_index_versions`、`qa_chunks`、`qa_sync_ledger` 与 `ensure_fresh_faq_ready()` 首版 FAQ 自愈；向量列回退 `MEDIUMTEXT`、词法检索在无 `tsvector`/GIN 方言下无缝走 `CAST(locator AS CHAR)` 与 `LIKE` + `jieba` BM25 精排；全量保留 PG `pgvector` 与 `tsvector` 路径。

### 4. 风险留痕、一体化启动器、历史清理与控制台只读引擎（`c0b48cf`）
- **文件**：`src/preflight_ai/platform/risk_store.py`、`src/preflight_ai/app/allinone.py`、`tools/prune_test_history.py`、`tools/test_console/db_reader.py`、`tests/test_console_mysql_dialect.py`。
- `risk_store.py` 跨方言建表与批量清理；`allinone.py` 启动前通用等待数据库就绪（支持 `DB_WAIT_SECONDS`）；`db_reader.py` 适配 MySQL/OceanBase JSON 投影（`JSON_EXTRACT` / `JSON_UNQUOTE` / `JSON_LENGTH`）、分页与关键字搜索；`prune_test_history.py` 支持 MySQL/OceanBase 清理。

### 5. 双模式离线部署编排、分包构建与集成测试（`c6fdced`、`d8d9b26`）
- **部署与打包**（`deploy/intranet/{docker-compose.yaml,.env.example,deploy.sh,pack_offline.sh}`、`deploy/compose.mysql.yaml`、`deploy/compose.qa.yaml`、`docs/deployment/intranet-production-deploy.md`）：
  - 一套编排由 `DB_MODE` 切换 **`external`（推荐默认：外接 OceanBase/MySQL，单 `app` 容器）** 与 **`embedded`（内置私有 `mysql:8.0.39` + `app` 双容器，通过 `--profile embedded-mysql` 启用且零宿主机数据库端口）**。
  - `pack_offline.sh` 支持 `--mode core`（仅应用镜像与编排/脚本/手册）、`--mode mysql-addon`（独立 `mysql:8.0.39` 离线镜像附加包）、`--mode full` 与 `--app-only` 增量升级包。
  - 完善 OceanBase 建库授权 SQL、`user%40tenant%23cluster` URL 编码规范、特殊字符单引号提示与双模式运维手册。
- **真库集成测试套件**（`tests/test_mysql_compat.py`、`.gitattributes`）：新增 1663 行真实 MySQL 8.0 端到端兼容测试，并锁定 `*.sh` 纯 LF 换行。

## 独立深度复审发现与全部修复闭环（`24addb8`）

针对 `fb18649..HEAD` 执行独立深度审查，共识别 **2 项 P0 阻断、4 项 P1 强烈建议、4 项 P2 优化**，已全部最小根因修复并补齐单测回归：

| 级别 | 编号 | 问题描述 | 根因修复位置与内容 |
|---|---|---|---|
| **P0** | P0-1 | 内置 MySQL 8.0.39 `mysqldump` 缺 `--no-tablespaces`，无全局 `PROCESS` 权限时 `backup` 与 `embedded` 模式 `upgrade` 必败 | `deploy/intranet/deploy.sh`：`cmd_backup` 增加 `--no-tablespaces --set-gtid-purged=OFF --default-character-set=utf8mb4`；`cmd_restore` 增加 `--default-character-set=utf8mb4`；同步手册与单测 |
| **P0** | P0-2 | MySQL 8.0 默认 `REPEATABLE READ` 导致 `TurnStore.submit()` 8 次重试读陈旧 ReadView 必返 `503` 并诱发 InnoDB Gap Lock 死锁 | `src/preflight_ai/platform/db_compat.py`：`server_engine_kwargs()` 的 `mysql` 分支显式设置 `isolation_level="READ COMMITTED"`（统一 PG / OceanBase / MySQL 语义） |
| **P1** | P1-1 | `logging_setup.py` DSN 脱敏正则遗漏 `mysql://` / `mysql+pymysql://` 密码 | `src/preflight_ai/platform/logging_setup.py`：扩展 `_DSN_CRED_RE` 覆盖 `postgres*` 与 `mysql*`（含 OceanBase 转义/未转义 `@` 用户名及含 `@` 密码） |
| **P1** | P1-2 | `schema_lock` `GET_LOCK` 超时返 `0` 仍强行进 DDL；OceanBase 无 `GET_LOCK` 降级路径下 `ALTER TABLE ADD COLUMN` 缺 Error `1060` 幂等保护 | `db_compat.py`：`GET_LOCK` 返回 `0` 抛 `TimeoutError`（仅 `SQLAlchemyError` 降级告警）；`qa_index_store.py` 捕获 MySQL Error `1060` 幂等忽略 |
| **P1** | P1-3 | `deploy.sh` `redact_database_url` 遇到未转义 `@` 的 OceanBase 用户名时正则失配泄露明文密码 | `deploy/intranet/deploy.sh`：用户名段放宽为 `[^:/]+`，兼容 `%40`/未转义 `@` 及密码含 `@` 且不误伤无密码 URL |
| **P1** | P1-4 | `v07_worker.py` 非 PG 模式处于 `storage_retry_at` 退避期时仍每秒调用 `next_wakeup_delay()` 撞库 | `src/preflight_ai/app/v07_worker.py`：非 PG 空闲分支先检 `storage_retry_at`，退避期内直接 `wait` 剩余退避时长 |
| **P2** | P2-1 | `qa_worker.py` 非 PG 无 `wake` 时 `index`/`callback` 线程 `0.25s` 轮询放大空载 QPS | `src/preflight_ai/app/qa_worker.py`：无 `wake` 时 `index`/`callback` 轮询间隔取 `max(poll_seconds, 1.0)`（`turn` 保持原间隔） |
| **P2** | P2-2 | `allinone.py` `wait_for_database()` 未显式设置 `connect_timeout` | `src/preflight_ai/app/allinone.py`：复用 `server_engine_kwargs(..., pool_size=1, max_overflow=0, connect_timeout=5)` |
| **P2** | P2-3 | `db_reader.py` `LIKE ... ESCAPE '\\'` 在 `NO_BACKSLASH_ESCAPES` 租户下触发 MySQL 1210 | `tools/test_console/db_reader.py`：`list_chunks` 改用 `ESCAPE '/'` |
| **P2** | P2-4 | `.env` 密码含 `$` 等 Shell 特殊字符时 `source .env` 可能触发未定义变量报错 | `docs/deployment/intranet-production-deploy.md`：补充 URL 编码与单引号包裹说明 |

## 自动化验证证据

- **Python 全量单测**（`uv run --locked pytest tests/ -q`）：**`1307 passed, 34 skipped, 0 failed`**（115.20s，0 warnings）
- **测试控制台前端单测**（`node --test tools/test_console/web_test.mjs`）：**`20 passed, 0 failed`**
- **真实 MySQL 8.0.39 集成测试**（69 临时库 `preflight_it_v110` 跑 `pytest tests/test_mysql_compat.py -v`，完成后已 `DROP DATABASE`）：**`8 passed in 29.37s`**（覆盖 `READ COMMITTED`、双精度 epoch、256B `utf8mb4` 主键、`SKIP LOCKED`、`ESCAPE '/'`、`MEDIUMTEXT` 向量、只读防御、`prune`）
- **脚本与编排静态门禁**：`deploy/intranet/{deploy.sh,pack_offline.sh}` Git 权限 `100755`、纯 LF（`CR=0`）、`bash -n` exit `0`；`docker compose config`（`external` / `embedded` / `compose.mysql.yaml`）exit `0`；全量 diff 零真实密钥与 `Co-Authored-By:`。

## `192.168.16.69` 切换 MySQL 8.0.39 与全链路真实 E2E 验证证据

69 测试服已基于 `24addb8`（镜像 `nanhang-sop-primary:24addb8`，ID `d200502d7585`，含 `pymysql==1.2.4` / `cryptography==46.0.7`）无损切换至 MySQL `8.0.39`，自动建齐 **20 张 InnoDB 表**（`utf8mb4_unicode_ci`），日志确认出现 `qa_fresh_faq_bootstrapped`，全栈 `mysql`/`api`/`test-console`/`ingress` 均 `Up (healthy)`：

| 验证环节 | 实测结果与精确指标 |
|---|---|
| **鉴权与探活（18117 / 18118）** | 错 Token 调 SOP / QA / Risk 均 `401`；API HTTPS/HTTP `/healthz` 与 Console `/healthz` 均 `200`；`/api/env/health` `api`/`db`/`hiagent_mock` 全 `ok=true`；`/api/history/counts` `db_connected=true` |
| **QA 知识库、切片搜索与 SSE 问答** | 3 条 FAQ 全 `enabled=true`；上传 350KB 真实 PDF（`doc-e2e-mysql-v110-pdf`）**12.2s** 入库（`chunk_count=27`, `max_chunk_chars=837`, `over_1000=0`）；切片搜索 `q=舱门风险` 命中 `2` 条、`q=doc-e2e-mysql-v110-pdf/v1/1` 命中 `11` 条、`q=.../v1/999999` 返回 `0`；SSE FAQ 问答 **`363.0ms`**（`faq_answered`）；SSE PDF 问答 **`9340.8ms`**（`supported`, `sources=2`, 原文 `quote` 338 字） |
| **SOP 主会终审 + 会议纪要** | `meeting_id=mtg-e2e-v110-d62b86e0`（18 规则 / 30 段）：`main_final_review` `succeeded`，**`9.43s` wall / `8.07s` proc**（覆盖 `15/18`）；`minutes_generate` `succeeded`，**`24.24s` wall / `23.67s` proc**（覆盖 `15/18`，6 sections）；`0` 次 `MODEL_INVALID_OUTPUT` |
| **AI 风险解读（冷 + 暖缓存）** | 双人舱门协作（AND, 2 factors）：冷请求 **`2264.1ms` wall / `2252ms` proc**（`points=3, refs=3`）；暖请求 **`10.1ms` wall / `1ms` proc**（**`224.2x` 加速**）；两条均成功写入 MySQL `risk_interpretation_runs` |
| **Console 历史与 SQL JSON 投影** | `/api/history/counts`（`db={sop:1,qa:2,risk:2}`）及 SOP / QA / Risk 列表与详情 `/db:<id>` 全部 `200` 且字段 100% 一致 |
| **容器日志安全与资源巡检** | 全 9 容器：`traceback=0`、`model_invalid_output=0`、`mysql_err=0`、`pw_leak=0`、`root_pw_leak=0`；空闲内存总计 `< 1.5 GiB` |

> 备注：69 上同步将 `releases/24addb8/qa-release-worker.env` 中 `QA_FILE_ORIGIN` 调整为 `http://test-console:18118,http://192.168.16.102:8088` 以匹配主源 Token 隔离顺序；无 PG `LISTEN/NOTIFY` 时 `qa-worker` 与 `mysql` 空载各约 ~10% 单核 CPU，属健康范围（生产如期望更低空载占用可按需调大 `QA_POLL_SECONDS`）。

## 未验证项与回滚方式

### 未验证项
- **内网真实 OceanBase 实例直连实测**：当前全部真库集成测试与 E2E 均基于 MySQL `8.0.39`（已全面对齐 OceanBase 3.x/4.x MySQL 兼容语法、字符集、索引宽度、`READ COMMITTED`、`GET_LOCK` 降级与 `ESCAPE '/'`）；待明日现场连接内网真实 OceanBase 租户（`DB_MODE=external`）实测建表、并发写入与检索吞吐。

### 回滚方式
- **69 测试服回滚至 PostgreSQL**：69 上已备份切换前配置 `{deploy.sh,database.env,console.env}.bak-pg-v101`，且原 PostgreSQL 持久化卷 **`nanhang-sop-v07_data`** 与 **`nanhang-sop-v07_pgvector_data`** 均已完整保留未删除；如需回退，停用当前 MySQL 编排并恢复上述 `.bak-pg-v101` 文件即可秒级切回 `v1.0.1` PG 环境。
- **内网生产部署回滚**：`DB_MODE=embedded` 升级前 `deploy.sh upgrade` 自动执行 `mysqldump` 热备至 `${BACKUP_DIR}`，可执行 `bash deploy.sh restore <backup.sql.gz>` 并将 `APP_VERSION` 切回旧镜像版本；`DB_MODE=external` 由内网 DBA 侧按升级前快照回滚并回退 `APP_VERSION`。
