# 全仓缺陷修复、100x 性能重构与 69 真实 HiAgent 标杆实测记录（2026-12-08）

## 一、背景与目标

基于 `192.168.16.69` 实机遥测与 SOP / QA / Risk / Platform / Console 四线全仓深度审计，完成：
1. **全仓 P0/P1 安全、稳定性、并发锁与连接池缺陷闭环修复**；
2. **第一性原理 100x 性能重构**（PG 事件驱动 `LISTEN/NOTIFY`、长连接池 + 原生异步 + HiAgent sync 短链路、SOP KV Prefix Cache / 流式并发终审与投机起草、QA 紧致矩阵 + `tsvector`/GIN 检索 + 短锚点引用、Risk 内容哈希 LRU + Singleflight + 异步审计队列、控制台 SQL 投影下推）；
3. **严格守住全部业务底线与契约**：`docs/生产HiAgentDSL/南航航前协作.yaml` 零改动、`/api/v1/sop/*` / `/api/v1/qa/*` / `/api/v1/risk/interpret` 对外契约零破坏、SOP 独立全量终审与证据锚定零退化、QA 零幻觉底线（`_ground_quote` 严核验 + 对外返回完整 chunk 原文）零妥协；
4. **69 测试环境安全全量部署、数据库零丢失热升级与全部 10 个前端标杆真实 HiAgent 实测验收**。

---

## 二、全仓修复与 100x 性能优化清单

### 1. 共享平台、模型网关与部署（Platform / Gateway / Deploy）
- **`config.py` / `config.example.yaml` / `.env.example`**：修复 `model_backend` / `risk_interpretation_model_backend` 空值回退与 `sop_live_review.thinking=None` 回退；新增 `minutes_route` 能力（默认 `thinking="disabled"`）、HiAgent 短链路参数（`hiagent_prefer_sync_capabilities`、`hiagent_poll_initial_interval_seconds=0.15`、`hiagent_poll_max_interval_seconds=0.5`）及 Risk 缓存/审计配置项。
- **`hiagent_model.py` & `sop_v07_model.py`**：显式长连接池 `httpx.Limits(max_connections=128, max_keepalive_connections=64, keepalive_expiry=30.0)`；统一原生异步接口 `ainvoke`/`aprobe`/`aclose`；去掉建单后 `t=0ms` 必败轮询、轮询上限降至可配 `0.5s`；短能力优先 `/sync_run_app_workflow` 并在 404/405/501/不支持时自动降级并记忆；修复 `close()` 竞态、远端终态跳过多余 `_stop_run()`、`_probe` 路由 singleflight 防惊群与放宽围栏 JSON 提取。
- **`deploy/*` & `Dockerfile`**：`worker`/`sender`/`qa-worker` 增加 `stop_grace_period: 30s`；`sender` 补齐 `depends_on: migrate` 与 `api.env`；`ingress.nginx.conf` 升级 `worker_processes auto; worker_connections 4096;` + Slowloris 超时与 `limit_conn`（保持 69 HTTP `18117` 联调兼容）；`Dockerfile` 纳入 `tools/prune_test_history.py`。

### 2. SOP 审查、会议纪要与任务运行时（SOP / Minutes / Runtime）
- **锁与连接池墙根治**：`Store.fenced()` 下沉为 `sop_v07_tasks` 行级锁（结算用 `fenced_meeting()` 守 `meetings -> tasks` 锁序）；`Store.artifact()` 无锁读 + 深拷贝 LRU（2048）；`FencedSaver` 前置 `assert_lease()` 消除双连接死锁；`ModelSlots` 改进程内 `BoundedSemaphore`（PG 并发占用归零）；幂等部分索引 `ix_sop_v07_task_active_head` / `ix_sop_v08_outbox_unconfirmed`；PG `FOR UPDATE SKIP LOCKED` + `LISTEN/NOTIFY`（`sop_v07_task` / `sop_v08_result`）+ 30s 兜底。
- **Worker / Sender / API 稳定性**：`SIGTERM`/`SIGINT` 优雅退出、心跳与终态提交瞬态重试、`_rerun()` 刷新 `model_binding`、`v08_sender.py` 去硬编码 IP + 跨会议并发投递池（16）、`/healthz` 独立 PG 连接池、新增 `POST /meetings/{meeting_id}/minutes/retry`、消除纪要重复写盘。
- **B1–B4 100x 重构**：`minutes_route` 切 `thinking=disabled` + 优先 sync 并于 `t=0` 与终审并行起跑；请求体 `segments` 前置解锁上游 KV Prefix Cache；保留独立全量终审，全量采用 `sop_review` 快扫 + 逐组流式并发 `sop_final_review` 深度复核分歧/`needs_context`/双边未覆盖项（上下文扩至 `±4` 段）；条款确认即流式并发投机起草对应议题；短段（`<=80` 字）内部省略 `quote` 由代码按 `(phase, seq)` 确定性回填。

### 3. AI 智能问答（QA）
- **消除空载 CPU 与全表扫**：PG `pg_notify` + 单连接 `PgListenHub` 驱动 SSE 与 `qa-worker`（+ 30s 兜底）；`events()` 窄列投影；`qa-worker` 支持可配置多并发索引（PG 默认 2）；新增 `qa_index_snapshots` 表缩减 `qa_turns.inputs` 体积（兼容旧行内联 `scope`）；幂等部分索引与预计算 `chunk_count`/`total_chars`。
- **P0/P1 安全与稳定性**：心跳有界退避重试；`sync_faqs`/`sync_documents` 单原子事务；DOCX `ET.iterparse` + 128 层嵌套深度限制 + ZIP 压缩比防炸弹；PDF 页数上限（2000）+ 线段预检跳过纯文页 `find_tables()`；`disable -> enable` 自动恢复最新 `completed` 版本；`qa_index_outbox` 20 次死信上限；`qa_provider` SSRF/路径穿越防护与 Token 仅发主源；`_ground_quote` 严核验增强与隐式追问改写补全。
- **100x 检索与生成加速**：PG `qa_index_chunks.terms_tsv` + GIN 索引并回填存量，可选检测 `pgvector`；进程内不可变 `(doc_id, version, embedding_id, dims)` 紧致向量矩阵 + 倒排索引 LRU 缓存（含无 `numpy` 纯标准库等价降级）；内部要求 10–25 字精确原文锚点子串、对外仍回填完整 chunk 原文；多轮融合 `faq_match` + `rewritten_query` 及投机并行文档检索。

### 4. AI 风险解读、测试控制台与运维工具（Risk / Console / Tools）
- **AI 风险解读**：审计写入移出信号量临界区改有界异步批量队列（`asyncio.Queue(2000)`）；PG 独立小池 + `ix_risk_runs_rule_created` + 自动留存清理；原生 `await model.ainvoke(...)` + 公平 FIFO 信号量；规范化内容 `SHA-256` LRU 缓存（2048 / 600s）+ `asyncio.Future` Singleflight 同入参合并 + Prompt 前缀重排；`validator.py` 事实数字/舱门座位/条款号/规则话术校验修复。
- **测试控制台 BFF & 前端**：SSRF / Origin CSRF / Session 登出失效 / IP 登录限流 / `/files` 鉴权 / 未鉴权 `/api/config` 脱敏 / `meeting.mjs` XSS 与 `renderInlineSafe` 修复；`db_reader.py` SQL 窗口函数与 JSON 窄列投影下推 + `GET /api/history/counts` + `os.scandir` 摘要缓存。
- **运维脚本与 Mock**：`prune_test_history.py` SQL 分批短事务 + 活跃任务/在途 QA 双重保护；`hiagent_mock_proxy.py` 超时不误重试、保护在途 run、异步落盘与 8MB 请求上限。

---

## 三、二轮独立代码复审闭环清单（2×P0 + 7×P1）

经独立复审与复核，以下 9 项缺陷全部定位并闭环修复、补齐定向回归测试：
1. **[P0] `tools/test_console/db_reader.py` PG 16 兼容**：`phase_final == True` 改 `!= 0`；子查询 `text("... AS col")` 统一改 `literal_column(...).label(...)` 修复 PG 16 下丢列 `KeyError`（补 PG 方言编译测试）。
2. **[P0] `tools/prune_test_history.py` 在途 QA 保护**：`qa_turns` 排队/运行中 `status IS NULL`，计划与批内复核均补 `status.is_(None)` 保护（补回归测试）。
3. **[P1] `src/preflight_ai/platform/risk_store.py`**：`setup()` 幂等执行 `CREATE INDEX IF NOT EXISTS ix_risk_runs_rule_created`。
4. **[P1] `qa_index_store.py` / `turns.py` 依赖降级**：`numpy` 改可选导入并提供 `array('f')` + `math` 纯标准库等价路径（兼容 Python 3.11–3.14）。
5. **[P1] `turns.py` 投机线程池泄漏与超时传递**：`_process` `try/finally` 关闭未消费 `prefetched`，`copy_context().run` 传递 `_deadline`。
6. **[P1] `qa_sync_ledger.py` `PgListenHub.close()` 线程安全**：移除跨线程 `conn.close()`、`notifies(timeout=0.5)`，由归属线程 `finally:` 安全关闭。
7. **[P1] `v07_api.py` 生命周期连接泄漏**：修正 `app.state.owns_store = (store is None)`；主 app lifespan 关闭 `qa_app` listener；`risk_run_store.setup()` 失败时及时 `close()`。
8. **[P1] `v07_worker.py` 长会深审缺口**：`_deep_verify_uncovered` 去掉内联 `__import__`，超单窗长会走 `transcript_windows` + `_combine_scans` 分窗深审。

---

## 四、本地自动化回归门禁结果

| 套件 | 命令 | 结果 |
| --- | --- | --- |
| Python 全量单测 | `pytest tests/ -q` | **`1230 passed, 26 skipped in 111.28s`**（0 failed） |
| 控制台前端单测 | `node --test tools/test_console/web_test.mjs` | **`20 passed, 0 failed in 106.5ms`**（0 failed） |

---

## 五、69 测试环境全量部署与真实 HiAgent 标杆实测（待回填）

> 本节将在 `dev` 推送、69 数据库备份、镜像全量重建（`api`/`worker`/`qa-worker`/`sender`/`test-console`）、数据库热升级验证、全部 10 个前端标杆真实 HiAgent 实测与空载遥测复测完成后回填完整实测证据与前后对比表。
