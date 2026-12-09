# v2.0.2 全仓四线加固、四轮独立深审、真实 OceanBase 实测与纯应用内网交付记录（2026-12-09）

## 目标与背景

在 `v2.0.1-OB`（`e2baf73`）完成真实 OceanBase 迁移与纪要证据升级的基础上，`v2.0.2` 聚焦全仓生产健壮性、纯非思考纪要反幻觉与路由收敛、OceanBase 大文档租约抗压，并完成最终 **纯外接 OceanBase/MySQL 单应用容器离线包（`v2.0.2`）** 交付：
1. **四线工程加固（Platform/Deploy、SOP、Minutes、QA）**：打通跨 Worker 配置透传、SOP 审查配额与覆盖防塌陷、协作纪要反幻觉/真假问答鉴权/补录锚点保留/`__other__` 实质性回填/调用预算硬顶、QA 就绪探针 `/api/v1/qa/readiness` + OceanBase 大文档增量租约续期 + SSE 断连韧性 + `bg:`/`hdr:` 词法检索增强。
2. **四轮独立深度代码审查（Review Rounds 1–4）**：逐轮闭环 P0–P3 发现（含 ReDoS 消除、日志脱敏边界、缓存淘汰保护、否定修饰边界），第 4 轮终审 **GO（0 P0 / 0 P1 / 0 P2 / 0 P3）**。
3. **测试服 `192.168.16.69` 真实 OceanBase CE 4.2.1.11 全链路压测与实模回归**：完成 Q3 500 页大手册租约压测、QA/Risk 冒烟及 3 场标准 SOP+纪要实测；针对实测暴露的 4 项纪要退化完成定向热修（`430be94`）并复测验收，刷新 3 条置顶标杆。
4. **最终 `v2.0.2` 纯应用内网离线包交付**：产出未压缩、未分片、仅含单应用镜像（`312.99 MiB`，无任何 MySQL/PG 镜像）的内网生产部署包，校验 `SHA256SUMS.txt` 全量通过。

---

## 一、核心代码与配置变更（`dev`：`d943822..HEAD`）

| 提交 | 变更概要 |
|---|---|
| `d943822` | **Platform & Deploy P1–P10 加固**：跨 Worker 配置透传、`deploy.sh` 只读 `awk` `.env` 解析与安全路径守卫、`upgrade --sync-config` 失败自动回滚、日志脱敏强化。 |
| `9c2319c` | **SOP 加固**：审查调用配额上限（`sop.max_task_calls_cap=400`）、覆盖防塌陷守卫、Worker/Queue/Sender 韧性与 Q-A 恢复。 |
| `516fba5` | **Minutes M1–M11 升级**：补录锚点保留、假 QA 单人独白降级、反幻觉事实核验、跨议题共享段句子窗口、未引用实质段 `__other__` 回填、宏观议题 `sop-base-07` 锚点仲裁与去重、纪要调用预算（`minutes.max_calls=40`）。 |
| `e22cbf7` | **QA Q1–Q14 加固**：新增 `GET /api/v1/qa/readiness` 与控制台代理、OceanBase 大文档增量入库 + 后台心跳续租 + `qa_index_versions.updated_at` 迁移、SSE 流式韧性、`bg:`/`hdr:` 倒排词法增强与同义词扩展。 |
| `77b7d52` | 对齐已被 `v2.0.2` 取代的 `v2.0.1` 纪要断言并验证跨模块配置连线。 |
| `0cc3fae` / `3ab555f` / `dbe2b81` / `e1a3df8` | **独立深度审查 Rounds 1–3 全部修复**（覆盖 QA/Platform/Deploy、SOP/Minutes SM-01~SM-13、SOP 过渡词正则 ReDoS 消除、日志脱敏、缓存保护、角色否定词窗边界）；Round 4 终审 **0 P0/P1/P2/P3 GO**。 |
| `430be94` | **真实 OceanBase 实测纪要质量热修（M2/M3/M5/M6）**：① 事实核验引入本议题同阶段可引用段消除跨段误杀，`_build_degraded_fallback_blocks` 严禁拷贝 `explanation`（杜绝规则描述词如「三人灭火小组」泄漏），补充成对事件（`2起`/`2例`）与中文惯用语/序数词放行；② `_validate_qa_turns` 按轮次允许「主持人追问/收口回答」紧跟真实组员回答，`_find_fuzzy_span_in_segment` 在声明段 `≥0.90` 包含度下容忍 3+ 位 ASR 数字换位（仍返回原文精确子串）；③ 强化 `ROUTE_PROMPT` 专项安全案例路由链与分阶段宏观锚点仲裁/去重；④ `sibling_topics_for(None) -> []` 与明确回填提示修复 `__other__` 漏收实质段。 |
| 本次收尾提交 | 更新 `deploy/intranet/.env.example` `APP_VERSION=v2.0.2`（及对应单测断言）与 `docs/ai-work/` 交接记录（零密钥入库）。 |

---

## 二、`192.168.16.69` 真实 OceanBase CE 4.2.1.11 全链路验收

> 目标库：`192.168.16.105:2881 / icc_collab_test`（`5.7.25-OceanBase_CE-v4.2.1.11`）；镜像：`nanhang-sop-primary:430be94`（Phase 6 QA/Risk/Q3 压测于 `e1a3df8` 通过，3 场标杆于 `430be94` 复测通过）；运行配置：`group_max_points=8` / `final_group_max_points=8`、全 7 项能力 `thinking: disabled`、`output_tokens=16384`、`chunk_max_chars=600`、纯词法 QA（关闭 Embedding/Rerank）、`minutes.max_calls=40`、`sop.max_task_calls_cap=400`。

### 2.1 QA 就绪探针、Q3 500 页大手册 OceanBase 租约压测与 QA/Risk 冒烟（`e1a3df8` 全绿）

| 验证项 | 结果 | 关键实测指标 |
|---|---|---|
| QA 就绪探针（API + 控制台） | **HTTP 200** | `GET /api/v1/qa/readiness`（`52.3ms`）与 `GET /api/qa/readiness`（`86.5ms`）返回一致：`ready=true`, `enabled_faq_count=3`, `active_doc_count=2`, `processing_doc_count=0` |
| Q3 500 页合成手册租约压测（`doc-v202-stress-500p`，`255,263` 字 / `732 KB`） | **PASS** | 增量入库耗时 **`109.5s`**，产出 **`601` 片**（`≤600` 字）与 **`311,025` 条倒排**（含 `bg=194,027`、`hdr=17,492`），`postings_ready=1`、`updated_at` 落库；期间 `qa-worker` 真实遭遇 1 次瞬时 `OperationalError` 租约续期抖动并自动恢复——**仅解析 1 次**、`0` `finish_lost_lease`、`0` `ob_trx_timeout`/`ob_query_timeout`；`/api/v1/qa/ask` 可检出（`HTTP 200`, `supported`, `5.50s`），测毕已彻底删除并恢复 2 手册 + 3 FAQ |
| QA FAQ / 手册问答 / AI 风险解读冒烟 | **HTTP 200** | FAQ 命中 `1.53s`（worker `12.9ms`，0 LLM 调用）；手册 Q1 `supported` **`3.66s`**（2 来源）；风险解读 `proc_ms=1,983ms`（3 宣讲要点 + 3 依据，`knowledge_truncated=false`） |

### 2.2 3 场标准 SOP + 协作纪要最终标杆对比（`118c07d` vs `v2.0.1-OB` vs `v2.0.2-OB`）

> 数据源：`bench_v202_final_oceanbase.json`（`bench202ob2-01/02/03`，`dev @ 430be94`，5 容器均 `0` Traceback / `0` 真实 OceanBase SQL 错误，仅启动时预期的 `GET_LOCK` 1305 降级提示）。

| 场次 | 版本 | `main` / `supp` / `minutes` (`proc_ms`) | Calls（总 / 纪要） | 规则覆盖（要点） | 块结构（`p`/`c`/`q`） | 精确引文 / `≤260` 整段 / `dup` | `turn.ev` | `degraded` |
|---|---|---:|---:|---|---|---|---|---|
| **01 · 0919-23**（CZ3105，82+10 段） | `118c07d`（含思考） | `9.55s` / `16.35s` / `154.30s` | — | `12/13`（缺 `12`） | `20` / `2` / `2` | `100%` / `72/72` / `0` | `6/6` | — |
| | `v2.0.1-OB`（`e2baf73`） | `5.14s` / `3.43s` / `18.60s` | `31` / `14` | `12/13`（`34/43`） | `16` / `2` / `6` | `65/65` / `65/65` / `0` | `20/20` | — |
| | **`v2.0.2-OB`（`430be94`）** | **`12.94s` / `11.97s` / `32.79s`**（wall `36.20s`） | **`32` / `23`**（全非思考） | **`12/13`（`34/43`）** | **`29` / `2` / `0`** | **`72/72 (100%)` / `60/72 (83.3%)` / `0`** | **`4/4 (100%)`** | **`None`（0 降级）** |
| **02 · 0919-15**（CZ3101，72+9 段） | `118c07d`（含思考） | `9.38s` / `2.85s` / `164.72s` | — | `11/13`（缺 `03,04`） | `17` / `2` / `4` | `100%` / `73/73` / `0` | `16/16` | — |
| | `v2.0.1-OB`（`e2baf73`） | `10.33s` / `2.04s` / `21.03s` | `39+7` / `24` | `11/13`（`35/43`） | `19` / `2` / `7` | `69/69` / `69/69` / `0` | `26/26` | — |
| | **`v2.0.2-OB`（`430be94`）** | **`12.23s` / `7.30s` / `50.32s`**（wall `52.02s`） | **`40` / `31`**（全非思考） | **`11/13`（`35/43`）** | **`22` / `2` / `3`** | **`69/69 (100%)` / `64/69 (92.8%)` / `0`** | **`11/11 (100%)`** | **`True`（`08` 1 块安全兜底）** |
| **03 · 0919-33**（CZ3537，67+13 段） | `118c07d`（含思考） | `5.28s` / `3.10s` / `162.53s` | — | `11/13`（缺 `03,04`） | `15` / `0` / `4` | `100%` / `49/49` / `0` | `10/10` | — |
| | `v2.0.1-OB`（`e2baf73`） | `7.06s` / `2.10s` / `16.63s` | `34` / `14` | `11/13`（`34/43`） | `15` / `1` / `6` | `47/47` / `47/47` / `0` | `14/14` | — |
| | **`v2.0.2-OB`（`430be94`）** | **`9.20s` / `4.84s` / `48.70s`**（wall `51.07s`） | **`36` / `27`**（全非思考） | **`11/13`（`34/43`）** | **`20` / `1` / `3`** | **`51/51 (100%)` / `51/51 (100%)` / `0`** | **`8/8 (100%)`** | **`True`（`07` 1 块安全兜底）** |

**核心质量指标核验（全量闭环）**：
- **证据与轮次溯源**：**`192/192 (100.0%)`** 精确原文子串、`dup=0`、**`23/23 (100.0%)`** 逐轮 `turn.evidence`（`37/37` 精确命中）、**`39/39`** 规则覆盖 100% 一致；三场纪要调用均在预算上限 `≤40` 内（`23/31/27`，`minutes_budget=0`）。
- **反幻觉与安全兜底**：三场全程 **0 处「三人灭火小组」** 泄漏、`01-07` **0 处「远机位」** 幻觉；`02-08` 与 `03-07` 偶发 LLM 原文引文失配均走安全锚点兜底（无规则描述词泄漏）。
- **安全案例与真假问答**：`01-09`「二次开门」案例（`M69-72`）与 `01-11` 案例（`M63-66`）均恢复、`03-09` 案例（`M39-44`）存在；`02-08` 真实多轮问答恢复且 `partial_invalid_answers_distinct_to_paragraph=0`；三场 **0 条单人独白假 QA**（`03-10`、`02-05`、`02-supp-12` 均正确归为 `paragraph`）。
- **补录保留与 `__other__` 回填**：`03-07` 保留补录 `S8-S10`（2 块）、`02-07` 恢复补录 `S2`（1 块）、三场 `sop-base-07` 100% 纯 `paragraph`；`02` `__other__` 准确回填 `M29-32, M37-38, M70-72`（3 块 / 475 字）。
- **69 置顶标杆刷新**：3 条置顶归档（`arch-benchmark-0{1,2,3}-*.json`，`10001:10001`, `0600`, `pinned=true`）已原子刷新至 `v2.0.2-OB (430be94)`，完整保留 `history-backup-118c07d/` 与 `history-backup-v201-e2baf73/`，`GET /api/sop/history` 与 3 条详情接口均 `HTTP 200`。

---

## 三、自动化门禁与 `v2.0.2` 内网离线包交付核验

- **自动化测试门禁**：
  - 全量 Python 离线单测（`430be94`）：`uv run --locked pytest -q` → **`1338 passed, 36 skipped, 0 failed`**（`169.63s`）
  - 测试控制台前端单测：`node tools/test_console/web_test.mjs` → **`29 pass, 0 fail`**
  - 内网部署配置单测（更新 `.env.example` `APP_VERSION=v2.0.2` 后）：`uv run --locked pytest tests/test_intranet_deploy_and_logging.py -q` → **`14 passed`**
- **最终内网生产离线部署包（`v2.0.2`，纯应用外接 OceanBase/MySQL 形态）**：
  - **交付位置**：`\\192.168.16.99\Share\南航航前协作-内网部署包-v2.0.2\`（未压缩、未分片、开箱即用，总计 **`312.99 MiB`** / `12` 个文件）。
  - **纯应用镜像核验**：`images/` 仅含 `nanhang-preflight-ai-v2.0.2.tar`（`328,052,736` 字节），**不含任何 MySQL / PostgreSQL 镜像**。
  - **配置与文档核验**：`config.prod.yaml` 通过 `Settings(_env_file=None)` 校验（`chunk_max_chars=600`、`group_max_points=8/8`、`output_tokens=16384`、7 项能力 `thinking=disabled`、`embedding`/`rerank` 默认关闭、`auth_disabled=false`）；`DEPLOY_README.md` / `docs/intranet-production-deploy.md` 完整覆盖外接 OceanBase 多租户 `%40`/`%23` 转义与幂等自动建表、`deploy.sh upgrade --sync-config` + 失败回滚、配置变更重建生效、旧 PG/MySQL 清理及第 10 节安全说明。
  - **完整性与生产 `.env` 静默校验**：`SHA256SUMS.txt` **`10/10` 校验通过**；Share 目录内已预填纯 LF `.env` 并通过 `deploy.sh` 原生 `read_env_var` + `database_url_issue` + `SQLAlchemy make_url()` 静默校验（零密钥打印、零密钥入库），临时凭证暂存文件已物理删除（`exists=no`）。
- **Git 发布状态**：
  - 已在本地完成 `dev` 收尾提交、`dev → test` 单向合并，并在 `test` 打本地轻量/附注标签 **`v2.0.2`**；已切回 `dev`（工作区洁净），**未推送远端**，`prod`/`main` 未触碰。

---

## 四、未验证项与下一步

1. **内网生产现场部署验收**：运维直接拷贝 `\\192.168.16.99\Share\南航航前协作-内网部署包-v2.0.2\` 至目标机，按 `README.txt` 执行 `sha256sum -c SHA256SUMS.txt`、`bash deploy.sh --no-mkdir check`、`load`、`up` 完成外接生产 OceanBase 自动建表与三模块验收；同步确认 HiAgent 工作流 LLM 节点已应用 `Retries: 0 / MaxTokens: 16384`。
2. **远端推送与正式晋级**：待用户确认后推送 `dev` / `test` 与标签 `v2.0.2` 至公司 GitLab `origin`（及视需要同步 GitHub），待生产验收稳定后再推进 `test → prod → main`。
3. **非阻塞后续跟踪**：商用/正式生产交付前确认 `pymupdf`（AGPL-3.0）授权或替代方案；按需收敛 OceanBase `get_columns()` 良性 `SAWarning` 及 `02-08`/`03-07` 偶发 LLM 引文不匹配降级率。
