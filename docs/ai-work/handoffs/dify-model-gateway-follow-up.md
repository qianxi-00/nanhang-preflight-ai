# Dify 模型中间层分支交接

此篇保留来源分支及旧回放的历史交付事实。用户已于 2026-12-02 批准 [ABC 统一 dev 集成](../plans/2026-12-02-unified-dev-integration.md)，候选进度以[执行记录](../tasks/unified-dev-integration.md)为准：统一版本允许 Dify 文本与独立直连 Embedding/Reranker 组合，原来的禁止组合不再适用。下列旧失败与未测指标保持原样，不作为新集成的通过证据。

更新日期：2026-12-02。三个子分支已正式归并，真实主会回放的终态对账与报告已归档；保留 5 个失败，最终纪要未生成，生产环境没有切换。

## 接手位置

- 工作树：`.agents/worktrees/agent/dify-model-gateway`；分支：`agent/dify-model-gateway`；代码集成点：`96a999d`，文档收尾提交见该分支 `git log -1`。
- 集成基线：`0abd922`。核心提交依次为 `fe71cf1`（方案）、`8d59582`（配置与测试）、`fdcd3b5`（共享 Dify 客户端）、`28ce89f`（保留失败类别和截断用量）。
- 根工作树仍在 `dev @ 0abd922`。Dify 集成代码已提交为 `937b5da`，随后三个来源分支正式合入，合并提交为 SOP `8f785f7`、QA `4771ff8`、工具 `96a999d`；没有推送或合并到 dev，18117 生产服务未改。
- `agent/dify-sop` 负责 SOP/纪要接入，`agent/dify-qa` 负责问答接入，`agent/dify-tools` 负责旧客户端和离线评测，`agent/dify-model-gateway` 是共享核心及最终集成分支。前三者均已是集成分支祖先；保留分支/工作树便于溯源，界面仍显示它们不表示尚未合并。
- 开工先查看 `git status --short`、`git diff --cached` 和 `git diff`，保护接手时存在的修改。未跟踪的 `pytest-of-hello_world/` 保留，不纳入提交；根工作树 `.dsh-ops/` 也不操作。
- 先读[工作索引](../README.md)、[接入方案](../plans/2026-12-01-dify-model-gateway.md)、[实施记录](../tasks/dify-model-gateway-implementation.md)，再按当前任务读[SOP/纪要](../tasks/dify-sop-integration.md)、[QA](../tasks/dify-qa-integration.md)、[工具与评测](../tasks/dify-tools-integration.md)记录及[模块契约](../../architecture/README.md)。

## 已完成的实现

- 共享核心在 `src/preflight_ai/platform/dify_model.py`，配置在 `src/preflight_ai/platform/config.py`，工厂接入在 `src/preflight_ai/platform/sop_v07_model.py`。公开接口维持现有结构化模型调用形态；Dify 请求、工作流版本/profile 绑定、响应解析、usage 和错误类别由共享层统一处理。
- SOP/纪要 Worker 在认领时冻结模型绑定，并在执行、恢复和结算阶段检查配置漂移。QA Worker 复用同一工厂，保留不重试语义；当前 Dify + Embedding 组合会明确拒绝，因为 QA 线上未启用向量模型。
- 旧版 `ChatModel`、`tools/sop_coverage` 的 C4 评测和 `v08_eval` / `v08_final_replay` 入口已接入共享调用层；评测入口限制批准的 Dify base、固定 workflow 和 profile。没有改变 SOP/QA 业务提示词或判断规则。
- SOP、QA、工具三个集成分别见上述任务记录。此前仅通过 `--no-commit` 放入工作区；本轮已提交并保留来源合并历史，三个合并后的文件树与已测试的 `937b5da` 完全一致，保留了集成审查追加的脱敏与直接脚本入口修复。

## Dify 实例与范围

- 本机 Dify 为 `1.20.0`，入口 `http://127.0.0.1:18190`，workflow 为单个三节点文本流程 `start → llm → end`。模型标识是本机网关配置的 `deepseek/deepseek-flash`。
- SOP 审查、独立终审、纪要、QA 及旧工具的文本 LLM 请求共用这一个 workflow；业务 prompt、Schema、解析、Pydantic/引文校验和业务预算仍在项目中。
- 这不代表所有模型能力都已迁移：Embedding 未启用或迁移；旧 Dify `0.11.0` 与当前固定版本调用路径的兼容性未实现；生产未切换。Dify 本机凭据保存在被忽略的 `runtime/dify-local/` 配置文件中，接手时不要打印、复制或提交。

## 已有验证证据

- 集成回归：`uv sync --locked` 成功；五个 Dify 测试文件 `288 passed`；全量 `uv run --locked pytest -q -rs` 最终为 `864 passed, 11 skipped`；`node --test tools/qa_workbench/*.test.mjs` 为 `17 passed`。11 个 skip 是真实 DocReader/PDF 3 项与未配置 PostgreSQL 的 8 项；这些不算通过。
- 本轮分支归并前重新运行全量：`864 passed, 11 skipped`（98.23 秒）；Node `17 passed`；报告测试 `8 passed`。代码树在合并前后保持不变。
- 三模块合成 HTTP 验收：37 条断言、22 次业务模型调用（SOP/纪要 17、QA 5）；7 个最终结果和 8 个 SOP 回调事件完成分阶段对账。原整轮曾在 QA 初始化处停止，源失败回执保留；补齐测试库 schema 后 QA 单独重跑并通过。详细回执见[HTTP 验收记录](../tasks/dify-http-acceptance.md)。
- 逐调用合成报告在 `runtime/Dify三模块联调明细-20261202/04-Dify三模块调用明细报告.html`。包含输入、Schema、原始输出、模型校验结果、Dify 节点耗时和 usage。该轮没有记录客户端墙钟耗时，报告如实留空。
- 上述是本地 Dify/模型的实调用和接口验收，不是生产验收，也不能作为真实会议准确率结论。更完整的命令、历史失败试跑和边界见[实施记录](../tasks/dify-model-gateway-implementation.md)及[HTTP 验收记录](../tasks/dify-http-acceptance.md)。

## 真实主会回放：归档完成，业务任务未全通过

用户已明确验收方式：使用项目现有真实主会 ASR 转写和合成补录材料，模拟业务后端 HTTP 请求算法服务；本轮不需要再做 ASR。算法接口接收确认转写文本，因此测试从已有转写开始。当前回放使用主会 156 段和合成补录 24 段，规则快照为 13 条、43 个要点。入口和完整测试边界见[真实主会验收记录](../tasks/dify-real-meeting-acceptance.md)。

- 首轮产物：`runtime/Dify真实主会回放-20261202-01/`。主会 156 段处理成功，覆盖 6/13 条规则、17/43 个要点；补录第 6 段的实时检查因 `MODEL_INVALID_OUTPUT` 失败。Dify 传输、JSON 和结构校验成功；已从保存响应离线复现要点名称不匹配，未追加模型调用。回执保持失败。
- 续跑产物：`runtime/Dify真实主会回放-20261202-02-续跑/`。从首轮 PostgreSQL 导出恢复独立库，核对已存 162 段输入字段一致后继续；主会没有重算。回执有 31 项检查，其中 5 项失败：4 个补录审查任务为 `MODEL_INVALID_OUTPUT`，最后一个 `minutes_generate` 任务 `task-9cc2957e067545dc98130645262a4d3b` 为 `TASK_DEADLINE`。`passed=false`，不能报全链路通过。
- 续跑回执记录主会提交到第 156 段、补录提交到第 24 段；HTTP 请求记录 86 条，用时约 1,171.98 秒。`model-calls.json` 有 68 条模型记录（65 succeeded、3 failed）。任务错误数与模型记录状态来自不同统计口径，后续报告须逐条按 `call_id` 和任务 ID 关联，不能强行按总数互相替代。
- 本轮从续跑快照恢复独立临时库完成对账，最终产物为 `runtime/Dify真实主会回放-20261202-04-完成对账/`：75 项新增对账检查通过，累计 106 项中 5 个原失败保留。14 个事件全部 confirmed，序号连续、快照与实际 HTTPS GET 相同，幂等重投 `204` 与持久化内容核验通过；9 个成功快照通过原引文/规则聚合核验。没有新增模型调用或改写原任务。
- 报告 `04-Dify真实主会与合成补录评测报告.html` 和 `02-完整回放与逐次调用.json` 含 68 次模型记录及唯一任务关联。第 68 次 `MODEL_TIMEOUT` 未捕获响应，输出、平台耗时、usage 留空；不能把已记录 621,502 token 当成完整计费。主会末检 6/13 条、17/43 点；补录末检 9/13 条、23/43 点。纪要任务的独立终审耗尽 600 秒，未进入纪要抽取/成文，没有可用最终纪要。
- 汇总为 `completed=true`、`reconciliation_passed=true`、`passed=false`。执行与归档完成不表示质量或业务任务全通过。原音加载及 68 项展开已做浏览器检查，报告不包含模型凭据；保留首轮、续跑与中间对账回执。
- 回放以主会 40 倍、补录 20 倍加速，不可据此声称生产实时 SLA。回调接收器是持久化隔离模拟器，不是真实业务后端。

## 后续执行顺序

1. 从当前 `git status` 和两个 diff 开始，保护已有修改；先查看[真实主会验收记录](../tasks/dify-real-meeting-acceptance.md)的收尾结果和最终报告。当前任务全部终态，不要盲目重复已完成的主会/补录调用。
2. 如需复核现有终态及回调，使用仅对账入口恢复原数据库，并把结果写入新的未存在目录；此入口不运行模型 Worker：

   ```powershell
   & .\runtime\dify-local\real_meeting_replay.ps1 -Resume '.\runtime\Dify真实主会回放-20261202-02-续跑' -Output '.\runtime\Dify真实主会回放-新复核目录' -ReconcileOnly
   ```

   脚本把临时 PostgreSQL 绑定到 loopback，并在结束时导出数据库快照、停止容器。只有任务、回调、outbox、GET 和逐条引文检查都有实际证据时，才将对应验收项标记完成。
3. 报告已生成；需要重新生成时使用 `runtime/dify-local/build_real_meeting_report.py <产物目录>`。超时未记录响应是证据缺失，不能补造 System/User 的实际 wire 内容或模型输出。完整转写和模型 I/O 属受控本地运行产物，留在被忽略的 `runtime/`，不要加入 Git。这些脚本及产物只在本机存在，异机交接需另行迁移授权运行材料。
4. 在[真实主会验收记录](../tasks/dify-real-meeting-acceptance.md)补录确切命令、每轮结果、保留的失败、未验证项和下一步；更新[工作索引](../README.md)。
5. 后续优先处理 4 个补录实时 `MODEL_INVALID_OUTPUT` 和独立终审耗时/调用预算，只按[补录质量方案](../plans/2026-12-02-supplement-quality-diagnosis.md)推进。先复用本轮保存响应做离线回归、裁决 gold 和代表性正负案例，再做双后端重复对照；用户当前要求先给质量方案，未授权直接改算法、提示词或 gold。原任务截止时间及失败状态保持不变。
6. 离线回归和实测记录完成后交付审查。推送、合并、部署和 18117 切换须遵循项目发布流程，不因本地测试通过自动执行。

## 关键边界

- 报告中区分“离线契约测试”“合成数据真实 Dify 调用”“既有主会确认转写的后端模拟回放”“业务质量评测”“生产验收”。一项通过不能代替另一项。
- 不向未批准模型发送真实业务原文；Dify 明文公网 HTTP 的旧实例不用于真实会议数据。当前真实回放使用的是用户已授权的本地 Dify 1.20.0 环境。
- 不把 `MODEL_INVALID_OUTPUT` 归类为传输失败，不放宽引用/规则校验，不修改历史验收回执。当前已知失败可能是业务语义或时限问题，逐项分析后再报告原因。
