# v2.0.0 第一性原理全面跃升、三轮深审、全量标杆实测与内网交付记录（2026-12-08）

## 目标与背景

在 `v1.2.0`（`7fcecf3`）基础上，以第一性原理对航前协作 AI 算法平台（SOP 审查、协作纪要、AI 智能问答、AI 风险解读、统一测试控制台、数据库存储与内网离线交付）开展全面深度重构与 200× 级工程跃升：彻底移除历史过渡栈与冗余依赖、将 QA 默认切片收紧至 **600 字 / 80 重叠**并引入 MySQL/OceanBase 原生关系倒排与祖先条款继承、将协作纪要证据打磨至 **100% 精确子串零邻段越权**、将内网交付包默认切换为 **`DB_MODE=embedded`（内置私有 MySQL 8.0.39，`--max-connections=300`）+ 未压缩未分片开箱目录**并兼容一键切换 `DB_MODE=external` 外接 OceanBase/MySQL。

全流程严格历经 **6 大改造支柱 → 3 轮独立深度代码审查全闭环 → `192.168.16.69` 实机全量标杆评测（含 SiliconFlow 1024 维对照及彻底清零闭环）→ 前端测试台 Live Browser E2E 验收 → 双模式离线部署包冒烟 → 内网共享盘与脱敏 GitLab Release 交付**。

---

## 一、六大改造支柱与瘦身总览（`7fcecf3..60bf3ab`）

- **代码与镜像瘦身**：基础底座重构（`afac998`）单提交净削减 **`4,139` LOC**（`+2,597 / -6,736`，删除 `langchain`、`langgraph`、`dify`、`openpyxl`、`grpc`、`sop_primary` 及过渡性 `StateGraph` 栈）；运行时核心依赖收敛至 **12 个包**；生产 Docker 镜像体积由 **`1.14 GB` 降至 `322 MB`（`-71.8%`）**（`nanhang-preflight-ai:v2.0.0`，ID `80a21b69cf21`）。
- **六大改造支柱**：
  1. **基础底座瘦身与公共原语**（`afac998`）：移除旧栈与无用依赖，收口统一 `v07_api:create_app` 入口、`db_compat` 共享引擎与连接池、轻量 UDP 唤醒与自适应退避原语 `wakeup.py`，全面对齐 `HiAgent` 生产 DSL（`docs/生产HiAgentDSL/南航航前协作.yaml`：`OutputFormat: json`、`Retries: 0`、`MaxTokens: 16384`、`TimeoutSeconds: 180`）。
  2. **QA 600 字语义切片、BM25+ 与 MySQL 索引/向量/重排底座**（`80e0341`）：默认单切片上限调至 **`600` 字（`overlap=80`）**；重构 DOCX/PDF/MD/TXT 结构化切片器（整表/续表识别、多列超长表无损拆片、`<80` 碎片吸收、祖先条款号继承）；升级 MySQL/OceanBase 关系倒排 `qa_index_postings` + 紧凑 `MEDIUMBLOB` 向量列 + SiliconFlow `Qwen3-Embedding-4B`（1024d）/ `Qwen3-Reranker-4B` 热插拔适配（默认注释关闭）。
  3. **QA 运行时并发、O(1) SSE 批处理、FAQ 短路与引文严核验**（`124a449`）：`TurnStreamHub` O(1) 唤醒与流式推送、非 FAQ 问句纯词法短路（省去多余 `faq_match` LLM 往返）、多子查询合并与严谨数字/否定词/原文溯源门禁。
  4. **纪要精确子串证据、SOP/风险解读提速与 MySQL 唤醒**（`a4ad3b8`）：纪要 `Presented.evidence` 严格约束精确子串匹配与 `±1` 邻段零越权、`final_sop_coverage` 权威锚点仲裁、批量起草与投机起草提速；AI 风险解读相关性预算裁剪与多维防幻觉校验加固；MySQL 侧 `ix_sop_v07_task_active_head` 前导列升级为 `(status, meeting_id, position)` 并消除冗余前缀索引。
  5. **测试控制台瘦身、默认内嵌 MySQL 离线交付与运维手册**（`d0e26a8`、`60bf3ab`）：控制台动态透出 `qa_chunk_max_chars=600`、统一显示 `数据库只读 (MySQL/OceanBase)`、防抖与轮询竞态加固；内网编排 `deploy/intranet/` 默认切换 `DB_MODE=embedded`（`mysql:8.0.39` + `--max-connections=300` + 零宿主机端口）并保留 `DB_MODE=external` 一键切换，`pack_offline.sh` 新增 `--no-split` 开箱直出未压缩未分片目录并内置 `docs/南航航前协作.yaml` 与完整 `SHA256SUMS.txt`；更新 `docs/deployment/intranet-production-deploy.md`（覆盖平滑升级 `--sync-config`、清理旧 PG 容器/镜像/数据目录、改 `.env`/`config.prod.yaml` 后用 `restart` 正确生效）。
  6. **四线合流与 MySQL 8.0 集成对齐**（`2475faa`、`7b4241a`）：清除残留过渡代码、对齐 `HIAGENT_PREFER_SYNC_CAPABILITIES`（`["risk_interpretation","minutes_route","qa"]`）与 `output_tokens=16384`，全量补齐 MySQL 8.0 真实集成测试。

---

## 二、三轮独立深度代码审查与闭环账本

| 轮次 | 覆盖范围与提交 | 检出统计 | 关键根因修复与结论 |
|---|---|---|---|
| **第 1 轮深审（双线并行）** | `7fcecf3..2475faa`（A 线 SOP/纪要/风险/平台 + B 线 QA/控制台/部署）→ 修复提交 `9a4e7ea`、`b522d35`、`7b4241a` | **8 P0 + 20 P1 + 12 P2**（A 线 3 P0 / 9 P1 / 7 P2；B 线 5 P0 / 11 P1 / 5 P2） | **全部 40 项闭环**：共享引擎双次 `close()` 幂等守卫；风险预算裁剪避免短标题丢弃正文；`AdaptivePoll` 不截断故障指数退避；表格后 `trailing_blocks` 防丢失与多长列表格无损拆片；`_PYMUPDF_LOCK` 防并发 SIGSEGV；L2 倒排禁同步阻塞全量预热并移出常驻 `_cjk_positions`；`TurnStreamHub` 断环/防假死；`QA_CHUNK_*` 留空透传不遮蔽 `config.prod.yaml`；`deploy.sh` 切换 `external` 自动清理旧 `mysql`；`pack_offline.sh` `dotenv_quote` 防 `$` 展开等。 |
| **第 2 轮实测捕获 + 深度剖析** | `2475faa..9390b2b` + 69 阶段 5 实测瓶颈剖析 → 修复提交 `9390b2b`、`d5316fc` | **1 实机 P0（MySQL 8.0 JSON 1-ULP）+ 全部 P1/高收益 P2** | **全部闭环**：① `9390b2b` 修复 MySQL 8.0 `my_gcvt` JSON 往返 1-ULP 浮点漂移（`12/13` 读回差 1 ULP 致 `minutes_generate` 报 `INVALID_REVIEW_INPUT`），统一采用 `isfinite + math.isclose`；② `d5316fc` 彻底移除查时 `_quote_cjk_positions`（0 `jieba`）、冷路径透传 `by_term` `tf`、异步预热 `_lex_epoch` 防回写、纯词法 FAQ `<1ms` 短路、全格式祖先 `clause` 继承、跨手册席位保底、`/healthz` 1.0s 成功 Singleflight、MySQL 内联 `UNIX_TIMESTAMP(NOW(6))`、确定性校验失败 `3s` 短退避、15s 轻量健康检查、`deploy.sh` `chmod/setfacl` 顺序与 `curl --noproxy '*'`。 |
| **第 3 轮发版终审** | `9390b2b..d5316fc` 逐行复核 + `7fcecf3..d5316fc` 全量红线体检 | **0 P0 / 0 P1 / 5 非阻塞 P2** | **✅ 放行发版（GO）**：本地离线单测 **`1115 passed, 36 skipped, 0 failed`**、前端 Node **`22/22 passed`**、69 真实 MySQL 8.0.39 隔离库集成测试 **`21/21 passed`**、脚本 `100755` / 纯 LF / `bash -n` exit 0、`0` 硬编码密钥/原文/`Co-Authored-By:`；5 项轻微 P2 留作 `v2.0.1` 迭代（见文末）。 |

---

## 三、`192.168.16.69` 实机全量对比评测（数据源：`bench_v200_r1.json` / `bench_v200_final.json`）

> 模型后端：`hiagent_workflow`（`http://hiagent-mock:18095`，上游 `deepseek-flash`，全能力 `thinking=disabled`）；数据库：MySQL `8.0.39`（`preflight`，原 PG 回滚卷保留未动）；终验部署 `d5316fc` 全程严格 **100% 纯关键词 QA**，7 个在线容器压测后日志审计均 **`0 Traceback / 0 MySQL Error / 0 Secret Leak`**。

### 3.1 空载 MySQL 遥测与 `/healthz` 并发对比（`fb8b82c → 9390b2b → d5316fc`）

| 指标 | `fb8b82c`（v2.0 前） | `9390b2b`（第 1 轮） | `d5316fc`（终验版） | 变化幅度 |
|---|---:|---:|---:|---|
| Docker 镜像体积 | `1.14 GB` | `322 MB` | **`322 MB`** | **`-71.8%`** |
| `qa-worker` cgroup 空载 CPU% | `10.39%` | `1.04%` | **`0.97%`** | **`-90.7%`**（~10.7× 下降） |
| `worker` cgroup 空载 CPU% | — | `0.76%` | **`0.51%`** | `-32.9%` vs r1 |
| `api` cgroup 空载 CPU% | — | `13.22%` | **`5.93%`** | `-55.1%`（15s 健康检查） |
| `test-console` cgroup 空载 CPU% | — | `15.07%` | **`5.10%`** | `-66.2%`（15s `http.client`） |
| MySQL `Questions/s` | `80.0` | `15.48` | **`10.40`** | **`7.7×` 下降**（vs v2.0 前） |
| MySQL `Com_select/s` | — | `8.86` | **`3.60`** | **`-59.4%`**（内联 `NOW(6)` 生效） |
| MySQL `Com_rollback/s` | `20.0` | `4.19` | **`3.53`** | **`5.7×` 下降**，`Threads_connected=8` |
| `/healthz` 20×60 并发直连 P99 | — | `89.92 ms` | **`56.73 ms`** (`urllib`) / **`51.64 ms`** (`asyncio` 435 req/s) | `-36.9% ~ -42.6%`；单路温命中 **`1.95–2.59 ms`**（0 报错） |

> 注：`/healthz` 1.0s Singleflight 已彻底消除 MySQL 探活排队，剩余 ~50ms 20 并发波峰源于单 worker `uvicorn` 同步 `def health()` 进 AnyIO 线程池 + GIL（零 DB 查询的 `test-console /healthz` 同测 P99 亦为 `49.23 ms`），后续 `v2.0.1` 改 `async def` 缓存快路径即可压至 `<5 ms`。

### 3.2 600 字切片指标对比（两本真实民航手册，`chunk_max_chars=600 / overlap=80`）

| 手册文档 | 版本演进 | 切片总数 | 均长 / P95 / 最大字数 | 超 600 片数 | `section` 非空率 | `clause` 非空率 | 倒排表行数 | 入库耗时 |
|---|---|---:|---|---:|---:|---:|---:|---:|
| `doc-cabin-crew-manual-v200`（DOCX 32MB，《客舱乘务员手册》） | `v1`（r1）→ **`v4`（终验）** | `1,181` | `347.4` / `535` / **`600`** | **`0`** | `100.0%` | `75.36%` → **`100.0%`**（+291 片 / +24.64 pct pts） | `112,559` | `60.74s` → **`57.35s`** |
| `doc-e2e-mysql-v110-pdf`（PDF，【1116】客舱机组操作手册 3 章） | `v3`（r1）→ **`v4`（终验）** | `35` | `311.8` / `514` / **`545`** | **`0`**（0 碎片） | `100.0%` | **`100.0%`** | `3,090` | `6.76s` → **`5.40s`** |

### 3.3 SiliconFlow 1024 维向量 + 重排对照实验与彻底清零闭环

在阶段 5（`7b4241a`）使用临时外部配置对 `Qwen/Qwen3-Embedding-4B`（1024 维）+ `Qwen/Qwen3-Reranker-4B` 执行端到端热插拔实证与纯词法对照，验收后执行彻底清零：
- **自动后台向量回填**：`1,216 / 1,216` 片（DOCX `14.31s` + PDF `0.82s` = **`15.13s`**，0 报错），MySQL 核验 `MIN=MAX(LENGTH(embedding_blob)) = 4096 B`（1024 × float32）、旧 JSON 列 `COUNT(embedding IS NOT NULL) = 0`。
- **检索效果对照**：**Q2-t2 隐式追问**由纯词法 `partially_supported (2 sources)` 跃升为 **`supported (5 sources, uncovered=[])`**（精准跨手册召回 DOCX `3.3.1` 舱门管控多条程序）；Q1 / Q2-t1 两种模式均为 `supported`（混合模式多召回 1 条相关条款）；Q3 均准确护栏 `partially_supported`；纯词法耗时显著更低（Q1/Q2-t1/Q3 `qa_turn_done` `1.38–2.29s`，混合模式热态 `3.38–5.08s`）。
- **彻底清零闭环证明（已复核）**：69 临时 env 文件与本机 `scratch\sf_tmp.env` 均已物理删除（`Test-Path = False`）；MySQL 核验 **`chunks_with_embedding_blob = 0`**、**`chunks_with_json_embedding = 0`**、**`versions_with_embedding_id = 0`**；`qa-worker` 恢复 `embedding_mode=lexical`、`0` `QA_EMBEDDING_*` / `QA_RERANK_*` 环境变量。

### 3.4 最终认证版（`d5316fc`）全量 10 项真实模型标杆总表

#### （1）3 场 SOP 审查 + 协作会议纪要（`6add1f5` 基线 → `9390b2b` → `d5316fc`）

| 标杆场次 | `main_final` | `supplement` | `minutes`（`6add1f5 → 9390b2b → d5316fc`） | LLM Calls | Tokens | 规则覆盖 | 精确子串证据审计 |
|---|---:|---:|---|---:|---:|---|---|
| `01_0919-23`（CZ3105，82+10 段） | `6.64s` | `3.94s` | `62.03s → 14.47s →` **`18.93s`（-69.5%）** | `28`（原 43） | `183,150`（原 321k） | `12/13`（仅 `12`） | **`90/90 (100%)`** avg `50.0` / max `95` |
| `02_0919-15`（CZ3101，72+9 段） | `6.23s` | `2.54s` | `78.42s → 67.48s →` **`20.85s`（-73.4%，0 退避）** | `28`（原 51） | `199,207`（原 420k） | `11/13`（仅 `03,04`） | **`92/92 (100%)`** avg `44.6` / max `95` |
| `03_0919-33`（CZ3537，67+13 段） | `7.41s` | `5.29s` | `47.73s → 8.57s →` **`15.64s`（-67.2%）** | `26`（原 53） | `164,053`（原 362k） | `11/13`（仅 `03,04`） | **`55/55 (100%)`** avg `47.4` / max `95` |
| **三场汇总** | `6.2–7.4s` | `2.5–5.3s` | **`15.6–20.9s`（降幅 67.2%–73.4%）** | **-35% ~ -51%** | **-43% ~ -55%** | **`39/39`（100% 一致）** | **`237/237 (100.0%)` 精确命中，0 邻段越权，0 `autocorrect`** |

#### （2）3 项 QA + Q2-t2 追问 + FAQ（100% 纯关键词，`v4` 祖先条款库）

| 标杆用例 | 状态 | `qa_turn_done` | 端到端 SSE | `faq_match` 短路 | 证据与条款升级亮点 |
|---|---|---:|---:|---|---|
| `Q1`（乘务员航前准备） | `supported` | **`2,340.5 ms`** | `4,445.0 ms` | **`0.66 ms` 短路（0 LLM）** | `3 sources`（`2.3.1` / `3.1.5.2,3.1.5.3` / `3.1.5.4`） |
| `Q2_t1`（舱门风险核心条款） | `supported` | **`1,744.9 ms`** | `1,906.2 ms` | 含双专词防误杀校验 | `2 sources`（PDF `3.2.3.1,3.2.3.2` p.3 + `3.1` p.1） |
| `Q2_t2`（追问操作步骤与交叉检查） | `partially_supported` | **`3,064.5 ms`** | `4,033.1 ms` | **`0.87 ms` 短路（0 LLM）** | `3 sources`（PDF + DOCX 2 条 `3.3.1` 证据条款号由 `null` 升级为 **`3.3.1.6` / `3.3.1.5`**） |
| `Q3`（驻外餐补美元标准 · 越界护栏） | `partially_supported` | **`873.8 ms`**（原 `1,400.2 ms`，**-37.6%**） | `1,406 ms` | **`0.79 ms` 短路（0 LLM）** | 准确拒答未覆盖信息，`1 source` |
| `FAQ_exact`（标准 FAQ 命中） | `faq_answered` | **`13.8 ms`** | `306–308 ms` | 0 LLM 调用 | 全部 3 条标准 FAQ（`faq-synth-01/02/03`）100% 命中 |

> 进程内检索微基准（`9390b2b → d5316fc`）：冷首查 `Q1 9,088 → 2,784 ms`（3.3×，且线上已启动后台 L1 预热 `5.28s` 完成）；温态完整 `kb.search`（含多子查询 + RRF + 跨手册保底）：`Q2_t2 = 16.07 ms`（min `14.66 ms`）、`Q3 = 282.16 → 67.18 ms`（4.2×）、`Q2_t1 = 420.97 → 86.71 ms`（4.9×）、`Q1 = 101.52 ms`（min `44.79 ms`）。

#### （3）4 项 AI 风险解读（冷启 / LRU 温命中 / 4 路并发）

| 标杆用例 | 冷启动（Wall / Server） | LRU 温命中（Wall / Server） | 要点与引用核验 | 禁用话术 / 校验重试 |
|---|---:|---:|---|---|
| `risk_01`（双人舱门操作协作风险 · 有知识） | `1,585.7 ms` / `1,551 ms` | `16.9 ms` / `1 ms`（同输出） | 4 要点，`3/3` 精准引用 | `0` / `0` |
| `risk_02`（特殊旅客组合保障提示 · 无知识） | `1,069.9 ms` / `1,052 ms` | `22.3 ms` / `0 ms`（同输出） | 4 要点，`0/0` 零幻觉引用 | `0` / `0` |
| `risk_03`（航路复杂天气与备降风险 · 有知识） | `1,431.2 ms` / `1,413 ms` | `15.7 ms` / `0 ms`（同输出） | 3 要点，`3/3` 精准引用 | `0` / `0` |
| `risk_04`（客舱设施 MEL 联合影响 · 有知识） | `1,064.1 ms` / `1,046 ms` | `15.9 ms` / `0 ms`（同输出） | 3 要点，`2/2` 精准引用 | `0` / `0` |
| **4 路并发突刺** | 同入参 Singleflight：**`1,468.2 ms`**（0 报错） | 不同规则 4 路并发：**`1,762.7 ms`**（0 报错） | 全量 `HTTP 200` | `0` 报错 |

---

## 四、前端测试台 Live Browser E2E 验收结果（`http://192.168.16.69:18118`）

针对 69 线上运行中的 `d5316fc` 统一测试控制台完成真实浏览器 5 项全路径端到端验收（**5/5 PASS**，全程 **`0` Console Error / `0` `HTTP >= 400`**）：
1. **全局与环境状态**：顶部环境面板正确显示 **`数据库只读 (MySQL/OceanBase)`**，`api` / `db` / `hiagent_mock` 探活全绿；全部 9 项控制台 BFF 接口 `HTTP 200`。
2. **知识库与 600 字切片展示**：知识库页面动态读取 `/api/config` 并展示 **`≤600`** 字切片库（DOCX `v4` `1,181` 片 + PDF `v4` `35` 片 + 3 条启用 FAQ）。
3. **实时智能问答 SSE**：在线提交 Q2 问题，SSE 流式进度与正文正常渲染并稳定返回 **`supported`** 与精准条款引文卡片。
4. **AI 风险解读实时推理**：选择预设提交推理，端到端 **`1.51s`** 返回结构化要点与规范来源引用，无报错。
5. **统一历史抽屉与 SOP 标杆只读回放**：加载 `bench200final-01-0919-23-d5e9b1` 实时库记录，正确展示 **`92.3%`（12/13）**覆盖率、仅 `sop-base-12` 遗漏警示、`18.78s` 纪要耗时与逐条原文引文展开。

---

## 五、`v2.0.0` 无压缩未分片内网生产部署包交付与双模式离线冒烟

### 5.1 离线构建与红线审计

在 69 构建机执行：
```bash
bash deploy/intranet/pack_offline.sh --mode full --no-split --version v2.0.0 \
  --app-image nanhang-preflight-ai --mysql-image mysql:8.0.39 --out /tmp/v200-release-out
```
- **产物形态**：未压缩、未分片、开箱即用完整目录（总计 **`875 MiB`**），交付至共享目录 **`\\192.168.16.99\Share\南航航前协作-内网部署包-v2.0.0\`**：
  - `images/nanhang-preflight-ai-v2.0.0.tar`（`327,816,704 B` / `312.63 MiB`，SHA-256 `a0f829707b9f609cb7518bbf0238206d8323837dcb2293d22dbdd11bd46cc188`）
  - `images/mysql-8.0.39.tar`（`588,849,152 B` / `561.57 MiB`，SHA-256 `699bf50f5db9cc04502d85b55c9acae800061e67ce86edc488bb9620291f0211`）
  - `deploy.sh`（`0755` / 纯 LF `CR=0`）、`docker-compose.yaml`、`config.prod.yaml`（`600/80`）、`.env`（保留原 HiAgent 调用信息与统一三 Token `NH-Preflight-AI-2026`，默认 `DB_MODE=embedded`）、`.env.example`（脱敏占位模板）、`README.txt`、`DEPLOY_README.md`、`SHA256SUMS.txt`（11/11 文件校验全 `OK`）
  - `docs/`：`intranet-production-deploy.md`、`南航航前协作.yaml`（`Retries: 0`、`MaxTokens: 16384`、`OutputFormat: json`）、`生产导入与测试用例指南.md`
- **红线扫描**：`.env` 与 `.env.example` 中 `QA_EMBEDDING_*` / `QA_RERANK_*` **0 未注释行**；全目录文本扫描 **`0` `sk-` / `0` SiliconFlow Key / `0` 真实会议转写**。

### 5.2 69 隔离沙箱双模式真实离线冒烟验收（端口 `28443/28118`，`COMPOSE_PROJECT_NAME=nh-smoke-v200`）

| 冒烟模式 | 验证项与实测结果 |
|---|---|
| **模式一：`DB_MODE=embedded`（默认）** | • `deploy.sh check` 密码自动脱敏且 Compose 校验通过；<br>• `deploy.sh up` 双容器（`mysql` + `app`）均 **`healthy`**，`mysql` `ports={"3306/tcp":null,"33060/tcp":null}`（0 宿主机暴露端口），`@@max_connections=300`，自动建齐 **21 张 InnoDB 表** 并触发 `qa_fresh_faq_bootstrapped`；<br>• `127.0.0.1:28443/healthz` `200`、`127.0.0.1:28118/healthz` `200`、`127.0.0.1:28118/api/config` 返回 **`qa_chunk_max_chars: 600`**；<br>• `deploy.sh status` 全绿；`deploy.sh backup` 热备成功产出 **`2,993 B` `.sql.gz`** 且 `gzip -t` 通过；<br>• 修改 `.env` 为 `LOG_LEVEL=DEBUG` 后执行 `bash deploy.sh --no-mkdir restart`：`mysql` 容器未变动（`MYSQL_UNCHANGED=true`）、`app` 成功重建（`APP_RECREATED=true`）、容器内 `LOG_LEVEL=DEBUG` 生效并重新 `healthy`；<br>• 全日志审计：`tracebacks=0`、`secret_leaks=0`（仅冷启初 10s MySQL 初始化期 3 条正常 `waiting_for_database` 探测记录，就绪后运行期 `mysql_errors=0`），`qa_worker_ready embedding_mode=lexical turn_threads=4`。 |
| **模式二：`DB_MODE=external`（外接模式切换）** | • 模拟既有 `embedded` 内置 `mysql` 容器运行中切换 `.env` 为 `DB_MODE=external` 指向隔离库 `preflight_smoke_ext_v200`（独立最小权限账号 `smoke_ext_v200`）；<br>• `deploy.sh --no-mkdir check` 自动脱敏外接连接串密码并校验通过；<br>• `deploy.sh --no-mkdir up` **自动停止并移除遗留内置 `mysql` 容器**（`MYSQL_LEFT_COUNT=0`，不删宿主机数据目录），仅启动单 `app` 容器并 **`healthy`**；<br>• `28443/healthz` `200`、`28118/healthz` `200`、`28118/api/config` 返回 **`qa_chunk_max_chars: 600`**，外接库自动建齐 **21 张表** 与 `qa_fresh_faq_bootstrapped`；<br>• `deploy.sh --no-mkdir status` OK、`deploy.sh --no-mkdir backup` 友好跳过提示交由 DBA 快照；<br>• 全日志审计：`tracebacks=0`、`mysql_errors=0`、`secret_leaks=0`、`embedding_mode=lexical`；<br>• `deploy.sh down` 后彻底清理沙箱、临时库与临时用户（`SMOKE_CONTAINERS_LEFT=0`、`SMOKE_DIR_EXISTS=no`、`SMOKE_DB_LEFT=`、`SMOKE_USER_LEFT=`），69 线上全部 7 个 `nanhang-sop-v07-*` 容器持续健康零受影响。 |

---

## 六、未验证项与下一步（`v2.0.1` 候选）

### 未验证项
1. **内网生产真实 HiAgent 网关实测**：待现场导入新版 `docs/南航航前协作.yaml`（`Retries: 0`, `MaxTokens: 16384`, `OutputFormat: json`）并连通内网 `https://test-agent.csair.com/api/proxy/api/v1` 完成实网回归。
2. **内网真实 OceanBase 实例直连验收**：本次 `DB_MODE=external` 已于 MySQL `8.0.39` 独立隔离库全项冒烟通过，现场以 OceanBase 租户（`user%40tenant%23cluster`）直连后补齐一次真实 OB 吞吐验收。
3. **合规待确认**：对外商业发布前完成 `pymupdf`（AGPL-3.0）授权确认或替换评估。

### `v2.0.1` 轻量优化候选（来自第 3 轮终审 5 项非阻塞 P2）
1. `/healthz` 缓存快路径改为 `async def` 并将健康连接池断连重试扩展至 `(OperationalError, InterfaceError)`；
2. `_diversify_and_backfill_lexical` 优先利用 `< top_k` 空位再做席位置换；
3. 纯词法 FAQ 短问句阈值与 2-gram 计数细调；
4. 非 root 二次无 `--no-mkdir` 执行 `deploy.sh` 时的 `setfacl` 提示精细化；
5. MySQL 内联时间改 `literal_column('UNIX_TIMESTAMP(NOW(6))')` 以兼容未来服务端预处理驱动。
