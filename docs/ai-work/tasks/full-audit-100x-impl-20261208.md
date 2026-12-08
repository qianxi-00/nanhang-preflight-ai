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

## 五、69 测试环境全量部署、上线排查修复与真实 HiAgent 标杆实测

### 1. 安全备份与全量部署
- **PG 变更前备份**：`/data/caoke/.nanhang-sop-v07/backups/preflight-before-100x-20261208.sql.gz`（`6.6M`，`gzip -t` 校验通过）。
- **上线过程暴露并当场闭环修复的 3 处真实生产隐患**：
  1. **`.dockerignore` 白名单缺失**（提交 `d6b1c7f`）：`.dockerignore` 未放行 `tools/prune_test_history.py` 导致 `docker build` 失败 → 补充 `!tools/prune_test_history.py` 修复。
  2. **PG 16 + `pgvector 0.8.2` JSON `'null'` 强转报错与查询优化器求值顺序**（提交 `81aa919`、`fc5527f`）：SQLAlchemy `JSON` 列写入 `None` 在 PG 存为 JSON 字面量 `'null'`（69 存量 3,245 条切片全部 `json_typeof(embedding) = 'null'`、`sql_null = 0`），且 PG `WHERE A AND B` 不保证短路求值 → `qa_index_store.py` 全部 3 处改用 `CASE WHEN embedding IS NOT NULL AND json_typeof(embedding::json) = 'array' THEN json_array_length(embedding::json) ELSE 0 END > 0` 并补单测（`295 passed, 6 skipped`）。
  3. **`v08_sender` 阻塞后续事件导致空载忙等轮询**（提交 `6add1f5`）：`_next_ready_delay()` 未过滤被前序未确认事件阻塞的 `event_seq > 1` 过期行，致 `sender` 空载 17% CPU / PG 63 xact/s → 补充与 `claim()` 一致的 `~exists(earlier ...)` 过滤并提高下限至 `0.5s`（`42 passed`），`sender` CPU 立即降至 **`0.11–0.18%`**、PG 空载降至 **`2.90 xact/s`**。
- **最终上线版本**：`dev` @ `6add1f56aa9f18838fa2ceff440d7686cdfde544`（`nanhang-sop-primary:6add1f5`），`api`、`worker`、`qa-worker`、`sender`、`test-console` 全部统一至 `6add1f5`，`ingress` 平滑升级 `nginx -t` 通过且 HTTP/HTTPS `18117` 双健康（`200 {"status":"ok"}`），69 `sender-release.env` 显式配置 `SOP_RESULT_ALLOW_HTTP_URLS`；全部 6 容器部署至今 `Traceback/Exception/CRITICAL/FATAL` 均为 **`0`**。

### 2. 数据库热升级与存量数据零丢失核验
- **幂等热升级全部生效**：`ix_sop_v07_task_active_head`、`ix_sop_v08_outbox_unconfirmed`、`ix_risk_runs_rule_created`、`qa_index_snapshots`、`qa_index_chunks.terms_tsv`（**3,245 / 3,245 全部回填非空**）+ `ix_qa_index_chunks_terms_tsv_gin`、`ix_qa_turns_active_queue`、`ix_qa_index_versions_active_queue`、`ix_qa_index_outbox_pending`；PG 已装 `pgvector 0.8.2`（`embedding_vec` 列已就绪，因 69 未配 embedding 端点当前 0 条向量，词法检索走进程内不可变倒排 LRU 缓存 + PG GIN）。
- **存量数据零丢失**：17 篇知识文档（3 启用）、3,245 条 chunks、9 条 FAQ、21 场存量 SOP 会议、3 个存量 QA 会话、4 条存量 Risk 记录及控制台 10 份归档标杆（3 SOP + 3 QA + 4 Risk）全部完好无损。

### 3. SOP 审查 + 会议纪要（3 场真实标杆对比）

> 所有记录以 `bench100x-` 前缀留存于 69 库中，可在测试控制台 `http://192.168.16.69:18118` 直接回看；真实经 `hiagent-mock -> https://api.deepseek.com/v1`（`deepseek-flash`）执行。

| 标杆 | Meeting ID | `main_final` | `supplement` | `minutes_route` (mode) | `minutes_generate`（基线 → 新版） | 加速比 | 总 LLM 调用 / Token | 终审覆盖（基线 → 新版） | 13 条规则逐项一致 | 纪要正文与证据 |
| --- | --- | ---: | ---: | --- | --- | ---: | --- | --- | --- | --- |
| `0919-23` | `bench100x-01-0919-23-700965` | `8.29s` | `2.34s` | `6.11s` (`sync`) | `154.3s` → **`62.03s`**（-59.8%） | **2.49x** | `43` / `321,071` | `12/13` → **`12/13`** | **13/13 完全一致**（仅 `sop-base-12` 未覆盖） | 6 主节(10题)+1 补录节(3题)，`66/66` 非空证据 |
| `0919-15` | `bench100x-02-0919-15-700965` | `13.17s` | `2.04s` | `2.97s` (`sync`) | `164.7s` → **`78.42s`**（-52.4%） | **2.10x** | `51` / `420,270` | `11/13` → **`11/13`** | **13/13 完全一致**（仅 `03/04` 未覆盖） | 6 主节(11题)+1 补录节(1题)，`64/64` 非空证据 |
| `0919-33` | `bench100x-03-0919-33-700965` | `3.57s` | `2.13s` | `3.05s` (`sync`) | `162.5s` → **`47.73s`**（-70.6%） | **3.40x** | `53` / `362,347` | `11/13` → **`11/13`** | **13/13 完全一致**（仅 `03/04` 未覆盖） | 6 主节(8题)+2 补录节(4题)，`56/56` 非空证据 |

- **质量结论**：3 场共 **39 / 39 条规则终审结论与基线 100% 逐项一致**，全部 `186/186` 条覆盖证据具备非空原话引用，抽检纪要正文与基线字数/结构完全对齐，零质量退化。

### 4. AI 智能问答（3 个标杆 + 1 轮隐式多轮追问，真实 SSE `/api/v1/qa/ask`）

| 用例 | `request_id` | 状态 | `faq_match` | `document_search` | `answer_generation` | 总耗时 | 引用条数 & `sources[].quote` 字符数 | `uncovered` / 核验结论 |
| --- | --- | --- | ---: | ---: | ---: | ---: | --- | --- |
| QA-01（证件与箱包托运） | `bench100x-qa01-t1-700831` | `supported` | `1531.6ms` | `626.5ms`（首冷建词法缓存） | `2281.2ms` | **`4.70s`** | `3` 条（`[654, 558, 878]` 完整原片） | `[]`，准确无幻觉 |
| QA-02（舱门防控与冲突优先级） | `bench100x-qa02-t1-700831` | `partially_supported` | `1301.9ms` | **`16.7ms`**（温缓存） | `1776.8ms` | **`3.14s`** | `2` 条（`[338, 190]` 完整原片） | 精准指出机型手册与乘务员手册互冲突优先级未明 |
| QA-03（六类核心风险+驻外餐补） | `bench100x-qa03-t1-700831` | `partially_supported` | `1295.2ms` | **`14.4ms`**（温缓存） | `2543.0ms` | **`3.90s`** | `1` 条（`[190]` 完整原片） | 精准列出 `['国际航线客舱机组驻外期间的每日餐补美元标准']` 零编造 |
| QA-02 隐式多轮追问（“那具体处置步骤和交叉检查要求是什么？”） | `bench100x-qa02-t2-700831` | `partially_supported` | `781.3ms`（融合改写） | **`65.9ms`** | `3799.6ms` | **`4.76s`** | `3` 条（`[852, 839, 644]` 完整原片） | 成功消解指代命中《3.3.1.2 舱门双人制》与开关门步骤 |

- **存储瘦身验证**：`qa_index_snapshots` 复用 1 份快照，4 条 `qa_turns` 的 `inputs` 体积全部收敛至 **`82 字节`**（`uses_snapshot_id = t`）。

### 5. AI 风险解读（4 个标杆冷/温/并发突刺 + 异步审计落库）

| 用例 / 场景 | 规则 ID | HTTP | 基线耗时 | 实测耗时（`sync` 直连） | 提速 | 宣讲要点（`<=5`） | 禁用规则话术 | `references` 准确度 |
| --- | --- | ---: | ---: | ---: | ---: | ---: | --- | --- |
| Risk-01 冷启动 | `rule-door-coop-new-crew` | `200` | `2,767 ms` | `2,636 ms`（复测 `2,446 ms`） | -4.7% ~ -11.6% | `3`（复测 `4`） | 0 命中 | 3 条手册条款精确命中 |
| Risk-02 冷启动 | `rule-special-pax-combo` | `200` | `2,420 ms` | **`1,509 ms`** | **-37.6%** | `4` | 0 命中 | `[]`（无透传知识，零编造） |
| Risk-03 冷启动 | `rule-enroute-weather-diversion` | `200` | `2,415 ms` | **`1,372 ms`** | **-43.2%** | `3` | 0 命中 | 3 条手册条款精确命中 |
| Risk-04 冷启动 | `rule-cabin-mel-defects` | `200` | `2,406 ms` | **`1,173 ms`** | **-51.2%** | `3` | 0 命中 | 2 条手册条款精确命中 |
| LRU 温命中 | `rule-door-coop-new-crew` | `200` | `2,767 ms` | **`5.98 ms` wall / `0 ms` server** | **462x** | `3` | 0 命中 | 完整复用 |
| 4 路同入参并发突刺 | `rule-door-coop-new-crew` (`CZ9999`) | `4×200` | — | **`1,631–1,634 ms`**（总墙钟 `1,642.5ms`） | Singleflight 4 合 1 | `4×3`（正文逐字一致） | 0 命中 | 0 报错，异步落库 `11/11` 条完整写入 `risk_interpretation_runs` |

### 6. 测试控制台 BFF 烟雾与安全验证
- `GET /api/history/counts`：`200 OK`（`sop=21, qa=3, risk=15, db_connected=true`）。
- `GET /api/sop/history?limit=20` / `GET /api/qa/history?limit=20` / `GET /api/risk/history?limit=20`：在 PG 16 下 SQL 窗口函数与 JSON 窄列投影下推全部 `200 OK` 零报错（QA `35.8ms`、Risk `38.3ms`）。
- 未鉴权 `/api/config` 脱敏 `api_base_url=None`、`file_host_origin=None`；SSRF 探针（`X-Target-Url: http://169.254.169.254`）命中安全策略拦截；跨域 `Origin: https://evil.example.com` 触发 `HTTP 403 CSRF_REJECTED`。

### 7. 部署后空载系统遥测前后对比（静置 15s + 10s 窗口）

| 观测项 | 优化前基线（`2ddcdf3`/`bfc173d`） | 优化后实测（`6add1f5`） | 改善幅度 |
| --- | --- | --- | --- |
| `qa-worker` 空载 CPU | **13.13% / 14.36%** | **`0.33% / 0.29%`** | **~45x 降低** |
| `worker` 空载 CPU | **3.82% / 4.02%** | **`0.18%`（均值）** | **~22x 降低** |
| `sender` 空载 CPU | `0.84% / 0.98%`（修复前忙等 `17.38%`） | **`0.18% / 0.11%`** | **~6x 降低**（较忙等降 **100x+**） |
| `ingress` 空载 CPU | `0.00%` | **`0.00%`** | 持平（并发容量 4x 提升） |
| PG 空载事务速率（10s 窗口） | 高频空轮询（3 天 3,159 万 commits / 515 万 rollbacks，~140+ xact/s；修 sender 前 63.4 xact/s） | **`2.90 xact/s`**（commits `2.74/s`，rollbacks `0.16/s`，`tup_returned 89.8/s`） | **~50x 降低** |
| PG 连接数与异常日志 | 17 连接（含旧死信重试刷屏） | **17 连接**（`16 idle + 1 active`，0 `idle in transaction`，6 容器 `0` Traceback/Critical） | 零泄漏、零报错 |

