# 静态 SOP 覆盖率批量评测（43 场）

日期：2026-11-23。状态：离线实现与测试完成；已在 `音频/0919-剪辑版（按会议）/1` 的真实转写和真实模型上跑通全流程；43 场转写尚未齐。

## 目标与边界

- 目标：对约 43 场真实航前会转写，按 [静态SOP.json](../../静态SOP.json) 的 13 条启用规则、43 个识别要点（12 条 `all`、1 条 `any`）批量判定覆盖率，并留下可回查的原文证据。
- 边界：只做“发言是否覆盖规则要点”的语义判定，不判现场动作是否真实发生，不做合规认证或放行结论。
- 代码位置：本仓库 `tools/sop_coverage/`（离线评测工具），不改 `src/`、正式接口、契约和数据库迁移。
- 真实转写与模型密钥不进仓库：转写放 `transcripts/`（已忽略）或仓库外；模型配置放仓库根 `.env`（已忽略）。

## 判定流程

每场会议最多 28–29 次模型调用；并发按模型能力设置（`--concurrency` 或 `SOP_COVERAGE_CONCURRENCY`），不设固定上限。

| 阶段 | 次数 | 作用 |
| --- | --- | --- |
| Stage 0 | 1 | ASR 术语校订：只输出可疑字词的还原建议，不改写原文 |
| A 初审 | 13（逐规则） | 结合规则、提示词、hints、术语表、ASR 注记判 43 个要点 |
| B 复核 | 13（逐规则） | 对 A 的结论逐点复核，允许维持或推翻 |
| C 召回 | 1 | 把 A/B 合并后仍未命中的要点集中做一次全场检索 |
| D 终裁 | 0–1 | 只对 A/B 分歧和 C 候选做终裁，每场最多 5 个要点 |

- 合并规则：B 与 A 一致即采纳；不一致先看 D；C 只在 A/B 都未命中且无 D 时兜底；单边失败标 `unverified`，两边都失败标 `failed`。
- 规则状态：`covered` / `uncovered` / `not_applicable` / `judge_failed`；要点状态：`hit` / `miss` / `not_applicable` / `failed`。
- 覆盖率同时给两套分母：13 条全量、剔除不适用规则后的适用分母；要点同理。
- `not_applicable` 从严：只有会议中明确说明“本班没有党员”等条件不成立时才可用；完全没提按未覆盖处理。

## 提示词设计

- 系统提示词：[prompts.py](C:/Users/15146/Job%20Coding/NanHang/tools/sop_coverage/prompts.py) 中的 `SYSTEM_STAGE0/A/B/C/D`。
- 每条规则的实际判定口径直接取 `静态SOP.json` 的 `recognitionPrompt`，不另造标准；hints 只补充检索线索（anchors/excludes/aliases），不扩大或缩小规则。
- ASR 语义还原写在系统提示中：同音/近音/形近字按上下文还原（如“登录数/测酒数”→酒测数、“仓门”→舱门、“登机包”→登机牌），专业术语和缩写按语义匹配，数字/时间允许格式差异，跨段问答可合并理解；语义还原只写进 `reason`，引文必须逐字原文。
- 泛泛提醒不算覆盖：“注意安全”“注意形象”“提升服务质量”“大家注意身体”均不构成命中；只出现主题词（“舱门”“锂电池”）也不算。
- 引文校验：`seq` 必须存在，引文去空白后不少于 4 字且必须是对应段落原文的连续子串；不通过则由程序回填错误并重试，最多 3 次。
- 术语表：[glossary.json](C:/Users/15146/Job%20Coding/NanHang/tools/sop_coverage/glossary.json)，40 个航前常用术语及其常见 ASR 误差，供 Stage 0 与 A/B 参考。

## 实现清单

- `models.py`、`config.py`、`transcripts.py`、`rules.py`：领域模型、配置、转写解析（兼容带时间戳与“发言人N:”两种格式）、SOP 校验。
- `prompts.py`、`hints.json`、`glossary.json`：五阶段系统提示、消息组装、提示词指纹、ASR 注记过滤。
- `judge.py`：OpenAI 兼容 HTTP 客户端（`{base}/v1/chat/completions`，`temperature=0`，JSON 模式，400 时自动降级）、结构校验、引文校验、缓存与重试；启动时修正 `NO_PROXY` 中的 `[::1]` 写法，避免 httpx 把所有请求判成 `InvalidURL`。
- `merge.py`：A/B/C/D 确定性合并、状态判定、指标统计。
- `pipeline.py`：并发调度、阶段产物落盘、失败隔离、断点续跑、`run.json`。
- `report.py`：`report.xlsx`（9 张表：总览、规则矩阵、要点矩阵、规则统计、要点统计、缺项明细、证据、阶段统计、异常）+ `summary.md`。
- `cli.py`：`validate-sop`、`preview`、`run`、`report`、`compare` 五个子命令。
- 测试：`tests/test_sop_coverage_*.py` 与 `tests/conftest.py`，全部离线，用假客户端覆盖正常、失败隔离和缓存续跑。
- 对照样本：`fixtures/9-19_manual.json` 保存此前对 9-19 转写的人工结论（6/13 规则、6/12 适用、31/43 要点、31/40 适用），供 `compare` 使用。

## 运行方式

- 转写来源：`音频/{0910,0911,0917,0919}-剪辑版（按会议）/<场次>/transcript.txt`。每场目录还含同场 MP3、`asr_result.json`、`task.json`；`transcript.txt` 头部是元数据，正文分“转写全文”和“分句”两段，分句行形如 `[00:00:09.24-00:00:10.10] Speaker0: 文本`。
- 场次 ID：通用文件名（`transcript.txt` 等）用父目录名；`0919/1` → `0919-1`，`0910-1` 保持原名。不同批次目录重复出现同名场次时，运行前直接报错。
- 头部“分句数量”与解析出的段数不一致时拒绝该文件，避免截断转写被当成完整会议。

```bash
# 1. 离线校验 SOP、hints、术语表
uv run python -m tools.sop_coverage.cli validate-sop

# 2. 打印某场某规则的完整提示词（不调用模型）
uv run python -m tools.sop_coverage.cli preview \
  --transcript "音频/0919-剪辑版（按会议）/1/transcript.txt" --stage a --rule sop-base-02

# 3. 先跑一场真实会议
uv run python -m tools.sop_coverage.cli run \
  --transcripts "音频/0919-剪辑版（按会议）/1" --out runtime/sop_coverage/pilot --limit 1

# 4. 与 9-19 人工结论对照（仅适用于同一段切分转写，0919 批次剪辑不含该切分）
uv run python -m tools.sop_coverage.cli compare --run runtime/sop_coverage/pilot

# 5. 全量：默认递归扫描仓库下 `音频/`；跳过 5 场稀疏会议
uv run python -m tools.sop_coverage.cli run \
  --out runtime/sop_coverage/full_20261123 \
  --exclude "0919-4,0919-6,0919-37" \
  --exclude "0919-27（疑似无）,0919-29（疑似无）" \
  --concurrency 100
```

- 断点续跑按 (stage, system prompt, payload, model) 指纹缓存；同输入重跑不再调用模型。
- 单规则失败不影响整场：失败规则标 `judge_failed` 并进入“异常”表，其余规则照常合并。
- 每场结果同时写回该场转写目录：`sop_coverage.json`（完整判定）与 `sop_coverage.md`（规则/要点/证据），聚合报告仍放在 `--out` 目录；用 `--no-meeting-artifacts` 关闭。
- 5 场内容稀疏的会议（0919/4、0919/6、0919/27（疑似无）、0919/29（疑似无）、0919/37）用 `--exclude` 跳过，不纳入分母。

## 验证记录

- `uv run pytest -q`：68 passed（含原有测试与本工具 7 个测试模块）。
- `uv run python -m tools.sop_coverage.cli validate-sop`：13 条规则、43 个要点、1 条 any、13 条 hints、40 个术语。
- `preview` 已在 `evals/9-19_13m55s-36m35s/transcript.txt` 上打印完整 system + user JSON，结构与证据规则符合设计。
- 用本地假 OpenAI 端点对同一转写跑通 CLI 全链路：27 次调用（1+13+13）、13/13 规则、43/43 要点、9 张表报告与 summary 均生成。该结果只证明管线连通，不代表模型质量。
- 未调用任何真实模型；未读取或提交真实转写原文。

## 未验证项与下一步

1. 真实模型质量未验证：hints 和系统提示目前只经过结构与契约测试，需用 1–2 场真实转写试跑，再用 `compare` 对照 9-19 人工结论，检查规则级差异是否在可接受范围（`compare` 默认阈值 2 条）。
2. 43 场转写尚未提供；批次格式确认后先跑 `--limit 2`，抽查“证据”表引文是否逐字可回查，再跑全量。
3. Stage 0 的术语校订效果、D 阶段 5 点上限是否够用，需要真实输出后再调；当前不预先增加调用次数。
4. 真实评测与人工盲标是两件事：本工具输出的是模型判定，不能替代业务对 43 个要点的盲标结论。

## 注意

- 工作区中 `docs/ai-work/README.md`、`.env.example` 等文件在本任务开始前已有未提交改动，本次只新增文件；不把既有改动混入提交。
- 真实转写、`.env`、`runtime/` 产物均被 `.gitignore` 忽略，不要提交。
