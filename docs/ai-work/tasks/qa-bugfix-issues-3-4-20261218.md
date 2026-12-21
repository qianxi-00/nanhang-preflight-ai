# 智能问答零向量 FAQ 语义检索与短数字+单位召回修复记录（2026-12-18）

## 目标与背景

针对测试环境（`v2.1.0`）登记的两项 P1 算法缺陷（内网 GitLab Issue `#3` / 表格 `20261215_13` 与 Issue `#4` / 表格 `20261216_14`），在**生产无向量模型（Embedding）与无重排序模型（Rerank）**的真实约束下实施零向量最小根因修复（完整保留现有可选 Embedding / Rerank 接口），并在 `192.168.16.69` 开发环境（`28117` / `28118` / `icc_collab_dev`）完成真实大模型端到端复现验收（严格不触碰测试环境 `18117` / `18118`）。

## 根因与修复要点

1. **Issue `#3`（`20261215_13`：FAQ 口语化/局部追问无向量环境下难以命中）**：
   - 新增纯标准库共享模块 [`src/preflight_ai/modules/qa/text_utils.py`](../../../src/preflight_ai/modules/qa/text_utils.py)（保持 `qa_api` / `qa_services` 零重型库导入不变量），扩充系统高频同义词（`离线↔没网/断网/无网`、`asr↔实时转写/语音转写/语音识别`、`补录↔补充会议/补充发言`、`声音↔录音`）与数字+单位提取/边界正则。
   - 在 [`src/preflight_ai/modules/qa/turns.py`](../../../src/preflight_ai/modules/qa/turns.py) 中：对 FAQ 问题与答案做 HTML 实体反转义（修复业务端 `&quot;` / `&rarr;`）；无向量模式下启用词法同义词桥接（有向量时保持既有向量正召回路径不变）；**整问未命中 FAQ 时，将启用 FAQ 正文纳入检索证据池做精准抽取与引文核验**（返回 `FaqSource`，同时保留冲突重复问法排除与小规模 FAQ 空稿二轮兜底）。
   - 同步更新契约三件套 [`docs/modules/qa/openapi.json`](../../modules/qa/openapi.json)、[`docs/modules/qa/api.md`](../../modules/qa/api.md)、[`docs/modules/qa/design.md`](../../modules/qa/design.md)（`supported` / `partially_supported` 放行 `FaqSource` 与 `DocumentSource` 混合来源）。
2. **Issue `#4`（`20261216_14`：相同短词提问跨会话召回不稳定）**：
   - 在 [`src/preflight_ai/platform/qa_index_store.py`](../../../src/preflight_ai/platform/qa_index_store.py) 的 `_bm25_rank` 中允许数字前缀词组进入 `phrase_pairs`，新增边界安全的 `<数字><单位>` 精确匹配加权（排除 `14小时` / `21小时` / `（1）...14小时` 等伪共现），纯 `<数字><单位>` 短问命中精确片段时过滤伪共现噪声（L1 温缓存与 L2 DB 倒排一致生效，已有文档无需重传重索引）。
   - 在 [`src/preflight_ai/modules/qa/knowledge.py`](../../../src/preflight_ai/modules/qa/knowledge.py) 中，纯 `<数字><单位>` 查询跳过同章节邻居回填，并收紧 [`turns.py`](../../../src/preflight_ai/modules/qa/turns.py) 的改写与作答提示词（独立无指代短词覆盖全部直接匹配条款、不受无关历史偏移；借鉴 SAG2 轻量二轮缺口检索改写）。

## 验证命令与结果

- **回归与契约单测（TDD 红→绿）**：
  - [`tests/test_qa_bugfix_issues_3_4.py`](../../../tests/test_qa_bugfix_issues_3_4.py)：修复前 `6 failed` → 修复后 `6 passed`
  - `uv run --locked pytest -q tests/test_bug_triage.py tests/test_console_asr.py tests/test_qa_bugfix_issues_3_4.py tests/test_qa_api_contract.py tests/test_qa_turns.py` → **`103 passed, 0 failed`**
  - 全量 QA 套件（`test_qa_*` + `test_v200_qa_*` + `test_v202_qa_*` + `test_v200_fix2_opt.py`）→ **`336 passed, 4 skipped, 0 failed`**
  - `node tools/test_console/web_test.mjs` → **`38 passed, 0 failed`**
- **`192.168.16.69` 开发环境（`28117`/`28118`）真实模型端到端复现（`nanhang-sop-primary:dev-qa-fix-3-4`）**：
  - 6/6 开发容器 `Up (healthy)`、`restarts=0`；测试环境 `nanhang-sop-v07`（`18117`/`18118`）镜像与运行状态零触碰。
  - Issue `#3`（7 组合成场景）：HTML 实体原问 `faq_answered`、同义问法 `没网还能用问答吗` `faq_answered`、口语局部追问/`asr`/子问/零词面重叠追问全部精准抽取并返回 `FaqSource`、域外问题拒答 `unsupported`（0 幻觉）。
  - Issue `#4`（3 组跨会话含干扰历史对比 `1小时`）：3/3 稳定返回 `partially_supported`，同时召回两份文档全部直接匹配条款且零 `14小时`/`70小时` 伪共现噪声。

## 二、2026-12-21 通用根因加固（方案 B 前置 LLM FAQ 路由、同题同答去重与跨会话历史隔离）

结合测试表第 39 行（`20261218_38`）、第 45 行（`20261218_44`）及第 14/15 行的通用根因深审，消除小样本个例天花板，保持未来接入向量模型时零代码无损切换：

1. **同题同答规范去重 + 管理标签前缀（第 39 行 `20261218_38`）**：
   - [`turns.py`](../../../src/preflight_ai/modules/qa/turns.py) 新增 `_partition_faqs()`：对归一化问题且归一化答案完全一致的重复 FAQ 规范去重为 1 条（确定性取最小 `faq_id`），彻底消除测试库重复导入导致的 18 组同题同答自相屏蔽；对“同题不同答”仍严格保留冲突拒绝护栏。
   - `PROMPTS['faq_match']` 明确 `【...】` 等管理分类前缀不影响核心语义判定，并在候选中透传非空 `keywords`。
2. **方案 B 无向量前置全量 LLM FAQ 路由（第 14 行 `20261215_13` 通用根因）**：
   - 当无向量模型（`embed is None`）且去重启用 FAQ `<= 80` 条时，`_faq_candidates()` 按词法相关度置顶后将全部去重 FAQ 直接交给 `faq_match` LLM 语义精判（与文档检索并发投机执行），并支持在非整问同义时通过 `related_faq_ids` 把关联 FAQ 正文直接注入检索证据池；超过 80 条或即将 `unsupported` 时由 `_rescue_faq_from_catalog()` 兜底。
   - 当后续配置 `QA_EMBEDDING_BASE_URL`（`embed is not None`）时，自动无损切回异步预计算向量 + 余弦正召回（`>= 0.55`）Top-8 粗筛 + LLM 精判，零代码改动。
3. **跨会话无关历史隔离 + 中英数字单位等价 + 多文档防饿死配额（第 15 行 `20261216_14` 通用根因）**：
   - [`turns.py`](../../../src/preflight_ai/modules/qa/turns.py) 新增 `_effective_history()`：仅对含指代词、隐式追问、简短省略疑问句（如 `有效期多久？`、`超时了会怎样？`）或与近期历史共享特异主题词的提问保留会话历史；所有独立短词（如 `1小时`、`一小时`、`颠簸`、`充电宝`）和无关新主题自动隔离历史，使脏/净会话输入字节级一致。
   - [`text_utils.py`](../../../src/preflight_ai/modules/qa/text_utils.py) 扩展边界安全的中文小数字（1–10）+ 多字单位（`一小时`/`两公斤` 等）与阿拉伯数字双向等价（拦截 `十一小时`/`14小时`）。
   - [`knowledge.py`](../../../src/preflight_ai/modules/qa/knowledge.py) 在 `_diversify_and_backfill_lexical()` 新增尾分锚定多文档防饿死保护，避免两本大手册平分 `top_k` 或单块标题加权虚高时挤掉其余文档强命中。
4. **第 45 行（`20261218_44`）只读实库定界结论**：
   - 核验 `icc_collab_test` 业务表（`icc_qa_document`、`icc_qa_sync_outbox`）与算法表/日志证实：业务在 `15:51:19` 删除文档写入 outbox，测试在 `15:51:27`（早于 outbox 15 秒轮询下发 6 秒）发起查询；`15:51:33.335` 收到 `delete v8` 后算法 `51.3ms` 内完成逻辑删除并将文档移出 `active_scope_query()`，算法侧无缺陷（已同步建议后端删除后即时推送并排查 `deleted=1` 行 `sync_status=PENDING` 回写问题）。

### 二轮验证命令与结果

- **本地全量门禁**：
  - 全量 QA 套件（28 文件，排除依赖 WSL `bash.exe` 的 1 条脚本单测）：**`359 passed, 4 skipped, 0 failed`**（含新增 5 条通用根因单测、`test_qa_recall_eval.py` L1==L2、`test_v200_qa_runtime.py` 零重型库导入与向量单飞锁）
  - `node tools/test_console/web_test.mjs` → **`38 passed, 0 failed`**
- **`192.168.16.69` 开发环境（`28117`/`28118`，`nanhang-sop-primary:dev-qa-planb`）19 项真模验收**：
  - 26 条启用 FAQ（含第 39 行重复同答对）下：第 39 行 `faq_answered`、第 14 行零词面重叠追问（`关掉界面再进来...`、`按下按钮后...`、`点开始以后...`、`asr`、`没网还能用问答吗`）全命中、域外天气问题 `unsupported`（0 幻觉）；第 15 行 `1小时`/`一小时`/非数字短词 `颠簸` 跨净/脏会话来源 100% 一致；省略追问 `超时了会怎样？` 正确继承上下文。

## 未验证项与下一步

1. **业务 H5 前端渲染核对**：确认业务端 H5 在 `supported` / `partially_supported` 状态下正确展示 `sources[].type == "faq"` 引用来源。
2. **测试环境（`18117`/`18118`）升级验收**：按用户确认单向合入 `dev → test` 并升级 `192.168.16.69` `nanhang-sop-v07`，在测试环境复测第 14、15、39 行及全服务健康探针。
