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

## 未验证项与下一步

1. **业务 H5 前端渲染核对**：确认业务端 H5 在 `supported` / `partially_supported` 状态下正确展示 `sources[].type == "faq"` 引用来源。
2. **晋级测试环境（待人工排期）**：本次仅提交并推送 `dev`（以及同步本地既有 `test` @ `v2.1.0`），测试环境 `192.168.16.69:18117`/`18118` 未升级；待人工确认后单向合入 `test`、升级 `18117`/`18118` 并由测试复测关单 `#3`、`#4`。
