# v1.2.0 全链路重试治理、MySQL 向量/重排即插即用、标杆长文预设与 QA 倒排索引交接记录（2026-12-08）

## 目标与背景

在 `v1.1.0`（MySQL 8.0 / OceanBase 全面迁移，`3bbf416`）基线上，围绕生产稳定性、MySQL/OceanBase 原生检索效能、未来零代码接入向量/重排模型能力及测试控制台长会议回归体验，完成 **v1.2.0 四大核心工程升级**、**独立深度只读 Code Review 13 项发现全闭环修复**、**真实 MySQL 8.0.39 隔离库集成复验** 及 **`192.168.16.69` 测试环境零大模型调用上线验收**。

> 本轮严格遵循**零真实大模型调用**约束（不触发任何 HiAgent / OpenAI / Dify / Embedding / Rerank 远程推理），且暂不重打内网离线包、不触碰 `prod` / `main` 分支与发布 tag（待后续完成真实模型验收后再统一打包发版）。

## 核心改动清单（`3bbf416..fd2376b`）

### 阶段 1：公共韧性重试底座与配置标准（`bd2f14a`）
- **重试核心**（`src/preflight_ai/platform/retry.py`、`tests/test_retry_core.py`）：新增零额外依赖同步/异步指数退避执行器（`RetryPolicy`、`compute_backoff`、`is_retryable_model_error`、`run_with_retry`、`arun_with_retry`），原生支持 `Retry-After`、抖动、总 `deadline` / `remaining_fn` 截断、`cancel_event` 即时中断及确定性 4xx 零重试。
- **二进制列与依赖**（`src/preflight_ai/platform/db_compat.py`、`pyproject.toml`、`uv.lock`）：新增跨方言 `LONG_BLOB`（MySQL `MEDIUMBLOB` / PG `BYTEA` / SQLite `BLOB`），锁定 `numpy==2.5.5` 支持向量矩阵余弦检索加速。
- **配置与模板**（`src/preflight_ai/platform/config.py`、`config.example.yaml`、`deploy/intranet/config.prod.yaml`、`docs/生产HiAgentDSL/南航航前协作.yaml`）：补齐 `qa_model_retries`、`qa_embedding_retries`、`qa_rerank_retries`、`qa_embedding_ca_file`、`qa_rerank_ca_file`、`risk_interpretation_model_retries`、`risk_interpretation_validation_retries`（默认 `3`）及 `v08_main_final_reruns`（默认 `1`），同步开启 HiAgent 工作流 LLM 节点重试（终审定稿为 `Retries: 1`）。

### 阶段 2：五线并行工程落地（`949d0fb`、`3fab602`、`24b5842`、`e892c03`、`bdc1511`）
1. **模型网关与 SOP / 纪要 / 风险解读全链路重试治理（`949d0fb`）**：
   - `hiagent_model.py` / `sop_v07_model.py` / `dify_model.py`：`probe()` / `aprobe()` 补齐最多 3 次指数退避重试（`invoke` 探测走 `allow_retry=False` 严防乘法放大）。
   - `sop_v07_runtime.py` / `v07_review.py` / `v08_final_evidence.py` / `v07_queue.py`：`TaskRuntime.call` 补齐 `ExecutionError(code='MODEL_REQUEST_REJECTED', retryable=True)` 退避重试；SOP 单要点格式/证据修复与终审 `_recheck_point` 升级至最多 3 次带反馈指数退避；`v07_queue._rerun` 开放 `main_final_review` 任务级重跑并复用已落盘 `sop_v07_artifacts`。
   - `meeting_minutes/v07.py` / `risk_interpretation/service.py`：纪要 `_route_window` / `_draft_window` 统一升级至最多 3 次带反馈退避重试；风险解读 `_invoke_model` 补齐瞬时传输重试（默认 3 次）并将反幻觉校验修复默认提升至 3 次且受 `deadline` 守卫。
2. **QA 持久化关系倒排索引 `qa_index_postings` 与 `embedding_blob` 紧凑 float32 存储（`3fab602`）**：
   - `qa_index_store.py`：新增 `qa_index_postings` 表（联合主键 `(term, document_id, version, position)` + `ix_qa_index_postings_doc_ver`，索引键宽 `776B << 3072B`）、`qa_index_versions.postings_ready` 标记与 `qa_index_chunks.embedding_blob`（MySQL `MEDIUMBLOB`）；入库事务同步写入倒排并预热 L1 内存 `_lex_cache`，冷重启自动走 L2 B-Tree 前缀索引粗排 + 主键批量回表精排（消除全表拉取与 `LIKE '%...%'` 扫描）；覆盖与失败版本零孤儿清理；向量写入紧凑小端 `float32` 字节流并保持旧 JSON 列双轨向后兼容。
3. **QA 问答韧性重试、自定义 CA 与空闲自动后台向量补算（`24b5842`）**：
   - `qa_worker.py` / `qa/turns.py` / `qa/knowledge.py` / `qa_rerank.py` / `qa_provider.py`：`_model_adapter` 专注传输/工作流瞬时错退避（不盲重试 `MODEL_INVALID_OUTPUT`，防与上层 3×3 乘法放大）；`Turns._call` 支持 `MODEL_INVALID_OUTPUT`/`ValidationError` 最多 3 次退避重试；`Turns._answer` 遇 `SOURCE_VALIDATION_FAILED` 支持最多 2 次带反馈自愈重生成；`OpenAIEmbeddings` / `Reranker` 支持内网自定义 CA（回退 `qa_provider_ca_file`）与 3 次指数退避（确定性 4xx 立即降级不盲试）；`QaProvider.file` 支持总超时预算内瞬时闪断短重试；新增 `Knowledge.backfill_one_embedding()` 配合 `qa_worker.serve()` 低优先级后台单线程 CAS 自动补算历史文档向量并带 300s 失败冷却。
4. **Test Console 标杆长会议预设动态热加载（`e892c03`）**：
   - `tools/test_console/presets.py` / `server.py`：新增 `load_sop_presets()` 三级优先级加载（`CONSOLE_SOP_PRESETS_FILE` → `CONSOLE_HISTORY_DIR` 置顶 SOP 标杆归档 → 内置 3 场 60+ 段 100% 脱敏长文合成预设兜底），严格遵守合规红线不将任何真实航班转写文本提交进 Git。
5. **内网部署编排与运维文档透传补齐（`bdc1511`）**：
   - `deploy/intranet/{docker-compose.yaml,.env.example,pack_offline.sh}`、`docs/deployment/intranet-production-deploy.md`：透传全部 20 项 v1.2.0 Embedding / Rerank / 重试 / 32K 上下文预算 / 预设环境变量，并补齐零代码接入内网向量与重排模型运维指南。

### 阶段 3：五路合流与真实 MySQL 8.0.39 集成测试发现修复（`a9058ff`）
- **真库 Bug 根因修复**：SQLAlchemy 2.0 `JSON` 列默认 `none_as_null=False`，导致 MySQL 8.0.39 写入 `embedding=None` 时实际落盘为非空 JSON 字面量 `'null'`（SQL `embedding IS NULL` 为 `0`）。源头修改 `qa_index_chunks.embedding` 为 `JSON(none_as_null=True)` 并在 `set_embeddings()` 显式绑定 `type_=chunks.c.embedding.type`。
- **真实 MySQL 8.0.39 集成套件扩充**（`tests/test_mysql_compat.py`）：新增 `test_mysql_qa_postings_full_lifecycle_and_legacy_backfill` 与 `test_mysql_embedding_blob_numpy_dual_read_and_knowledge_backfill`，覆盖 `qa_index_postings` 全生命周期、冷启 L1/L2 一致性、条款号排序、零孤儿清理、老库回填、`MEDIUMBLOB` 读写、旧 JSON 双轨兼容及 `Knowledge.backfill_one_embedding()` 真库 CAS 补算。

### 阶段 4：独立深度只读 Code Review 全部 13 项发现闭环修复（`fd2376b`）

针对 `3bbf416..a9058ff` 开展独立只读红线复审，共识别 **3 P0 + 5 P1 + 5 P2**，已全部最小根因修复并补齐回归单测：

| 级别 | 编号 | 问题描述 | 根因修复位置与内容 |
|---|---|---|---|
| **P0** | P0-1 | 日志脱敏 `_KV_SECRET_RE` 遗漏带前缀密钥名（`QA_EMBEDDING_API_KEY` / `QA_RERANK_API_KEY` / `HIAGENT_API_KEY`） | `logging_setup.py`：改用 `(?<![a-z0-9_-])` 放宽前缀密钥键名并精准排除 `cost_token` / `*_tokens` / `qa_share_token` / `has_*` |
| **P0** | P0-2 | `deploy.sh restart` 调 `dc restart app` 不重读 `.env`，导致修改 `.env` 后配置不生效 | `deploy/intranet/deploy.sh`：`restart` 改为 `dc up -d --no-deps --force-recreate app && wait_healthy 120`（不动 mysql） |
| **P0** | P0-3 | Compose `QA_EMBEDDING_DIMENSIONS:`（YAML null）直跑时忽略 `.env`；其余 10 项可选数值 env 置空触发 Pydantic 崩溃 | `config.py`：新增 `_BlankNumericFilteringSource` 统一过滤数值 env/dotenv 空白串回退 `config.yaml`/默认值；`docker-compose.yaml` 全部统一为 `${VAR:-}` |
| **P1** | P1-1 | `MODEL_CONFIGURATION_CHANGED` 漏出 `retry.py` 不可重试集合，QA Dify 后端错误重试 3 次 | `retry.py`：将该码纳入 `_NON_RETRYABLE_EXECUTION_CODES` 源头单点收口 |
| **P1** | P1-2 | `Reranker.__call__` 与 `_embeddings._once()` 未按 QA Turn `remaining_seconds()` 夹紧单次请求超时 | `qa_rerank.py` / `qa_worker.py`：接入 `remaining_seconds()` 检查，耗尽即退出，单次请求超时夹紧至 `min(base_timeout, left)` |
| **P1** | P1-3 | `ensure_schema()` 将存量全库 `qa_index_postings` 回填置于 `schema_lock`（30s 超时）与单一大事务内 | `qa_index_store.py`：将存量回填移出 `schema_lock`，改为逐版本独立事务 + `FOR UPDATE` 幂等检查回填 |
| **P1** | P1-4 | HiAgent YAML 节点 `Retries: 2` 叠加算法侧重试放大倍数偏高 | `docs/生产HiAgentDSL/南航航前协作.yaml` & 运维手册：节点 `Retries` 收敛为 `1` |
| **P1** | P1-5 | `presets.py` `supplement_segments` `seq` 接续主会（非从 1 起）、跳号保留缺口及空 `flight_no` 导致直调 SOP API 409/422 | `tools/test_console/presets.py`：`_normalize_segments` 强制连续赋 `seq`；`supplement_segments` 统一 `start_seq=1` + `supp-` 独立唯一前缀；`_normalize_meeting_info` 补齐 `flight_no`/`flight_date` 兜底并补 `SopService.ingest()` 契约单测 |
| **P2** | P2-1 | `v07_review.py` `quota` 在 `split()` 并发线程间无锁共享 | `v07_review.py`：为 `quota` 挂载 `threading.Lock()` 保护计数与 `reserve` |
| **P2** | P2-2 | `qa_index_postings.term` 在 MySQL 未显式指定 `utf8mb4_bin` 排序规则 | `qa_index_store.py`：`term` 列在 MySQL 方言显式使用 `MYSQL_VARCHAR(64, collation='utf8mb4_bin')` |
| **P2** | P2-3 | `_lex_cache` 预热与 `_public_row` 按引用暴露可变对象；`set_embeddings` 缓存在事务内提前失效 | `qa_index_store.py`：深拷贝 `locator`/`body`，并将 `finish()` 与 `set_embeddings()` 缓存失效移至事务提交退出后 |
| **P2** | P2-4 | `qa_worker` 后台向量补算大文档期间未在批次间响应 `stop` 事件 | `knowledge.py` / `qa_worker.py`：透传 `stop` 并在批次间提前优雅中断、取消排队 future 且不入冷却表 |
| **P2** | P2-5 | Compose 数值 `${VAR:-default}` 覆盖运维对 `config.prod.yaml` 的修改 | `deploy/intranet/docker-compose.yaml`：统一改用 `${VAR:-}` 配合空串过滤回退 `config.prod.yaml` |

## 自动化验证证据（0 真实大模型调用）

- **全量 Python 离线回归**（`fd2376b`，`pytest tests/ -q`）：**`1369 passed, 36 skipped, 0 failed`**（184.22s；36 skipped 为本地无 PG/MySQL 实例时跳过的专测）
- **测试控制台前端单测**（`node --test tools/test_console/web_test.mjs`）：**`20 passed, 0 failed`**
- **脚本与编排静态门禁**：`deploy/intranet/{deploy.sh,pack_offline.sh}` Git 权限 `100755`、纯 LF（`CR=0`）、`bash -n` exit `0`；`docker compose --env-file deploy/intranet/.env.example -f deploy/intranet/docker-compose.yaml config -q` exit `0`（验证 `QA_EMBEDDING_DIMENSIONS=1024` 可直接透传、未配置项渲染为空串不覆盖 `config.prod.yaml`）
- **真实 MySQL 8.0.39 隔离库集成复验（覆盖 P1-3 出锁回填 + P2-2 `utf8mb4_bin`）**：
  - 环境：`192.168.16.69` `nanhang-sop-v07-mysql-1`（MySQL `8.0.39`）临时隔离库 `preflight_it_v120_fix`（独立临时账号 `it_v120_fix` 仅授权该库，全程零触碰现网 `preflight` 库；驱动 `pymysql==2.2.8`、`cryptography==46.0.7`、`numpy==2.5.5`）。
  - 执行：`pytest tests/test_mysql_compat.py tests/test_qa_postings_and_vectors.py -v` → **`20 passed in 120.96s, 0 failed`**。
  - DDL 与排序规则实测：`SHOW CREATE TABLE qa_index_postings` 确认 `` `term` varchar(64) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin NOT NULL ``（表默认 `utf8mb4_unicode_ci`、复合主键 `(`term`,`document_id`,`version`,`position`)`、辅助索引 `ix_qa_index_postings_doc_ver`）；实插 `'Cafe'` / `'cafe'` / `'café'` 返回 3 条独立行无碰撞；`test_mysql_qa_postings_full_lifecycle_and_legacy_backfill` 验证出锁逐版本事务幂等回填 100% 通过。
  - 清理核验：已执行 `DROP DATABASE IF EXISTS preflight_it_v120_fix` 与 `DROP USER IF EXISTS 'it_v120_fix'@'%'`，`SHOW DATABASES` 仅余系统库与现网 `preflight`。

## `192.168.16.69` 测试环境上线与零真实大模型调用验收

69 测试环境（`/data/caoke/nanhang-preflight-ai` `test` 分支、发布目录 `/data/caoke/.nanhang-sop-v07/releases/fb8b82c`，保留原 MySQL 数据卷 `nanhang-sop-v07_mysql_data`、原 PG 回滚卷 `nanhang-sop-v07_data`/`nanhang-sop-v07_pgvector_data` 与全部 `env` 凭证，其中 `qa-release-worker.env` 保持 `QA_FILE_ORIGIN=http://test-console:18118,http://192.168.16.102:8088`）已平滑滚动升级至镜像 **`nanhang-sop-primary:fb8b82c`**（ID `5dc2e08da407`，含 `numpy==2.5.5` / `pymysql==1.2.4` / `cryptography==46.0.7`），并完成全项**零业务大模型调用**验收：

| 验收维度 | 实测结果与精确证据 |
|---|---|
| **MySQL 8.0.39 自动迁移与存量倒排回填** | `migrate` / `qa-migrate` 均 **`Exited (0)`**；`preflight` 总表数 `20 → 21`；`SHOW CREATE TABLE qa_index_postings` 确认 `` `term` varchar(64) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin NOT NULL `` + 联合主键 + `ix_qa_index_postings_doc_ver`；`SHOW COLUMNS FROM qa_index_chunks LIKE 'embedding_blob'` 确认 `Type=mediumblob`；存量 PDF **`doc-e2e-mysql-v110-pdf`**（`v1`, `completed`, `chunk_count=27`）自动完成出锁回填 **`postings_ready=1`**、**`postings_cnt=5035`**（原历史 `failed` 版本 `doc-e2e-mysql-v110` 精准跳过保持 `0`） |
| **容器健康、`numpy` 与探活** | `api` / `test-console` / `mysql` / `ingress` / `hiagent-mock` 全 `Up (healthy)`，`worker` / `qa-worker` / `sender` 全 `Up`；容器内 `api` / `qa-worker` / `test-console` `numpy.__version__` 均为 **`2.5.5`**；`127.0.0.1:18118/healthz`、`127.0.0.1:18118/`、`https://192.168.16.69:18117/healthz` 及容器内 `api:8080/healthz` 全部 **`HTTP 200`** |
| **日志卫生与零业务推理核验** | 全 9 个 `nanhang-sop-v07-*` 容器日志巡检：**`traceback=0`、`mysql_err=0`、`secret_leaks=0`**；全程零业务大模型/Embedding/Rerank 调用（注：`worker-1` 启动自带能力探活 `probe()` 触发 1 次 `hiagent-mock` 握手并经重试机制返回 `200 OK`） |
| **测试控制台标杆长文预设热加载（`/api/sop/presets`）** | `HTTP 200`，返回 **3 场置顶标杆长会议**（`source="pinned_benchmark"`，仅核对元数据）：<br>• `preset-pinned-arch-benchmark-01-0919-23`：`CZ3105`（`2026-09-19`），主会 `82` 段 / `4983` 字（`seq=1..82` 严格连续），补录 `10` 段 / `409` 字（`seq=1..10` 严格连续），`segment_id` 冲突 `0`<br>• `preset-pinned-arch-benchmark-02-0919-15`：`CZ3101`（`2026-09-19`），主会 `72` 段 / `7828` 字（`seq=1..72` 严格连续），补录 `9` 段 / `403` 字（`seq=1..9` 严格连续），`segment_id` 冲突 `0`<br>• `preset-pinned-arch-benchmark-03-0919-33`：`CZ3537`（`2026-09-19`），主会 `67` 段 / `4437` 字（`seq=1..67` 严格连续），补录 `13` 段 / `615` 字（`seq=1..13` 严格连续），`segment_id` 冲突 `0` |
| **存量知识库与历史记录无损** | `GET /api/qa/library/documents` `200`（`doc-e2e-mysql-v110-pdf` `v1`/`completed`/`enabled=true`/`27` 片完好）；`GET /api/qa/library/faqs` `200`（`3/3 enabled`）；`GET /api/history/counts` `200`（`sop=4, qa=5, risk=6, archived={sop:3,qa:3,risk:4}, db={sop:1,qa:2,risk:2}, db_connected=true`） |

> 备注：旧版 `/data/caoke/.nanhang-sop-v07/deploy.sh` 已备份为 `deploy.sh.bak-24addb8`，`releases/24addb8` 与原 PG 卷均完整保留，支持秒级回退。

## 未验证项与后续行动

### 未验证项
1. **真实大模型推理端到端回归**：按本轮要求全程 **0 真实大模型调用**，SOP / 纪要 / QA / 风险解读的新增重试策略与 3 场标杆长会议实际推理耗时、覆盖率及 HiAgent 平台 `Retries: 1` 行为待后续用户按需发起真模型实测。
2. **内网真实 Embedding / Rerank 模型实测**：当前所有向量 `MEDIUMBLOB`、Rerank 退避与空闲后台补算均经 Mock 与真实 MySQL 8.0.39 实库集成验证，待内网提供真实向量/重排地址后在 `.env` 配置并执行 `bash deploy.sh --no-mkdir restart` 实测。
3. **内网真实 OceanBase 实例直连实测**：延续 `v1.1.0` 待办，待现场以 `DB_MODE=external` 直连 OceanBase 租户验收。
4. **内网离线发布包与 `prod` / `main` 晋级**：本轮暂不重打离线包、不打 release tag、不合并 `prod` / `main`，待真模型测试确认后统一打包发布。
