# 任务记录：智能问答片级引用归并与语义切片重构（2026-12-04）

## 背景与根因

1. **零碎引用根因**：知识入库原本即按条款块切分（例如 `2.3.1` 为整块 654 字、`3.1.5.3` 为整块 433 字），`jieba` 仅用于检索分词；碎片化引用源于 `turns.py` 生成模型把同一切片拆成多条子句 `citations`，且 `_document_answer` 按完整 `source` 字典判重，致使同片展开出 6–9 条 `[1]..[9]`。
2. **切片语义破损根因**：`qa_docreader.py` 此前按固定字数下限贪婪装块，导致条款常在子项中间被拦腰截断（如 `3.1.5.4` 与 `3.1.4` 错拼拆散）、续片缺失所属条款标题、大表间夹带 `<80` 字单列横幅或误判图注编号（`1 xxx` / `2 xxx`）清掉章节栈，且 PDF 表格仅按普通 text block 抽取而被竖排打散。

- **分支状态**：当前已交付至 `dev` 与 `test`（内网 `origin`），部署于 `192.168.16.69` 测试环境；`prod` / `main` 与 GitHub 暂保留在 `release-20261204-3`（`ac6f726`），待实机验收确认后再晋级。

## 核心改动

1. **片级溯源归并（`src/preflight_ai/modules/qa/turns.py`、`docs/modules/qa/api.md`）**
   - `PROMPTS['answer']` 明确要求同段由同一 `chunk_id` 多处支撑时仅输出 1 条核心引用，不重复拆句；
   - `_public_chunk` 保留 `_ground_quote` 完整数字/否定词/原文窗严格核验（防幻觉零降级），校验通过后对外回传该切片完整原文；
   - `_document_answer` 按 `chunk_id` 建立首次引用编号映射（1-based），同片跨句、跨段共享同一编号 `[N]`，`done.sources` 按片级去重输出。

2. **语义切片与 PDF 表格重构（`src/preflight_ai/platform/qa_docreader.py`，保持 `chunk_max_chars=1000`）**
   - **条款整块前瞻装片**：先聚合语义逻辑单元，若追加下一完整条款会超出预算则在条款前切分，消除拦腰截断；
   - **短碎片吸收与标题防误判**：吸收 `<80` 字孤立碎片及大表间重复表注横幅；扩展 4 级带冒号小节标题并禁止非 Word 样式的低序号图注/开关项清掉高层章树；
   - **续片原始标题锚点**：超长条款优先在 `（1）`/`（2）` 子项边界切分，以列表子项开头的续片自动在片首补全该条款所属原文上级标题；
   - **PDF 表格还原与缩进缝合**：`_parse_pdf_local` 启用 PyMuPDF `page.find_tables()` 转标准 Markdown 管道表（过滤全空幻影列并去重覆盖区域的文本块），同时修复悬挂缩进带来的行末折字断句。

## 命令与实测结果

1. **全量 QA 与控制台单测（`321 passed, 6 skipped, 0 failed`）**
   - `uv run --no-env-file --locked --isolated pytest --basetemp="C:\Users\15146\.gemini\antigravity\brain\014e6f7a-7c1a-4155-b0fc-d5293aa5d9b6\scratch\pytest_tmp_qa_opt" tests/test_qa_*.py tests/test_unified_qa_backends.py tests/test_console_bff.py -q`
   - 含新增回归：同片多引用合并 `[1]` 且同片含幻觉仍拒斥 `SOURCE_VALIDATION_FAILED`、条款前瞻不截断、超长子项切分保留原标题、重复表注短碎片吸收、PDF 绘线表格转 Markdown 且无重复提取。
2. **`192.168.16.69` 测试服部署与手册 `v3` 重解析激活（镜像 `nanhang-sop-primary:30b5cf0`）**
   - **`doc-098feda6aae5`（DOCX 手册）** `v1 → v3`：`chunks` `775 → 731`，`<80` 字碎片 `20 → 0`，`<120` 字 `30 → 10`，最小片长 `8 → 82`，列表半截开头 `true_mid_list` **`0 / 731`**，`over_1000` **`0`**；
   - **`doc-fea4af6aeccc`（PDF 手册）** `v1 → v3`：`chunks` `25 → 27`，`<80`/`<120` 字碎片均 **`0 / 27`**，最小片长 `57 → 143`，`true_mid_list` **`0 / 27`**，Markdown 表格块 `0 → 16`，`over_1000` **`0`**。
3. **测试服端到端问答实测（`/api/qa/ask` SSE）**
   - **Q1（证件用具与箱包托运，原截图 16 条零碎引用）**：`status=supported`（`uncovered=[]`，修复 `3.1.5.4` 整片完整性后不再误报遗漏），引用收敛为 **`4` 条整片**（`10.54s`）；
   - **Q2（舱门防控策略及手册优先级）**：`status=supported`，返回 **`2` 条整片**（含 Page 3 Markdown 防控表与 Page 1 优先级规则，`5.03s`）；
   - **Q3（6 类核心风险 + 驻外餐补美元标准）**：`status=partially_supported`（准确拦截手册外餐补问题），返回 **`1` 条整片**（`7.06s`）。

## 未验证项与下一步

- **未验证项**：本地 Docker（`nanhang-local-*`）保持停止状态未启动；需要外部 `QA_TEST_DOCREADER_ADDRESS` 的 6 个可选集成用例已跳过。
- **下一步**：请用户在 `http://192.168.16.69:18118`「智能问答 → 知识文档与切片库 / 问答调试与溯源」实机验收 `v3` 切片与问答溯源效果，确认后按单向规则晋级 `prod` / `main` 并同步 GitHub。
