# ABC 统一 dev 集成与验收记录

2026-12-02，用户批准[实施方案](../plans/2026-12-02-unified-dev-integration.md)。本记录逐阶段追加真实结果，未执行的不记通过。

## 状态

- [x] 复核 dev 与 A/B/C 锁定 SHA、已跟踪文件干净、Git 身份。
- [x] 通过 Orca 从锁定 dev 创建 `agent/abc-dev-integration-20261202`，计划落盘。
- [x] B：SOP/纪要合并及定向验证。
- [x] A：QA 合并、共享层整合及定向验证。
- [x] C：Dify 合并、双后端组合及定向验证。
- [x] 全仓、PG、PDF、Node、契约及独立审查。
- [x] 正式镜像双后端/QA HTTP 隔离验收。
- [x] 两后端真实主会 1 倍速回放、QA 实模及详细报告。
- [ ] 全部门槛通过后快进本地 dev，或保留候选和失败诊断（未通过：纪要生成两后端均失败，dev 未更新）。

## 接手与隔离

锁定 SHA 见方案，2026-12-02 20:50 +08:00 再次通过 `git worktree list --porcelain` 核实。根及三来源已跟踪文件均干净；根 `.dsh-ops/`、来源未跟踪缓存保留。Git 身份为现有 `Cao Ke <1964055097@qq.com>`，未修改。

Orca 新候选路径：`C:/Users/15146/orca/workspaces/NanHang/abc-dev-integration-20261202`。基线 `0abd922138c54fa5ceecd7815591246d414fbf83`。本地 dev、来源、test/prod/main 暂未移动。来源历史测试不当作本次结果；未启动真实模型。

## 集成记录

### 基线与 B

计划提交 `1f91e4b`；`uv sync --locked` 成功，基线 `tests/test_sop_v07_model.py` **4 passed**。以 SHA `3eec192e984ba707aaa3b000bdad2df8fb367f03` 合并，只有索引与 SOP runbook 文本冲突：保留 dev 的凭证台账、18128/18129 已停用说明和部署入口，再接入 B 的接收器校验、内部重跑、安全日志、排障及隔离 Compose 验收说明。不恢复旧的运行中候选端口描述。

第一次定向命令因 basetemp 父目录未建立，**19 passed / 56 setup errors**（`FileNotFoundError: [WinError 3]`），属于 runner 配置错误，未记通过。建立忽略目录 `.runtime/abc-integration/` 后复跑：

```powershell
uv run --no-env-file --locked pytest tests/test_sop_v07_model.py tests/test_sop_model_telemetry.py tests/test_sop_minutes_semantic_rerun.py tests/test_sop_v08_rerun.py tests/test_sop_local_deadline.py tests/test_sop_sender_operations.py tests/test_sop_settlement_invariants.py -q -p no:cacheprovider --basetemp .runtime/abc-integration/b-targeted --tb=short -rs
```

结果 **64 passed / 11 skipped，18.03s**；11 项为未配专用 PG 的显式门禁，后续必须补跑。日志 `.runtime/abc-integration/b-targeted.log`。B 合并提交 `080a92b`。

### A 与共享调用层

以 SHA `813f2f82eb0375c62e30322e6c5a508c36f38b5d` 合并。保留 A 的 AsyncClient factory、可取消请求、总预算、慢 DNS 隔离，合入 B 的 ContextVar、usage/耗时/诊断及 status/Retry-After。保留双方模型测试；将 B 的遥测注入接缝迁移到 A 的异步 factory，不加同步兼容层。迁移前实跑 **5 failed / 18 passed**，失败为 `unexpected keyword argument 'http_client'`，日志 `a-red.log`。

文档保留已核实的 18117 同端口 HTTP/HTTPS 发布事实；A 的旧服务器快照仅作历史参考，不当成当前状态。QA 的新设计、迁移、独立向量服务说明并入。

```powershell
uv run --no-env-file --locked pytest tests/test_sop_v07_model.py tests/test_sop_model_telemetry.py tests/test_qa_http.py tests/test_qa_v08_worker.py tests/test_qa_provider.py tests/test_qa_turns.py tests/test_qa_v08_gate.py -q -p no:cacheprovider --basetemp .runtime/abc-integration/a-targeted --tb=short -rs
```

结果 **65 passed，8.07s**，日志 `a-targeted.log`。此前误用不存在的 `tests/test_qa_worker.py` 的命令未运行任何测试，不记结果。A 合并提交 `10de92d`。

### C 冲突整合与回归

以 SHA `b81b56bb47e524341f83431c01238fdb07d0f088` 合并。工厂新增测试红测 **5 failed / 1 passed**，证实旧同步注入不兼容 A；按批准的双接缝修正工厂。保持 A QA 装配及独立 embedding/rerank，去掉 C 旧禁用条件；评测守卫同时保留异步工厂和 Dify 目的地/版本/profile 校验。

首次联合定向 **377 passed / 18 failed，47.33s**，日志 `c-targeted.log`：11 项为旧 C 假定失败立即终态而 B 已新增有限内部重跑；2 项为默认传输重试由 2 增至 4；5 项为 QA mock 的旧注入/serve 参数与旧 embedding 禁令。现已迁移至实际组合语义：验证重跑仍保持冻结绑定并最终唯一失败、按五次传输尝试验证、不放宽业务校验。该失败轮原样保留。

后续定向结果：

| 范围 | 本次结果 |
|---|---|
| 双接缝工厂、Dify、预算、工具、目的地守卫、SOP 绑定、OpenAI、遥测 | 326 passed，17.11s |
| QA 接缝迁移及两后端 × 四检索组合、独立服务故障、smoke 检查 | 83 passed，43.17s |
| 双协议合成网关新增回归 | 26 passed，14.21s；扩展定向 213 passed，28.16s |
| 一次性 PostgreSQL、补丁 PDF、通知、纪要恢复等组件定向 | 37 passed，93.57s，无跳过 |

### 首轮全仓与组件门禁

```powershell
uv lock --check --offline
uv run --no-env-file --locked pytest -q -p no:cacheprovider -rs --tb=short --basetemp .runtime/abc-integration/full-default
uv run --no-env-file --locked python -m evals.integration.components --weknora-source C:/Users/15146/AppData/Local/Temp/nanhang-weknora-v0.9.1-smoke --output .runtime/abc-integration/full-postgres-pdf -- .venv/Scripts/python.exe -m pytest -q -p no:cacheprovider -rs --tb=short --basetemp .runtime/abc-integration/full-postgres-pdf/pytest
node --test tools/qa_workbench/*.test.mjs
```

- 默认全仓 **1259 passed / 27 skipped，155.87s**，日志 `full-default.log`。跳过项为 PG/PDF 显式门禁。
- 一次性 PG + 补丁 PDF 全仓 **1285 passed / 1 skipped，281.65s**，日志 `full-postgres-pdf/run.log`。唯一跳过 `test_qa_v08_migration.py:291` 是仅适用 SQLite 的 CLI 目标检查，已在默认全仓执行；PG/PDF 门禁全部实跑。
- 解析器从 WeKnora 锁定提交 `71c32af9273482e0dad013d0e3bea2f4d719516c` 取文件、应用仓库补丁并只读挂载；实际文件 SHA-256 `0d33968857caa44540517b25f983138dd54d51b4b7f57ada3cf62227285508a5`。初次应用因 Windows CRLF 报 `corrupt patch`，使用 LF 临时副本后完成，不修改来源或现有解析服务。
- Node **18 passed**；两个正式 OpenAPI 文件校验有效；`uv lock --check --offline` 成功。
- Windows CRLF 差异检查使用 `git -c core.whitespace=cr-at-eol diff --check`，避免把行末 CR 当作新增尾随空格。
- 当前共享生产层独立 Spec 只读审查未发现确定 P0/P1/P2；尚不等于最终提交或新验收工具审查完成。

以上全仓发生在随后新增的本地 TLS 工具测试前；最终候选仍需按实际文件集合复核。本机 OpenAI 原配置为回环 HTTP，评测守卫仍要求 HTTPS：新增仅转发到原回环地址的隔离 TLS 辅助工具，不放宽守卫、不改真实上游或调用参数。缺失工具红测为 ImportError，补齐后 **5 passed，1.76s**，验证禁止非回环/歧义地址、原请求与 429 响应透传且不重试。尚未因此调用真实模型。

### 提交后复核与正式进程链路

C 合并及验收工具提交为 `aec469b`。提交后默认全仓 **1268 passed / 27 skipped，171.84s**，日志 `full-committed.log`；无失败。此前 1259 的数字属于提交前文件集合，不作为最终结果。

正式 Dockerfile + 隔离 Compose（本地假网关，五场景：全覆盖、跳过补录、含补录、重启恢复、持久失败）两种文本协议分别执行：

| 后端 | 结果 | 镜像 |
|---|---|---|
| OpenAI | `result=passed`，五场景均 passed | `sha256:fb82b7325783…` |
| Dify workflow | `result=passed`，五场景均 passed | 重新构建后执行 |

QA 合成资料实模 HTTP 检查（一次性回环 PostgreSQL、随机 schema、串行 `--parallel 1`、逐调用证据）：

| 后端 | 结果 | 业务调用 | 模型 HTTP | tokens | 峰值并发 |
|---|---|---|---:|---:|---:|
| OpenAI | passed | 8 | 9 | 5,412 | 1 |
| Dify workflow | passed | 8 | 11 | 5,499 | 1 |

覆盖 FAQ、文档推送/下载、逐字引文、unsupported、改名、替换、停用、删除、历史重放；Embedding/Reranker 未配置，故未启用对应分支，不能据此声明向量检索通过。

第一次 QA 冒烟因驱动脚本未注入 `qa_database_url` 而落到默认 SQLite 文件，Dify 轮出现“版本已有其他内容”；这是验收脚本缺陷，不是产品缺陷。已改为一次性 PostgreSQL 后重跑两后端并通过；默认 SQLite 文件已删除，未提交。

另外记录两项环境事实：

- `uv run` 启动的子进程在本机偶尔无法访问 Docker Desktop 命名管道（`permission denied ... npipe:////./pipe/dockerDesktopLinuxEngine`），而同一命令在 shell 或 `.venv/Scripts/python.exe` 下正常。验收驱动改用 `.venv` 解释器执行，未修改产品代码。
- OpenAI 后端生产适配器没有自定义 CA 设置，评测入口要求 HTTPS 且必须与批准地址完全一致；本地回环 HTTP 网关只能经上述隔离 TLS 转发测试。生产若使用私有 CA 的 HTTPS 端点，需要另加配置，本次不实现。

## 真实主会 1 倍速回放（两后端）

同一候选、同一素材：真实主会 156 段已确认 ASR + 合成补录 24 段，13 条规则 / 43 要点；规则与锁定基线 `0abd922:docs/静态SOP.json` 逐字比对一致。按原时间戳 1 倍速投递，主会 3 段/批、补录 2 段/批，投递与结果观察分开。输入预算 64,000 UTF-8 字节、输出上限 32,768 token、单次 timeout 180 秒、纪要 deadline 600 秒、`V08_FINAL_RERUNS=1`，未为通过测试放宽任何值。OpenAI 经仅回环 TLS 转发到原本机网关；Dify 使用已发布 workflow `62a40000-d6e4-46ba-8647-0b655dc56965`、profile `nanhang-local-json-v2`。两后端模型别名均为 `deepseek/deepseek-flash`，执行前已用合成请求确认配置一致。

| 指标 | OpenAI | Dify workflow |
|---|---|---:|
| 结果 | `completed=true`、`passed=false` | `completed=true`、`passed=false` |
| 业务调用 / 模型 HTTP / 探测 | 94 / 95 / 1 | 89 / 92 / 3 |
| 已知 tokens | 1,071,231（不完整） | 1,072,035（不完整） |
| 回放耗时 | 2,654.8 s | 2,154.4 s |
| 主会终审 | succeeded | succeeded |
| 补录终审 | succeeded | succeeded |
| 纪要生成 | failed / TASK_DEADLINE | failed / MODEL_INVALID_OUTPUT |

实时轮与补录轮的业务失败（均保留，不改写）：

| 类型 | OpenAI | Dify |
|---|---:|---:|
| 实时轮 succeeded | 4 | 4 |
| 实时轮 MODEL_INVALID_OUTPUT | 2 | 3 |
| 实时轮 TASK_DEADLINE | 2 | 1 |
| 补录轮 MODEL_INVALID_OUTPUT | 2 | 2 |

失败分类与依据：

- **纪要超时是容量问题，不是适配器回归。** OpenAI 纪要任务 23 次调用合计 1,106 秒，deadline 600 秒，单次最长 140 秒；Dify 16 次调用合计 650 秒。两后端在同一模型上都无法在 600 秒内完成，说明 deadline 与当前模型延迟不匹配。
- **MODEL_INVALID_OUTPUT 是模型输出契约问题。** Dify 纪要失败调用 HTTP 200、33 秒返回，但 `outputs.text` 开头是 JSON Schema 本身（`{"$defs": ...`）而不是要点结论；实时/补录的同类失败此前已离线确定性复现（模型改写要点名）。传输、JSON 解析和结构校验均通过，业务语义校验拒绝，属既有质量缺陷类别。
- **不是本次集成引入。** 上一轮 Dify 分支回放已记录同样的纪要 `TASK_DEADLINE`（600,067 ms）与补录 `MODEL_INVALID_OUTPUT`，见 `docs/ai-work/tasks/dify-real-meeting-acceptance.md`；本次两后端对照进一步表明与文本后端无关。
- **OpenAI 回放的代码稳定性检查失败（如实保留）。** 回放期间候选工作树新增了两个跟踪文件提交（`7244de4` 文档、`634207d` 测试可移植性修复），HEAD 从冻结的 `aec469b` 前移，`candidate_code_unchanged` 因此判失败。按 git 树哈希复核，`src/`、`evals/`、`pyproject.toml`、`uv.lock`、`docs/静态SOP.json` 在 `aec469b` 与 `634207d` 完全相同，差异只有 `docs/ai-work/tasks/unified-dev-integration.md` 与 `tests/test_unified_replay.py`；该检查仍记为失败，不改为通过。只读 Standards 审查 Agent 报告全程未修改文件、未运行测试，审查结束时 HEAD 为 `7244de4`，因此不把这两个提交归到它名下。Dify 回放期间工作树未变动，同一检查通过。

逐调用证据：`runtime/abc-replay-openai/`、`runtime/abc-replay-dify/` 下的 `report.json`、`report.html`、`evidence.json`、`inputs.json`、`database.sql`；含完整 System/User、Schema、原始响应、校验结果、客户端与 HTTP 耗时、tokens、结束原因、重试/重跑关联；未知指标为 null，超时用量不记零。报告只在本地 runtime，未进入 Git 或对话。

## 合入判定

按批准方案的门槛，**本地 dev 不更新**。候选 `agent/abc-dev-integration-20261202`（`634207d`）保留，来源分支与工作树保留；未推送、未晋级 test/prod/main、未部署 18117。

需要另行决策的事项：

1. 纪要 deadline 与调用规模的容量评估（两后端同模型均超时）。
2. 模型输出契约质量修复（Schema 回显、要点名改写），按 `plans/2026-12-02-supplement-quality-diagnosis.md` 先方案后改动。
3. 实时轮在单 worker、1 倍速下的排队超时，需要确认生产并发配置是否足够。
4. 若要一份无 HEAD 变动瑕疵的 OpenAI 回放，可在稳定提交上重跑一轮。

## 回放可靠性修复后的两后端复跑（2026-12-03）

按[回放可靠性修复方案](../plans/2026-12-02-replay-reliability-repair.md)提交 `e589aea`：每个（规则，要点，操作）最多一次初次请求加一次修复，单要点失败不再拆分，扫描/起草/逐点裁决并行，回放按 `worker_concurrency=2` 运行。工作树在回放期间保持干净，`candidate_code_unchanged` 通过。

同一素材、同一模型（`deepseek/deepseek-flash`）、同一冻结配置（输入 64,000 字节、输出 32,768 token、单次 180 秒、任务 deadline 600 秒、`V08_FINAL_RERUNS=1`），两后端各跑一轮：

| 指标 | OpenAI | Dify workflow |
|---|---:|---:|
| 结果 | `completed=true`、`passed=false` | `completed=true`、`passed=false` |
| 业务调用 / 模型 HTTP / 探测 | 112 / 113 / 1 | 101 / 104 / 3 |
| 已知 tokens | 1,214,963（不完整） | 1,165,104（不完整） |
| 回放耗时 | 2,877.8 s | 3,028.6 s |
| 纪要任务第 1 次尝试 | `TASK_DEADLINE`（28 次调用） | `TASK_DEADLINE`（35 次调用） |
| 纪要任务第 2 次尝试 | `MODEL_OUTPUT_LIMIT`（20 次调用） | `MODEL_OUTPUT_LIMIT` |

失败点相同：第 2 次尝试都卡在 `minutes/v08/aligned-3/rerun/1/scan/0/0`。OpenAI 该次调用 166.2 秒、`finish_reason=length`、completion 32,768 token，其中 reasoning 29,777 token，JSON 正文约 8,137 字符；Dify 同一调用先两次 180 秒超时，第三次 173.2 秒后 `finish_reason=length`、completion 32,768 token。两后端同模型、同请求、同上限，说明这不是适配器差异。

修复的效果和边界：

- 修复确实把流程推进了：上一轮 OpenAI 纪要任务 23 次调用全部耗在独立终审、未进入纪要；本轮重跑完成了剩余 19 个终审逐点裁决并进入纪要扫描。Dify 上一轮在补录阶段 `MODEL_INVALID_OUTPUT`，本轮同样进入纪要扫描。
- 失败分类是**容量与输出契约**，不是集成回归：提示词、判定逻辑、金标和评分器相对 `0abd922` 未变；适配器如实把 `finish_reason=length` 映射为 `MODEL_OUTPUT_LIMIT`，没有重试掩盖。
- 仍不能在 600 秒内完成：第 1 次尝试的独立终审在 deadline 前只发起了 4 个逐点裁决，其中 3 个因剩余预算超时；第 2 次尝试用并行完成其余 19 个后才进入纪要扫描，此时已接近上限；即使扫描通过，后续纪要起草/修复的时间也不足。
- 扫描请求的输出上限被 reasoning 占用：32,768 token 中约 29,777 是 reasoning，只剩约 3,000 token 给 JSON；同一窗口在两次后端都触发同一上限。

证据目录（本地、未入 Git）：`runtime/abc-replay-openai-reliability/`、`runtime/abc-replay-dify-reliability/` 下的 `report.json`、`report.html`、`evidence.json`、`inputs.json`、`database.sql`、`database-snapshot.json`。逐调用含完整 System/User、Schema、原始响应、校验结果、客户端与 HTTP 耗时、tokens、结束原因；未知用量为 null。

按批准门槛，**本地 `dev` 仍不更新**，候选 `agent/abc-dev-integration-20261202`（`e589aea`）保留；未推送、未晋级、未部署 18117。下一步需要用户在以下方向中裁决，均超出本轮“不改提示词/算法判断/时限”的授权：

1. 按输出预算拆分纪要扫描（以及起草）请求，减少单次 reasoning 与 JSON 体积；需要单独评审和回归。
2. 调整任务 deadline 或内部重跑次数，让第 3 次尝试复用已缓存的终审结果；属于配置放宽，需要用户批准。
3. 提高输出上限或改用不带 reasoning 的模型/参数；需要确认模型能力与成本。
4. 接受当前候选不通过，停止本轮修复。

### 拆分扫描与重跑实验（2026-12-03，已停止继续测试）

用户批准尝试“按输出预算拆分扫描/起草”和“调整 deadline 或重跑次数”。提交 `13e0d11` 把纪要扫描按最多 4 条规则拆批；默认全仓 **1272 passed / 27 skipped**。

| 运行 | 代码/配置 | 结果 |
| --- | --- | --- |
| OpenAI | `e589aea`，600 秒，reruns=1 | 第 1 次 `TASK_DEADLINE`（28 次调用），第 2 次 `MODEL_OUTPUT_LIMIT` |
| Dify | `e589aea`，600 秒，reruns=1 | 第 1 次 `TASK_DEADLINE`（35 次调用），第 2 次 `MODEL_OUTPUT_LIMIT` |
| OpenAI | `13e0d11`，600 秒，reruns=2 | 三次尝试均 `TASK_DEADLINE`（29 / 18 / 4 次调用） |
| OpenAI | `13e0d11`，600 秒，reruns=3 | 四次尝试均 `TASK_DEADLINE`；第 4 次完成扫描并进入起草，起草只剩约 22 秒 |
| OpenAI | `13e0d11`，1200 秒，reruns=2 | 第 1 次 1,508.6 秒时 `RemoteProtocolError` 中止，无任务结论；第 2 次按用户要求停止 |

拆分后单批 4 条规则仍要约 130–180 秒、20,000–30,000 reasoning token，说明 reasoning 主要随扫描段落和提示词复杂度增长。`v08_final_reruns` 上限为 3，不能继续加。详细状态、证据目录和下一步建议见[回放可靠性与容量修复交接](../handoffs/replay-reliability-20261203.md)。

## SOP/纪要架构重构与 HiAgent 适配（2026-12-03）

在候选分支 `agent/abc-dev-integration-20261202` 上完成面向 V0.7 原型与 HiAgent 生产平台的统一改造，保持 `docs/modules/sop_review/openapi.json` 与 `src/preflight_ai/contracts/sop_v07.py` **零破坏性变更**：

- **文档同步**：同步最新原型 `docs/原型/ipad端.html`、`docs/原型/后台.html` 与 `docs/智能体接口文档/智能体接口文档 - HiAgent Document.html`，清理旧版原型文件（`H5前端.html`、`ipad端V3(1).html`、`后台V4(1).html`、`后台V6(1).html`）。
- **平台配置与 HiAgent 适配器**：
  - `src/preflight_ai/platform/config.py` 新增 `sop_group_max_points=15`、`main_review_overlap_segments=10`、`supplement_review_overlap_segments=2`，三能力路由与默认思考开关（`sop_review=disabled`、`sop_final_review=enabled` 且向后兼容 `sop_adjudicate_*`、`minutes_compose=disabled`），以及 `model_backend='hiagent_workflow'` 与各能力独立 `hiagent_*` 密钥/传输模式/超时配置。
  - 新增 `src/preflight_ai/platform/hiagent_model.py`（支持 `async` 轮询 + 取消时调用 `stop_run_app_workflow` 抛出可重试 `TASK_CANCELLED`、`sync` 同步调用、原始/围栏/字典/包装 JSON 提取、HiAgent 错误码映射、`costToken`/`costMs` 观测回调、`probe()`/`fits()`），并接入 `sop_v07_model.py`（`create_structured_model`、`model_binding`、`model_identity`）及 `dify_model.py`（支持 `sop_final_review` 回退 `sop_adjudicate`）。
- **SOP 审查与通用终审瘦身**：
  - `v07_review.py` 改为按 `itemCategory` 动态分组并按 `sop_group_max_points` 合并/拆分，已覆盖规则/要点提前跳过；`main_live`/`supplement_live`/`main_final`/`supplement_final` 采用“累计转写优先、超预算再回退重叠滑窗”策略，实时阶段严格单调（移除实时反证/撤销），补录终检全覆盖时走 0 次模型调用快速通道。
  - `v08_final_evidence.py` 删除硬编码规则逻辑，替换为通用轻量分歧复核（`capability='sop_final_review'`，一致时 0 调用，仅对分歧点执行最多 1 次复核）。
- **两阶段 Map-Reduce 协作纪要**：
  - `modules/meeting_minutes/` 重构为 `route -> draft -> assemble`（`capability='minutes_compose'`）：阶段 1 仅输出议题段号地址集合（零原文抄写），阶段 2 按议题并发起草并对齐 iPad 端原型第三人称纪要风格，支持三轮 `Q -> A -> Q` 问答与 `case` 契约；移除 `align_block(literal=True)` 与 `原文摘录：` 兜底，保留严格的可见段号与阶段隔离校验。

### 验证命令与结果

- **平台与 HiAgent 单元测试**（含本地 Loopback Mock HTTP 服务端测试）：
  - `uv run --no-env-file --locked pytest -q -p no:cacheprovider -rs --basetemp ".runtime/swarm-platform" tests/test_hiagent_model.py tests/test_sop_v07_model.py tests/test_dify_model.py tests/test_dify_eval_guard.py` -> **233 passed**。
- **全量 PostgreSQL 回归**（配置 `SOP_V07_TEST_POSTGRES` 与 `QA_TEST_INDEX_DATABASE_URL` 指向本地 `nanhang-qa-pgvector`）：
  - `uv run --no-env-file --locked pytest -q -p no:cacheprovider -rs --basetemp ".runtime/swarm-verify-pg" --tb=short` -> **1080 passed, 4 skipped, 0 failed**（168.98s；4 项 skip 为外部 DocReader / CLI-SQLite 可选用例）。
- **快速非实时真实样本双后端基准**（156 条主会 + 24 条补录转写、13 条规则 / 43 要点；输出仅存本地 `runtime/swarm-fast-minutes-openai.json` 与 `runtime/swarm-fast-minutes-dify.json`，不入 Git）：

| 指标 | OpenAI (`deepseek-flash`) | Dify Local (3-workflow) |
| --- | ---: | ---: |
| 端到端总耗时 | 46.33 s | 50.41 s |
| 模型调用 / 报错 | 42 / 0 | 43 / 0 |
| 总 Tokens（in / out / total） | 190,466 / 19,840 / 210,306 | 192,029 / 20,019 / 212,048 |
| `minutes_generate` 耗时 | 15.14 s | 22.65 s |
| 终审覆盖（已覆盖 / 遗漏） | 7 / 6 | 7 / 6 |
| OpenAPI `MinutesResult` / `MinutesDocument` | 通过 / 通过 | 通过 / 通过 |
| 纪要块数（主会 / 补录） | 14 / 5 | 14 / 5 |
| `原文摘录：` 兜底 / 跨阶段越界 | 0 / 0 | 0 / 0 |

### 未验证项与下一步

1. **HiAgent 真实内网联通未测**：仅通过本地 Mock HTTP 服务端验证，真实内网调测待确认 3 个平台字段细节（入参变量名约定、出参包装格式、内网基地址/凭证）。
2. **完整 1 倍速实时回放暂缓**：待用户评审本次快速双后端基准产出的纪要质量后再决定是否执行。
3. **分支状态**：改动仅提交于候选分支 `agent/abc-dev-integration-20261202`，**未合入 `dev` / `test` / `prod`，未推送、未部署**。

## QA 本地无 OCR 解析、纯关键词 BM25 检索与三后端接入（2026-12-03）

在候选分支 `agent/abc-dev-integration-20261202` 上完成 QA 模块本地无 OCR 解析与纯关键词 BM25 检索升级，保持 `docs/modules/qa/openapi.json`、`src/preflight_ai/app/qa_api.py` 与数据库 Schema **零破坏性变更**：

- **依赖与本地无 OCR 解析**：
  - `pyproject.toml` / `uv.lock` 新增 `pymupdf` 与 `jieba`（`uv lock --check --offline` 通过）。
  - `src/preflight_ai/platform/qa_docreader.py` 支持无外部 WeKnora gRPC 时的本地解析（保留配置 `QA_DOCREADER_ADDRESS` 时的远端兼容路径）：
    - PDF（`pymupdf`）：按物理页提取纯文本（忽略图片）、过滤多页重复页眉页脚与孤立页码、修复中文句中硬换行、识别纯图/扫描件 PDF 并抛出明确中文 `ParseError`。
    - DOCX（标准库 `zipfile` + `ElementTree`）：跳过 `word/media/*` 嵌入式图片，顺序遍历段落与表格，多列表格转 Markdown 管道表，修复 PDF 转 Word 导致的句中硬断行与断段，提取章节层级（`section`）与条款号（`clause`）。
    - 老式 `.doc` 无外部解析服务时抛出明确中文 `ParseError`；TXT/MD 保持行号与标题逻辑。
    - 结构化语义切片：按章节/条款边界聚合为目标 500–800 字（硬上限 <= 1200 字，超长条款按句末标点带 90 字重叠切分），保留 `embedding=NULL` 与既有向量回填路径兼容。
- **纯关键词 BM25 检索、解析错误透传与引文校验**：
  - `src/preflight_ai/modules/qa/knowledge.py`：引入线程安全 `jieba.Tokenizer`（含客舱民航词典与停用词过滤，保留 2-gram 回退），将检索上限提升至 10 条，并把扫描件/`.doc` 等明确中文 `ParseError` 原因透传到回调 `error.message`（保持 `PARSE_FAILED` 契约码）。
  - `src/preflight_ai/platform/qa_index_store.py`：SQLite 与 PostgreSQL 统一升级为限定范围内的 BM25 排序（`k1=1.5, b=0.75`）叠加条款号、章节标题与短语/邻近加权。
  - `src/preflight_ai/modules/qa/turns.py`：增强查询改写/二轮检索与航空同义词提示词，在 `_public_chunk` 中加入标点/全半角容错与高重叠原文片段对齐，同时严格拦截无效 `chunk_id`、定位器或无关引文。
- **配置与三后端 Worker 路由**：
  - `src/preflight_ai/platform/config.py`：`qa_file_max_bytes` 默认提升至 `100_000_000`（上限 `200_000_000`），新增 `qa_model_name`、`qa_thinking='disabled'`、`hiagent_qa_api_key`、`hiagent_qa_transport_mode`、`hiagent_qa_timeout_seconds`，并在 `capability_route('qa')` 中打通 `openai`、`dify_workflow`、`hiagent_workflow` 三后端路由及默认回退。
  - `src/preflight_ai/app/qa_worker.py`：移除启动强制要求 `QA_DOCREADER_ADDRESS`/`QA_DOCREADER_ENGINE`（默认启用本地解析），支持 `hiagent_workflow` 启动校验，并在 `_model_adapter` 中按签名兼容传递 `capability='qa'`。

### 验证命令与结果

- **锁文件与契约/密钥检查**：
  - `uv lock --check --offline` -> 通过（87 个依赖包）。
  - `git diff -- docs/modules/qa/openapi.json src/preflight_ai/app/qa_api.py` -> 为空（OpenAPI 零变更）；密钥扫描 -> 0 处真实密钥。
- **全量 PostgreSQL 回归**（`SOP_V07_TEST_POSTGRES` + `QA_TEST_INDEX_DATABASE_URL` 指向本地 `nanhang-qa-pgvector`）：
  - `uv run --no-env-file --locked pytest -q -p no:cacheprovider -rs --basetemp ".runtime/swarm-qa-verify-pg" --tb=short` -> **1098 passed, 4 skipped, 0 failed**（166.51s；含新增 `tests/test_qa_local_parser.py` 及扩展的 `test_qa_knowledge.py`/`test_qa_turns.py`）。
- **双真实业务手册本地入库 + 扫描件拒识 + DeepSeek 非流式 3 问端到端基准**（`deepseek-flash`、`qa_thinking='disabled'`、`embed=None, rerank=None`；结果仅存本地 `runtime/qa-real-manuals-report.json`，不入 Git）：
  - `《客舱乘务员手册》07版06次修订.docx`（33.3 MB）：解析 `1220.1 ms`，`755` 片（均长 `492.0`，最长 `1182`），`section` 覆盖 `100.0%`、`clause` 覆盖 `81.7%`，保留 `222` 个 Markdown 表格，回调 `completed`。
  - `【1116】客舱机组操作手册（3章）--安全管理部分.pdf`（16 页，350.9 KB）：解析 `20.0 ms`，`25` 片（均长 `357.8`，最长 `620`），`page`/`section`/`clause` 覆盖均为 `100.0%`，0 页眉页脚泄漏，回调 `completed`。
  - 合成 1 页纯图扫描件 PDF：回调 `failed`、`PARSE_FAILED`，透传中文提示 `该 PDF 为扫描件或无可提取纯文本正文，请上传可复制文本版 PDF 或 DOCX 文档。`。
  - 3 问实测（所有 SSE `done` 载荷通过 `docs/modules/qa/openapi.json#/components/schemas/Done` 校验）：
    1. DOCX 多条款（证件用具与箱包托运）：`supported`，`3.45 s`，命中 10 片并准确引用 `2.3.1` 与 `3.1.5.3-3.1.6.1`。
    2. PDF 第 3 章（舱门风险防控策略/措施与手册冲突优先级）：`supported`，`1.97 s`，命中 10 片并准确引用 `page=3`（`3.2.3.1-3.2.3.2`）与 `page=1`（`3.1`）。
    3. 部分覆盖护栏（6 类核心风险 + 手册外国际航线驻外餐补美元标准）：`partially_supported`，`2.70 s`（自动触发二轮检索共 20 片），准确回答 6 类核心风险并将未覆盖餐补标准写入 `uncovered`，无幻觉。

### 未验证项与下一步

1. **HiAgent 真实内网 QA 联调未测**：待平台侧确认参数与内网凭证后实测。
2. **可选外置向量/重排服务**：当前实测为纯关键词 BM25（`embed=None, rerank=None`），后续接入内网 Embedding/Rerank 时可直接复用既有 `QA_EMBEDDING_*`/`QA_RERANK_*` 与 `--backfill-embeddings` 路径。
3. **分支状态**：改动仅提交于候选分支 `agent/abc-dev-integration-20261202`，**未合入 `dev` / `test` / `prod`，未推送、未部署**。

## Gate-1：YAML 配置治理、QA 硬上限切片与统一 HiAgent 模拟网关三模块联调（2026-12-03）

在候选分支 `agent/abc-dev-integration-20261202` 上完成配置分层收敛、QA 1000 字硬上限切片与可配置召回数、HiAgent 客户端对生产 DSL 的加固及本地 HiAgent 2.6 模拟代理网关，保持 SOP 与 QA OpenAPI 契约**零破坏性变更**：

- **配置治理与依赖**：
  - `pyproject.toml` / `uv.lock` 新增 `pyyaml`（`uv lock --check --offline` 通过）。
  - `src/preflight_ai/platform/config.py` 通过 `settings_customise_sources` 接入 YAML 配置加载（`CONFIG_FILE` 或默认工作目录 `config.yaml`，缺失及 `_env_file=None` 隔离测试时自动忽略），严格遵循 **显式参数 > OS 环境变量 > `.env` > `config.yaml` > 默认值**；模型默认窗口调整为 `v07_model_context_tokens=96_000`、`v07_model_output_tokens=16_384`，新增 `qa_chunk_max_chars=1000`（`200..4000`）、`qa_chunk_overlap_chars=100`（`0..500`）、`qa_retrieval_top_k=10`（`1..50`）；清理 22 项废弃配置字段及全仓引用。
  - 新增 `config.example.yaml`（非敏感参数，其中 `model.timeout_seconds: 180` 覆盖 `thinking=enabled` 终审长推理）并收敛 `.env.example`（仅保留密钥与部署连接地址）。
- **HiAgent 生产 DSL 对齐与本地模拟网关**：
  - `src/preflight_ai/platform/hiagent_model.py` 在 JSON 解析前剥离 Qwen3 `<think>...</think>` 块，支持 `raw_output`/`output`/`text`/`result`/`data` 嵌套解包，并将 `InputData` 收敛为 4 个纯字符串字段（`system_prompt`、`user_content`、`capability`、`thinking`）。
  - 同步生产导出基准 `docs/生产HiAgentDSL/航前一页纸2-20261203-171045.yaml` 并产出统一双分支工作流蓝图 `docs/ai-work/plans/workflows/hiagent-unified-workflow.yaml`（`DLVersion: v2`，`Start -> IF(thinking=="enabled") -> 大模型_深度思考(16384)/大模型_非思考(8192) -> 变量聚合 -> End(output=raw_output)`）。
  - 新增 `tools/hiagent_mock_proxy.py`、`compose.hiagent-mock.yaml` 及 `compose.{v07,qa,primary,v08}.yaml` 的可选 `CONFIG_FILE` 只读挂载，完整模拟 HiAgent 2.6 `/run_app_workflow`、`/query_run_app_process`、`/sync_run_app_workflow`、`/stop_run_app_workflow` 与 `IF` 思考分支。
- **QA 严格硬上限切片与可配置 Top-K**：
  - `src/preflight_ai/platform/qa_docreader.py` 支持 `chunk_max_chars` / `chunk_overlap_chars`（默认 `1000 / 100`），所有 PDF/DOCX/TXT/MD 切片 100% 满足 `len(quote) <= chunk_max_chars`，超长段按句边界滑窗切分、超长 Markdown 表格按行拆分并自动重复表头。
  - `src/preflight_ai/modules/qa/knowledge.py` 与 `src/preflight_ai/app/qa_worker.py` 接入可配置 `retrieval_top_k` 与分片参数。

### Gate-1 验证命令与结果

- **契约与锁文件审计**：
  - `git diff -- docs/modules/sop_review/openapi.json src/preflight_ai/contracts/sop_v07.py docs/modules/qa/openapi.json src/preflight_ai/app/qa_api.py` -> 为空（零契约变更）。
  - `uv lock --check --offline` -> 通过；密钥扫描 0 处真实密钥；`config.example.yaml` 与两份 HiAgent DSL YAML 校验通过。
- **全量 PostgreSQL 回归**（`SOP_V07_TEST_POSTGRES` + `QA_TEST_INDEX_DATABASE_URL` 指向本地 `nanhang-qa-pgvector`）：
  - `uv run --no-env-file --locked pytest -q -p no:cacheprovider -rs --basetemp ".runtime/swarm-gate1-pg" --tb=short` -> **1127 passed, 4 skipped, 0 failed**（173.52s）。
  - `config.example.yaml` 调整 `model.timeout_seconds: 180` 后复跑 `tests/test_config_yaml.py` 通过。
- **三模块 Fake-HiAgent 全链路实测**（严格走 `MODEL_BACKEND=hiagent_workflow`、`HIAGENT_TRANSPORT_MODE=async`、单 `HIAGENT_API_KEY` + `tools/hiagent_mock_proxy.py` 转发上游 `deepseek-flash`，`model_timeout_seconds=180`；报告仅存本地 `runtime/gate1-hiagent-sop-minutes.json` 与 `runtime/gate1-hiagent-qa.json`，不入 Git）：
  - **代理分支统计**：共 **44/44** 次调用成功（0 报错），其中 `thinking=disabled` 30 次（`sop_review` 15、`minutes_compose` 11、`qa` 4）、`thinking=enabled` 14 次（`sop_final_review` 14）。
  - **模块 1 & 2（SOP 审查 + 会议纪要）**：总耗时 `126.22 s`，40 次调用 / 0 报错（`costToken=241,806`，`costMs=359,000`）；终审覆盖 `9/13`（遗漏 4 条）；OpenAPI `MinutesResult` 与 `MinutesDocument` 均有效；主会 20 块（`paragraph: 16`, `qa: 3`, `case: 1`）+ 补录 2 块（`paragraph: 2`），0 次 `原文摘录：` 兜底。
  - **模块 3（QA 双真实业务手册，`chunk_max_chars=1000`, `chunk_overlap_chars=100`, `retrieval_top_k=10`, `embed=None, rerank=None`）**：
    - `《客舱乘务员手册》07版06次修订.docx`：解析 `1125.7 ms`，`775` 片，**`max=998 <= 1000`**（0 片超限），`section` 100.0%、`clause` 81.8%，241 个 Markdown 表格切片，回调 `completed`。
    - `【1116】客舱机组操作手册（3章）--安全管理部分.pdf`：解析 `22.4 ms`，`25` 片，**`max=620 <= 1000`**（0 片超限），`page`/`section`/`clause` 覆盖均为 100.0%，回调 `completed`。
    - 合成 1 页扫描件 PDF：回调 `failed`、`PARSE_FAILED`，准确透传中文拒识提示。
    - 3 问经 `Turns` + `hiagent_workflow`（4 次调用 / 0 报错，`costToken=14,948`，`costMs=6,287`）：Q1 `supported`（`2.93 s`, 10 源）、Q2 `supported`（`2.11 s`, 7 源含 `page=[1,3]`）、Q3 `partially_supported`（`2.08 s`, 2 轮 20 命中，准确将未覆盖项写入 `uncovered`），全部通过 OpenAPI `Done` 校验。

### Stage 4（`dev` 合入与本地 Docker 联调，2026-12-03 已完成）

- **分支与镜像**：将 `agent/abc-dev-integration-20261202` 快进合入 `dev`（`ca3b0c0`）并仅推送至 `origin/dev`；本地构建 `nanhang-sop-v07:local`（`sha256:7af4e660a457...`）。
- **本地容器栈验证**（运行配置位于忽略目录 `.runtime/local-dev/`，`nanhang-dify-local-*` 保持不变）：
  - 启动 `compose.v07.yaml + compose.pgvector.yaml + compose.qa.yaml + compose.primary.yaml + compose.ingress.yaml + compose.hiagent-mock.yaml`（`migrate` / `qa-migrate` 均 `Exited (0)`，其余服务全部 `Up / healthy`，`127.0.0.1:18117` 同端口 HTTP/HTTPS `/healthz` 返回 `200`）。
  - `api` / `worker` / `qa-worker` 容器内 `Settings()` 均校验通过：`model_backend='hiagent_workflow'`、`hiagent_base_url='http://hiagent-mock:18095'`、`hiagent_transport_mode='async'`、`model_timeout_seconds=180`、`qa_chunk_max_chars=1000`、`qa_chunk_overlap_chars=100`、`qa_retrieval_top_k=10`。
  - `worker` 启动即经 `hiagent-mock:18095` 异步转发上游 `deepseek-flash` 完成结构化探测（`method=hiagent_workflow_json`）。

### Stage 5（`test` 合入、`192.168.16.69:18117` 升级与 Gate-2 三模块实测，2026-12-03 已通过）

- **分支、备份与升级**：
  - `dev -> test` 快进合入（`ca3b0c0`）并仅推送至 `origin/test`；在 `192.168.16.69` 备份 `/data/caoke/.nanhang-sop-v07`（14 MB）与 PostgreSQL（`pg_dump -Fc`，3.6 MB）至 `/data/caoke/backups/pre-hiagent-20261203-184829/`。
  - 拉取 `origin/test`（`ca3b0c0`）并以 `--network host` 构建 `nanhang-sop-primary:ca3b0c0`（`sha256:2cdd86ebdd2f...`）；写入 `/data/caoke/.nanhang-sop-v07/config/config.yaml`、`hiagent-mock.env`、单 Key `model.env` 及发布层 `releases/ca3b0c02f3ba35d63132782eaaf1d43e8c702b5d/`（清理废弃 `QA_DOCREADER_*` 与旧模型环境变量覆盖，保留原有鉴权/回调/数据库凭证、TLS 证书与 `18117` 监听），更新 `deploy.sh` 纳入 `compose.hiagent-mock.yaml`。
  - 停用并禁用自启旧 WeKnora 容器 `nanhang-qa-reader-091-1f9ca2c`（`status=exited`、`restart=no`）；升级后全栈容器 `Up / healthy`，HTTP/HTTPS `192.168.16.69:18117/healthz` 均返回 `200`，`api`/`worker`/`qa-worker` `Settings()` 校验一致。
- **Gate-2 实网三模块 Fake-HiAgent 端到端验收**（直连 `https://192.168.16.69:18117`，全量调用经服务端 `hiagent-mock:18095` 转发 `deepseek-flash`；脱敏报告存本地 `runtime/gate2-server69-report.json`，不入 Git）：
  - **模块 1 & 2（SOP 审查 + 会议纪要，`gate2-e2e-15abdaa0a5`）**：完整走通 `main_live`×2（11.83 s / 4.29 s）-> `main.final`（**3.11 s**，`processing_ms=2952`，远低于 60 s）-> `supplement.live`×2（3.61 s / 3.25 s）-> `supplement.final`（3.04 s）-> `minutes.final`（97.03 s，`processing_ms=96956`）；5 条签名回调全部由 `sender` 实发确认并与 `GET /api/v1/sop/tasks/{id}` 一致；终审覆盖 `9/13`；OpenAPI `MinutesResult`、`MinutesDocument`、`TaskResultEvent` 全部校验通过；**0 次 `原文摘录：` 兜底**，主会 16 块（`paragraph: 13`, `qa: 2`, `case: 1`）+ 补录 5 块（`paragraph: 5`）。
  - **模块 3（QA 入库 + 3 业务实问 + 扫描件拒识）**：
    - 3 份文件 12.86 s 全部完成回调：`《客舱乘务员手册》07版06次修订.docx` `completed`（PG 实查 `775` 片、`max=998 <= 1000`、`over_1000=0`）、`【1116】客舱机组操作手册（3章）--安全管理部分.pdf` `completed`（PG 实查 `25` 片、`max=620 <= 1000`、`over_1000=0`）、空白扫描件 PDF `failed`（`PARSE_FAILED` + 完整中文提示）。
    - 3 问实时 SSE 全部通过 OpenAPI `Done` 校验：Q1 `supported`（`9.43 s`，11 条 docx 源）、Q2 `supported`（`3.73 s`，7 条 pdf 源含物理页 `pages=[1, 3]`）、Q3 `partially_supported`（`3.41 s`，1 条 pdf 源，准确将手册外驻外餐补标准写入 `uncovered`）。
  - **`hiagent-mock` 代理日志审计**：共 **40/40 次成功（0 报错）**，`thinking=disabled` 29 次、`thinking=enabled` 11 次（双分支均实测覆盖），按能力分布 `sop_review: 13`、`sop_final_review: 11`、`minutes_compose: 11`、`qa: 5`（`costToken=249,290`，`costMs=324,747`）。
  - **环境清理与恢复**：测试文档经 QA API 删除，临时目录 `/tmp/gate2-e2e` 已清理，`api`/`qa-worker`/`sender` 已按正式 `deploy.sh` 恢复指向业务联调地址 `http://192.168.16.102:8088`，`18117` HTTP/HTTPS `/healthz` 保持 `200`。

### Stage 6（`prod` + Tag + `main` 发布收口，2026-12-03）

- 本提交补充 Stage 4 / Stage 5（Gate-2）收口记录后，按单向流 `dev -> test -> prod -> main` 同步四分支，并在 `prod` 打注记发布标签 `release-20261203`，仅推送至内网 `origin`。
- 剩余外部待确认项：真实生产 HiAgent 内网基地址与单工作流凭证切换（当前 69 测试服继续由 `hiagent-mock` 承接直至内网 HiAgent 工作流就绪）。
