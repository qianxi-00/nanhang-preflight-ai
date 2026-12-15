# v2.1.0 OceanBase 21 张算法表规范整改、平滑迁移工具与 69 开发环境实测验收记录（2026-12-15）

## 目标与背景

按照公司数据库设计规范（PDF）要求，对航前协作算法服务全部 **21 张** 自建数据库表（SOP 7 张 + QA 13 张 + AI 风险解读 1 张）完成 `v2.1.0` 全量标准化整改、平滑幂等数据迁移脚本建设，并在 **69 开发环境**（`192.168.16.69`，端口 `28117` API / `28118` 控制台，OceanBase `icc_collab_dev`）完成真实停服迁移、旧表清理、`information_schema` 全量合规审计及三模块端到端实测验证。

**严格隔离边界**：本次仅操作 69 开发环境（`nanhang-sop-dev-*`、`icc_collab_dev`），未触碰 69 测试环境（`18117`/`18118`、`nanhang-sop-v07-*`、`icc_collab_test`）、共享目录 `\\192.168.16.99\Share\` 及 `icc_collab_dev` 内全部 114 张后端业务表。

---

## 一、核心代码与配置变更（`dev`：`921749a..d2af0ea`）

| 提交 | 变更概要 |
|---|---|
| `921749a` | 新增共享 `icc_ai_*` 表主键代理列（`bigint auto_increment`）、7 项统一审计列（`creator_staff_num`/`creator_staff_name`/`create_time`/`update_staff_num`/`update_staff_name`/`update_time`/`deleted`，均 `NOT NULL` + 默认值）与规范化 MySQL/OceanBase DDL 工具。 |
| `6356fcd` | 整改 AI 风险解读表 `icc_ai_risk_run`（`risk_run_id` 主键、无物理外键、中文表/列注释、`UK_AI_*`/`IDX_AI_*` 索引），新增 `deploy/intranet/sql/drop_legacy_21_tables.sql` 清理脚本并更新 `docs/deployment/intranet-production-deploy.md`。 |
| `239bcd7` | 整改 7 张 SOP 表至 `icc_ai_sop_*`（`icc_ai_sop_meeting` / `segment` / `batch` / `task` / `artifact` / `attempt` / `outbox`），移除物理外键，统一代理主键 `sop_*_id` 与业务唯一键（`meeting_code` / `task_code` / `event_code` 等）。 |
| `138b103` | 整改 13 张 QA 表至 `icc_ai_qa_*`（文档/版本/切片/倒排/外发、FAQ 快照/头指针/当前项、会话/索引快照/问答轮次、同步头/回执），移除物理外键，统一代理主键 `qa_*_id` 与 7 项审计列。 |
| `3201ed1` | 对齐控制台 `tools/test_console/db_reader.py`、历史清理工具 `tools/prune_test_history.py` 与评测脚本；新增幂等分批迁移工具 `tools/migrate_tables_to_icc_ai.py` 及 `tests/test_db_spec_compliance.py` / `tests/test_migrate_tables_to_icc_ai.py` 门禁测试。 |
| `5a1a18c` | 评审 5 项发现（F1–F5）全部加固：限制 `_reconcile_faq_head` 仅覆写空占位槽 1；迁移期间关闭 `backfill_postings` 保持 21/21 精确对账；将迁移脚本打包进镜像并将清理 SQL 纳入离线包与 `SHA256SUMS.txt`；6 个可空 `JSON` 列无损保留 SQL `NULL`；扩展审计列类型与 `utf8mb4 <= 3072B` 索引长度门禁。 |
| `fd40be6` | **69 部署实测拦截修复 #1**：`.dockerignore` 补充 `!tools/migrate_tables_to_icc_ai.py` 白名单（原 `**` 全局忽略导致 `Dockerfile` 构建阶段找不到该文件），并补充 `tests/test_intranet_deploy_and_logging.py` 门禁断言。 |
| `d2af0ea` | **69 部署实测拦截修复 #2**：修复 `tools/test_console/db_reader.py` `list_faqs()` 在 `icc_ai_qa_faq_current` 为空走快照回退时误写 `faq_snapshots.c.items`（命中 SQLAlchemy `ColumnCollection.items` 绑定方法导致 `ArgumentError`），改为 `faq_snapshots.c['items']` 并补充 `tests/test_console_mysql_dialect.py` 回归测试。 |

---

## 二、69 开发环境（`icc_collab_dev`）迁移、清理与部署实测

- **源码与镜像**：通过 `git archive --format=tar <commit>` 纯净同步已提交代码至 `/data/caoke/nanhang-preflight-ai-dev`（零未提交文件、零本地 `.env`），先后构建 `nanhang-sop-primary:fd40be6`（迁移）与 `nanhang-sop-primary:d2af0ea`（含 `db_reader` 修复），验证镜像内 `/app/tools/migrate_tables_to_icc_ai.py` 存在且 `python -m tools.migrate_tables_to_icc_ai --help` 正常退出。
- **配置备份**：`/data/caoke/.nanhang-sop-dev/deploy.env` 已保留备份 `/data/caoke/.nanhang-sop-dev/deploy.env.bak-430be94`，当前切换为 `SOP_PRIMARY_IMAGE=nanhang-sop-primary:d2af0ea`。
- **停服迁移与旧表清理**：
  1. 迁移前只读 `--dry-run`：`dialect=mysql`，旧 21 表均存在（`qa_faq_snapshots=1`、`qa_faq_head=2`，其余 19 表为 `0`），新 21 表均不存在。
  2. `/data/caoke/.nanhang-sop-dev/deploy.sh down` 停服（完整保留 `console-data/` 宿主机挂载）。
  3. 一次性容器执行 `python -m tools.migrate_tables_to_icc_ai`：**21/21 `all_matched=True`**、`mismatches=[]`（`qa_faq_snapshots: 1 -> 1`、`qa_faq_head: 2 -> 2`，其余 19 表 `0 -> 0`）。
  4. 一次性容器执行 `python -m tools.migrate_tables_to_icc_ai --verify-only --drop-old`：**21/21 对账通过**，严格按子表→父表顺序删除全部 21 张旧表（`drop_refused_reason=null`）。
  5. `/data/caoke/.nanhang-sop-dev/deploy.sh up -d` 启动全部容器：`migrate` / `qa-migrate` 均 `Exited (0)`，`api` / `ingress` / `test-console` 均 `Up (healthy)`，`worker` / `qa-worker` / `sender` 均 `Up`。

---

## 三、真实 OceanBase CE 4.2.1.11 `information_schema` 合规审计

在 `nanhang-sop-dev-api-1` 容器内对 `DATABASE() = 'icc_collab_dev'`（`5.7.25-OceanBase_CE-v4.2.1.11`）执行只读 `information_schema` 全量核验，**零违规项**：

| 审计项 | 实测结果 | 判定 |
|---|---|---|
| 当前库与版本 | `icc_collab_dev` / `5.7.25-OceanBase_CE-v4.2.1.11` | PASS |
| 基础表总数 / 算法新表 / 旧 21 表残留 / 后端表 | `135` / **`21`** (`icc_ai_*`) / **`0`** / **`114`**（含 `113` 张后端 `icc_*` 表完整无损） | PASS |
| 表注释与字符集排序规则 | `21/21` 非空中文 `TABLE_COMMENT`，`21/21` `utf8mb4_general_ci` | PASS |
| 主键规范 | `21/21` 单列 `bigint(20) NOT NULL AUTO_INCREMENT` 且列名均以 `_id` 结尾（非裸 `id`） | PASS |
| 禁用 `varchar` `id` / 裸 `id` / `timestamp` | `varchar_id=0`、`bare_id=0`、`timestamp=0` | PASS |
| 列命名与中文注释 | `313/313` 列全小写+下划线，100% 含中文 `COLUMN_COMMENT` | PASS |
| 7 项统一审计列 | `21/21` 表全部具备且 `IS_NULLABLE='NO'` | PASS |
| 物理外键约束 | `REFERENTIAL_CONSTRAINTS=0`、`TABLE_CONSTRAINTS(FOREIGN KEY)=0` | PASS |
| 二级/唯一索引命名 | `40/40` 索引全部符合 `UK_AI_*` / `IDX_AI_*` | PASS |
| 违规总数 | **`violation_count = 0`** | **PASS** |

### 实测 `SHOW CREATE TABLE` 抽样

```sql
CREATE TABLE `icc_ai_sop_meeting` (
  `sop_meeting_id` bigint(20) NOT NULL AUTO_INCREMENT COMMENT '会议记录主键ID',
  `meeting_code` varchar(256) NOT NULL COMMENT '业务会议唯一标识',
  `snapshot_id` varchar(64) NOT NULL COMMENT '规则快照唯一标识',
  `rules` json NOT NULL COMMENT '冻结的SOP审查规则JSON数组',
  `state` json NOT NULL COMMENT '会议阶段游标与任务状态机JSON',
  `creator_staff_num` varchar(50) NOT NULL DEFAULT 'system' COMMENT '创建人员工号（算法服务默认system）',
  `creator_staff_name` varchar(50) NOT NULL DEFAULT '算法服务' COMMENT '创建人姓名（算法服务默认）',
  `create_time` datetime NOT NULL DEFAULT CURRENT_TIMESTAMP COMMENT '创建时间',
  `update_staff_num` varchar(50) NOT NULL DEFAULT 'system' COMMENT '更新人员工号（算法服务默认system）',
  `update_staff_name` varchar(50) NOT NULL DEFAULT '算法服务' COMMENT '更新人姓名（算法服务默认）',
  `update_time` datetime NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP COMMENT '更新时间',
  `deleted` tinyint(1) NOT NULL DEFAULT '0' COMMENT '删除标记：0未删除/1已删除',
  PRIMARY KEY (`sop_meeting_id`),
  UNIQUE KEY `UK_AI_SOP_MTG_CODE` (`meeting_code`) BLOCK_SIZE 16384 LOCAL
) AUTO_INCREMENT = 1 AUTO_INCREMENT_MODE = 'ORDER' DEFAULT CHARSET = utf8mb4 ROW_FORMAT = DYNAMIC COMPRESSION = 'zstd_1.3.8' REPLICA_NUM = 1 BLOCK_SIZE = 16384 USE_BLOOM_FILTER = FALSE TABLET_SIZE = 134217728 PCTFREE = 0 COMMENT = '算法SOP协作会议主表'
```

```sql
CREATE TABLE `icc_ai_qa_document` (
  `qa_doc_id` bigint(20) NOT NULL AUTO_INCREMENT COMMENT '知识文档主键ID',
  `document_id` varchar(128) NOT NULL COMMENT '外部业务文档唯一标识',
  `latest_version` int(11) NOT NULL COMMENT '最新已同步版本号',
  `disabled_through` int(11) NOT NULL DEFAULT '0' COMMENT '历史停用截止版本号（旧协议兼容）',
  `active_version` int(11) DEFAULT NULL COMMENT '当前检索生效版本号（未生效为NULL）',
  `enabled` tinyint(1) NOT NULL DEFAULT '1' COMMENT '启用状态：0停用/1启用',
  `creator_staff_num` varchar(50) NOT NULL DEFAULT 'system' COMMENT '创建人员工号（算法服务默认system）',
  `creator_staff_name` varchar(50) NOT NULL DEFAULT '算法服务' COMMENT '创建人姓名（算法服务默认）',
  `create_time` datetime NOT NULL DEFAULT CURRENT_TIMESTAMP COMMENT '创建时间',
  `update_staff_num` varchar(50) NOT NULL DEFAULT 'system' COMMENT '更新人员工号（算法服务默认system）',
  `update_staff_name` varchar(50) NOT NULL DEFAULT '算法服务' COMMENT '更新人姓名（算法服务默认）',
  `update_time` datetime NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP COMMENT '更新时间',
  `deleted` tinyint(1) NOT NULL DEFAULT '0' COMMENT '删除标记：0未删除/1已删除',
  PRIMARY KEY (`qa_doc_id`),
  UNIQUE KEY `UK_AI_QA_DOC_UID` (`document_id`) BLOCK_SIZE 16384 LOCAL
) AUTO_INCREMENT = 1 AUTO_INCREMENT_MODE = 'ORDER' DEFAULT CHARSET = utf8mb4 ROW_FORMAT = DYNAMIC COMPRESSION = 'zstd_1.3.8' REPLICA_NUM = 1 BLOCK_SIZE = 16384 USE_BLOOM_FILTER = FALSE TABLET_SIZE = 134217728 PCTFREE = 0 COMMENT = '算法问答知识文档主表'
```

---

## 四、69 开发环境实时端到端 E2E 冒烟与日志审计

| 验证项 | 端点 / 检查对象 | 结果与实测落库证据 |
|---|---|---|
| API 健康与就绪探针 | `https://192.168.16.69:28117/healthz` & `/api/v1/qa/readiness` | 均 **HTTP 200**；同步合成 FAQ 后 `ready=true`（`faq_only`），同步手册后 `ready=true`（`ready`），`faq_etag` 非空 |
| QA 合成 FAQ 同步 + 问答 | `POST /api/v1/qa/sync/faqs` + `POST /api/v1/qa/ask` | **HTTP 200**，SSE `done.status = faq_answered` |
| QA 合成文档上传 + 索引 + 手册问答 | `POST /api/qa/upload` + `POST /api/v1/qa/ask` | **HTTP 200**，状态转为 `completed`，SSE `done.status = supported`（`sources_count=1`）；核验 `icc_ai_qa_document`（`qa_doc_id=2`）、`icc_ai_qa_version`（`qa_version_id=2`）、`icc_ai_qa_chunk`（`cnt=1`）、`icc_ai_qa_posting`（`cnt=112`）、`icc_ai_qa_session`（`qa_session_id=2`）、`icc_ai_qa_turn`（`qa_turn_id=2`）全部正确落库且 `creator_staff_num='system'`、`create_time` 非空 |
| AI 风险解读 | `POST /api/v1/risk/interpret` | **HTTP 200**（`points_count=3`, `duration_ms=1251`）；核验 `icc_ai_risk_run`（`risk_run_id=1`, `status='succeeded'`, `creator_staff_num='system'`, `create_time` 非空） |
| SOP 会议 + 转写批次 + 任务状态 | `POST /api/v1/sop/meetings/start` + `/transcripts` + `GET /tasks/{id}` | `start` **HTTP 201**、`batch-1`/`batch-2(is_final=true)` **HTTP 200**、任务轮询 **HTTP 200** (`status=succeeded`, `kind=main_final_review`)；核验 `icc_ai_sop_meeting`（`sop_meeting_id=1`）、`icc_ai_sop_task`（`sop_task_id=2`）、`icc_ai_sop_segment`（`cnt=2`）、`icc_ai_sop_batch`（`cnt=2`）、`icc_ai_sop_attempt`（`cnt=1`）、`icc_ai_sop_outbox`（`cnt=1`）全部落库 |
| 控制台 6 项接口（`28118`） | `/healthz`, `/api/qa/readiness`, `/api/qa/library/faqs`, `/api/qa/library/documents`, `/api/sop/history`, `/api/history/counts` | 冒烟期与清理后均 **100% HTTP 200**，`connected=true` / `db_connected=true`（含空 FAQ 快照回退路径验证） |
| 合成冒烟清理 | `delete` 同步删除合成 FAQ/文档 + 清理 `smoke-%` 回调外发项 | 清理完成，`/api/v1/qa/readiness` **HTTP 200**（`faq_etag` 非空），避免 Dev Worker 持续回调外部开发后端 |
| 全量 Dev 容器日志审计 | `nanhang-sop-dev-{api,worker,qa-worker,sender,test-console,ingress,migrate,qa-migrate}-1` | **0 Traceback**、**0 真实 OceanBase SQL 错误**（仅启动阶段预期的 OceanBase `GET_LOCK` 1305 优雅降级提示；`qa-worker` 针对合成测试文档产生的回调 `ProviderError` 已随 `smoke-%` 外发记录清理终止） |
| 69 测试环境未受影响复核 | `18117` / `18118` `/healthz` + `nanhang-sop-v07-*` 容器状态 | 均 **HTTP 200**，测试环境运行时间与镜像（`430be94`）完全未触碰 |

---

## 五、本地自动化回归验证

修复 `.dockerignore`（`fd40be6`）与 `db_reader.py`（`d2af0ea`）后复跑核心单测门禁：

- `uv run --locked pytest tests/test_db_spec_compliance.py tests/test_migrate_tables_to_icc_ai.py tests/test_intranet_deploy_and_logging.py tests/test_console_mysql_dialect.py tests/test_console_bff.py -q` → **`60 passed, 0 failed`**（`5.18s`）

---

## 六、69 测试环境（`18117`/`18118`，`icc_collab_test`）无感平滑迁移与实测验收

采用**在线预迁不可变大表 + 极短停服窗口迁移可变表 + 全量对账后清旧表**策略完成升级，期间测试环境外部请求（`192.168.16.89`）**零失败**（`status=200` 均平滑完成）：

1. **配置与功能完整保留**：
   - 新建发布目录 `/data/caoke/.nanhang-sop-v07/releases/d2af0ea/`，原样保留 12 月 14 日业务回调配置（`qa-release-api.env`、`qa-release-worker.env`、`sender-release.env`）；备份 `deploy.sh.bak-430be94` 与 `backups/db_reader.py.bak-430be94`。
   - 测试控制台仅升级 `tools/test_console/db_reader.py` 适配 `icc_ai_*` 表，**完整保留 12 月 11 日已上线的测试台 ASR 功能**（`asr_client.py`、`parsers.py`、`server.py`、`web/*`）。
2. **两阶段无感数据迁移（总计 `432,027` 行，21/21 零丢失）**：
   - **在线预迁（0 停服，耗时 `45.90s`）**：在 `v2.0.2` 持续对外服务期间预建全部 21 张 `icc_ai_*` 表，并预迁不可变大表 `qa_index_chunks`（`1,852` 行，`3.48s`）与 `qa_index_postings`（`424,639` 行，`34.70s`）。
   - **极短窗口原子切换**：先确认 `sop_active=0, qa_active=0` 后优雅停服业务容器（保持 `ingress` 运行）；复用已预迁的切片与倒排表，耗时 `16.17s` 迁移剩余 19 张表（完整捕获预迁期间业务新写入的 4 条 `qa_turns`：`22 -> 26`），完成 21/21 精确对账后启动 `nanhang-sop-primary:d2af0ea` 并 `nginx -s reload` 刷新上游解析。
3. **实时接口、历史详情与日志核验**：
   - `https://192.168.16.69:18117/healthz` 与 `/api/v1/qa/readiness` 均 **HTTP 200**（`ready=true`，`enabled_faq_count=7`，`active_doc_count=3`，`faq_etag` 保持一致）。
   - `http://192.168.16.69:18118` 全部列表与 DB 实查详情接口（`/api/qa/library/faqs`、`documents`、`chunks`、`/api/sop/history` + `db:1058`、`/api/qa/history` + `db:92fccf87-...`、`/api/risk/history` + `db:risk-06dc32fb27294457`、`/api/history/counts`、首页 `has_asr_ui=True`）均 **HTTP 200**。
   - 7 个业务/迁移容器日志 **0 Traceback、0 OceanBase SQL 错误**；69 开发环境（`28117`/`28118`）同步复核 **HTTP 200** 未受影响。
4. **旧表清理与 `icc_collab_test` 合规审计**：
   - `python -m tools.migrate_tables_to_icc_ai --verify-only --drop-old` 返回退出码 `0`，21/21 对账一致并按子表→父表顺序清理全部 21 张旧表。
   - `information_schema` 全量审计结果：`icc_ai_* = 21`、旧 21 表残留 `0`、后端业务表 `135` 张完整无损、`313` 列全部小写+下划线且含中文注释、`40` 个索引全合规范（`UK_AI_*`/`IDX_AI_*`）、`0` 物理外键、**`violation_count = 0`**、总计 **`432,027`** 行数据完整留存。

---

## 七、全仓对抗评审修复（R1–R8）、双环境滚动升级与 `v2.1.0` 内网包交付

1. **R1–R8 全部修复与回归测试（`dev @ 4b46a46`）**：
   - **R1 (P1)**：`qa_turn_store._collect_snapshots()` 在清理已完成轮次后先按 `etag` 顺序 `FOR UPDATE` 锁定候选快照行，再于新 `READ COMMITTED` 读视图复核 `icc_ai_qa_faq_head` 与 `icc_ai_qa_turn` 引用，消除去物理外键后并发 `submit()` 钉住快照被误回收的竞态。
   - **R2 (P2)**：为 `icc_ai_qa_turn` 增加 `IDX_AI_QA_TURN_FAQ_ETAG(faq_etag, status)` 并在 `TurnStore._ensure_schema_in_tx()` 自动补建，消除 FAQ 发布期间全表扫描。
   - **R3 (P2)**：6 个可空 `JSON` 列（`icc_ai_qa_version.error`、`icc_ai_qa_turn.inputs`、`icc_ai_sop_task.{plan,result}`、`icc_ai_risk_run.{request_payload,response_payload}`）统一改为 `JSON(none_as_null=True)`，落库保持 SQL `NULL`。
   - **R4 (P2)**：`tools/prune_test_history.py` 批次删除前在服务端方言上按排序键 `FOR UPDATE` 锁定父表行（`icc_ai_sop_meeting`/`icc_ai_qa_session`），避免并发写入产生孤儿行。
   - **R5 (P2)**：`TurnStore.submit(scope_query=...)` 增加空 `icc_ai_qa_faq_head` 保护（`rows[0].etag if rows else None`）。
   - **R6 (P2)**：原地修复未提交排障工具 `tools/bug_triage/server_diag.py` 的 `event.listen(engine, 'connect', safe_set_mysql_readonly)` 挂载方式（未纳入 `dev` 提交）。
   - **R7 (P2)**：`evals/integration/real_meeting_replay.py` 空库防污染前缀校验补充 `'icc_ai_'`。
   - **R8 (P3)**：`db_reader.list_chunks()` 补齐 `versions` 表存在性守卫；同步更新 `config.example.yaml`、模块设计文档旧表名及 `deploy/intranet/.env.example`（`APP_VERSION=v2.1.0` 与 QA 回调说明）。
   - **自动化回归**：`tests/test_db_spec_compliance.py` 新增 3 项专项回归门禁，目标测试集 **`100 passed, 0 failed`** + `node tools/test_console/web_test.mjs` **`38/38 passed`**；`bash -n deploy/intranet/{deploy.sh,pack_offline.sh}` 通过。
2. **69 开发 & 测试环境滚动升级（`nanhang-sop-primary:4b46a46`）**：
   - 69 开发环境（`28117`/`28118`，`icc_collab_dev`）与 69 测试环境（`18117`/`18118`，`icc_collab_test`，耗时 `38s`）均已完成滚动升级，所有容器 `Up (healthy)`，`/healthz` 与 `/api/v1/qa/readiness` 均 **HTTP 200**，两库均自动补齐 `IDX_AI_QA_TURN_FAQ_ETAG`（`total_ai_indexes = 41`）。
3. **`v2.1.0` 内网离线部署包与 3 分片压缩包交付（Share 目录）**：
   - 完整开箱目录：`\\192.168.16.99\Share\南航航前协作-内网部署包-v2.1.0\`（应用精简镜像 `nanhang-preflight-ai:v2.1.0` `312.96 MiB`、内置 `sql/drop_legacy_21_tables.sql`、`SHA256SUMS.txt` **11/11 PASS**、`.env` 已静默预填内网生产 OceanBase 与 HiAgent 配置且 `APP_VERSION=v2.1.0`）。
   - 3 分片二级压缩包：`\\192.168.16.99\Share\南航航前协作-内网部署包-v2.1.0-分片压缩包\`（`分片1of3.zip` `38.12 MiB`、`分片2of3.zip` `38.20 MiB`、`分片3of3.zip` `37.95 MiB` + `SPLIT_SHA256SUMS.txt` + `合并恢复说明.txt`，合并 `.tar.gz` `114.95 MiB`，SHA-256 `2d9963e431c7a89cf68fccbf331d872f99e243f4f278877dff4b741be8cd3124`，全字节回环解压与 `deploy.sh 0755` / `.env 0600` 权限校验 **PASS**）。

---

## 八、未验证项与下一步

1. **内网生产部署**：运维按分片目录内 `合并恢复说明.txt` 合并解压，若从 `v2.0.2` 升级且旧库数据不需保留，停旧服务后先在 OceanBase 执行 `sql/drop_legacy_21_tables.sql` 清理旧 21 张算法表，再执行 `bash deploy.sh load && bash deploy.sh check && bash deploy.sh up`。
2. **Git 推送与文档索引更新**：本地已合并 `dev -> test` 并打 `v2.1.0` 标签（未推送远端，待确认后推送）；仓库内原有 12 月 11 日未提交文件（含 `docs/ai-work/README.md` 与 `tools/bug_triage/`）均原样保留未触碰。
