# 真实主会回放可靠性与性能修复

2026-12-02，用户已审核批准。实施只在候选 `agent/abc-dev-integration-20261202`；验证通过后才讨论快进本地 `dev`。失败证据与逐调用数据见[统一 dev 集成记录](../tasks/unified-dev-integration.md)。

## 一、问题与证据

同一候选、同一模型（`deepseek/deepseek-flash`）的两后端真实主会回放均 `passed=false`，失败集中在三处：

- **纪要生成超出 600 秒任务预算。** OpenAI 纪要任务 23 次调用合计约 1,106 秒，Dify 16 次调用合计约 650 秒，均在独立终审阶段耗尽预算，未进入纪要抽取与成文。
- **模型输出契约失败被反复重问。** 补录实时任务出现 `MODEL_INVALID_OUTPUT`：模型改写要点名或回显 JSON Schema，传输、JSON 解析和结构校验均成功，业务语义校验拒绝。原实现遇到结构失败会不断拆分、重试，单个要点可能产生多轮请求，进一步放大时延。
- **单 worker 回放放大排队。** 回放脚本只启动一个 `worker.run_one` 循环，而生产配置 `worker_concurrency` 默认为 2；实时轮任务在投递窗口内排队，不能代表生产并发。

这些是容量与输出契约问题，不是 Dify 适配器回归：同模型直连 OpenAI 也复现纪要超时，算法、提示词、金标和评分器相对 `0abd922` 未变。

## 二、目标与边界

目标是让既有业务任务在保留全部校验的前提下，用有界调用完成或明确失败：

- 每个（规则，要点，操作）在一次任务代内最多一次初次请求加一次修复；拆分、回读和嵌套调用共享同一预算。
- 结构失败不得再生成零要点请求；单要点失败直接进入一次定点重问，仍失败则报错，不伪造 `uncovered`。
- 请求使用请求级 Schema，保留 `rule_id`、`point_name` 配对校验，不构造随规则数量膨胀的联合类型。
- 相互独立的窗口、要点和议题并行执行；依赖同一预算或需要稳定调用顺序的步骤保持串行。
- 回放按生产 `worker_concurrency` 启动 worker，并在证据中如实记录并发口径。

不在本方案内：修改业务提示词、覆盖判定、金标、评分器；放宽 180/300/600 秒时限、调用上限或校验；把失败回执改写为成功；用无限重试或跳过验收通过门槛。

## 三、修复设计

### 3.1 有界修复预算

`_findings` 新增共享 `quota`，键为 `(quota_prefix, rule_id, point_name, operation)`：

- 首次请求把键记入 `attempted`；再次请求同一键记入 `repair`；第三次直接抛 `MODEL_INVALID_OUTPUT`（可重试），由 Runtime 的既有重跑机制决定是否换任务代。
- 拆分、格式重问、引文回读和嵌套 `_findings` 都传入同一 `quota` 与 `quota_prefix`，不会因换 key 重置预算。
- 预算检查在模型调用之前；预算耗尽时不产生新的模型请求。

### 3.2 单要点不拆分

`split()` 在规则只有一个要点、或分组后出现空要点列表时返回 `None`。调用方不再把 `None` 当作空结果，而是走原有单要点提醒重问；仍失败则报错。这样结构失败不会变成“零要点请求”，也不会把缺失要点默认为未覆盖。

### 3.3 请求级 Schema

`_schema_for(rules, allow_needs_context=...)` 用 `create_model` 生成只含本次请求要点的 `_Findings` 结构：

- 扫描允许 `covered/uncovered/needs_context`；回读与修复只允许 `covered/uncovered`，避免把“需要上下文”带进最终判定。
- `rule_id`、`point_name` 仍是字符串字段；配对身份由 `_finding_identity` 与 `actual != expected` 校验，重复、缺失或错配都会失败。
- 规则 ID 与要点对作为 `lru_cache` 键，只用于复用 Schema，不进入模型可见字段。

### 3.4 并行边界

- SOP 审查：同一阶段的扫描窗口并行；共享回读仍保持一次调用。结果按窗口原顺序汇总。
- 独立终审：逐点裁决并行，按原顺序写回 `current`，不改变最终组装顺序。
- 纪要起草：议题并行；扫描窗口按原顺序执行到第一个使用修复额度的窗口，其余窗口再并行；修复节点保持串行，确保 `runtime.calls` 顺序和断点恢复稳定。

### 3.5 回放并发

`evals/integration/real_meeting_replay.py` 按 `settings.worker_concurrency` 启动多个 `worker.run_one` 循环，线程池大小为 worker 数加 sender 与 observer。证据中记录实际并发，并注明同一会议的业务任务仍串行，并发只让不同会议并排执行。

## 四、回归与验证

先定向，再全仓，再真实进程链路；每个集成缺陷先补失败回归，再最小修复。新增回归至少覆盖：

- 单要点结构失败不产生零要点请求；
- 同一要点第三次请求被预算拒绝；
- 拆分不丢点、不重叠、不重置预算；
- 技术失败保持缺失/报错，不变成 `uncovered`；
- 并行扫描、起草、终审的结果顺序与串行一致。

```powershell
uv sync --locked
uv lock --check --offline
uv run --no-env-file --locked pytest -q -p no:cacheprovider -rs --tb=short
node --test tools/qa_workbench/*.test.mjs
```

另跑一次性 PostgreSQL 全仓、加载仓库补丁的隔离 PDF 三项、正式 Dockerfile 与隔离 Compose 五场景（两文本后端）、QA 真实 HTTP/SSE，以及两后端真实主会回放。回放仍用真实主会 156 段已确认 ASR 加合成补录 24 段，1 倍速投递，输入预算 64,000 字节、输出上限 32,768 token、单次 180 秒、任务 deadline 600 秒，不为通过测试放宽。

## 五、判定与风险

- 回放中单次模型尝试失败后由既有机制恢复，不算业务任务失败；失败尝试仍完整记录。SOP 合法未覆盖也不等于任务失败。
- 预算收紧会让部分以前靠反复重问“碰巧成功”的请求更早报 `MODEL_INVALID_OUTPUT`。这是如实暴露输出契约问题，不通过放宽预算或改写回执掩盖；若仍失败，按[补录质量诊断方案](2026-12-02-supplement-quality-diagnosis.md)先定位再决定是否修提示词或结构。
- 并行只改变独立调用的发起顺序，不改变证据归属、预算和判定；若出现结果顺序或断点恢复差异，回退对应节点的并行并保留失败回归。
- 本方案通过后仍不自动推送、不晋级 test/prod/main、不部署 18117，来源分支与工作树保留。
