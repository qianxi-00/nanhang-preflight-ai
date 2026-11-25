# V0.7 静态 SOP 联调接口与识别方案

## 计划（2026-11-24）

1. 核对 V0.7 的 SOP 与纪要流程、iPad V3 和后台 V6 的状态流转，以及当前静态 SOP 字段。
2. 按确认的四类业务操作、五条 HTTP 路径重写接口。用 OpenAPI 3.1 描述参数与示例，保留可靠分句收稿、主会显式结束、补录最终批封口及共享异步查询。
3. 对齐算法流程、规则判定、纪要数据和归档边界，校验 IDL、例子、图和链接。
4. 按评审反馈将 OpenAPI 单独保存为 Apifox 可导入的 JSON。接口说明按接口组织，使用中文说明和 JSON 请求、响应示例。

本次交付范围为设计文档、OpenAPI 和工作索引。

## 交付与验证（2026-11-24）

- 核对 V0.7 的主会末检、可选补录、纪要纠正及异常处理。按两轮识别和纪要任务中的独立整场复核更新流程图、时序图、证据校验和归档边界。见 [算法方案](../../modules/sop_review/design.md)。
- 交付四类业务操作及共享任务查询。接口说明采用中文字段说明和可复制的 JSON 请求、响应，完整 OpenAPI 3.1 单独保存供 Apifox 导入。见 [接口说明](../../modules/sop_review/api.md)和 [OpenAPI JSON](../../modules/sop_review/openapi.json)。
- 用 `uv run --no-project --offline --with openapi-spec-validator --with pyyaml python <临时校验脚本>` 验证 5 条路径、126 个字段和路径参数、25 个接口样例。15 段 Markdown JSON 样例均与独立 IDL 对应。校验当前规则文件 13 条规则、43 个要点和 3 组证据结果。
- 用 `node <临时 Mermaid 校验脚本>` 解析流程图与时序图。`git diff HEAD --check` 通过。
- `uv run --locked pytest -q tests/test_sessions.py tests/test_rounds.py` 通过 7 项，带一条 Starlette/httpx 弃用警告。`uv run --locked pytest -q` 收集阶段报错 3 项。当前静态规则全部为 `any`，旧评测校验仍要求 1 条，对应报错为 `any 规则应为 1 条，实际 13 条`。见 [评测规则校验](../../../tools/sop_coverage/rules.py#L86)。

后续联调需确认 Apifox 实际导入结果、业务后端封口与轮询行为、到稿时延和任务耗时。识别准确率通过获准的脱敏标注数据评估。

## 三张页面的结果修订计划（2026-11-24）

1. 核对 V0.7 §2.2、§2.3、§3.2.3 和 iPad 原型。统一主会末检、补录会中、补录末检和纪要终审的规则结果结构，补充覆盖模式与逐要点说明。
2. 给出图二先展示末检、图三成功后再更新覆盖率的新例子。补充分句 `speaker_id` 必传、可明确未知的约定。
3. 设计协作纪要 Agent 的全文复核与证据流程，扩充正文、问答、案例、补讲与最终遗漏示例，添加静态契约检查。

## 三张页面的交付与验证（2026-11-24）

- 主会末检、补录会中、补录末检和纪要复核共用覆盖结构。图二初始使用主会或补录末检，纪要成功后采用同任务的终审覆盖并更新图三。无补录示例展示主会漏判纠正，有补录示例展示 `all` 跨阶段补齐、会中打钩和最终遗漏。见 [接口说明](../../modules/sop_review/api.md)及 [OpenAPI JSON](../../modules/sop_review/openapi.json)。
- 已确认分句的 `speaker_id` 必传，未知时为 `null`。设计给出全文复核、逐点判定、证据与计数校验、纪要及覆盖的原子发布流程。纪要包含带证据的正文、实际问答、归纳问答、案例及符合条件的补讲。见 [算法方案](../../modules/sop_review/design.md)。
- `uv run --no-project --offline --with openapi-spec-validator python <临时校验脚本>` 校验 5 条路径、129 项字段及参数、38 个接口样例，以及接口说明中的 19 段 JSON。当前导出 13 条规则均可通过入会请求 Schema，校验同时覆盖已知、未知与缺失说话人标识。
- `node <临时 Mermaid 校验脚本>` 解析通过两份流程图和一份时序图。`git diff HEAD --check` 检查已跟踪变更通过。
- `uv run --locked pytest -q tests/test_sop_v07_api_contract.py tests/test_sessions.py tests/test_rounds.py` 通过 11 项。新增 [静态契约检查](../../../tests/test_sop_v07_api_contract.py)校验逐点状态、规则比例、引文和纪要样例。全量 pytest 仍在收集旧覆盖率测试时出现 `any 规则应为 1 条，实际 13 条`，涉及 3 个测试模块。见 [旧评测校验](../../../tools/sop_coverage/rules.py#L92)。

本轮验收范围是设计、公开契约和合成样例。后续联调需实测 Apifox 导入、补录更新与终审刷新、Agent 问答和案例抽取质量、端到端时延。

## 多轮审查与纪要 Agent 修订计划（2026-11-25）

1. 细化主会 20 段或 180 秒、补录 5 段或 30 秒的算法轮次。按 SOP 阶段并行传入历史原文和待审核要点，定义持久化游标、封口、长上下文和失败恢复。
2. 在 LangChain 与 LangGraph 方案中定义逐点判定和整场纪要终审的节点、证据链、受限回读循环及发布事务。对齐 V0.7 和 iPad 的段落、问答、案例、补讲及遗漏区。
3. 沿用五条 HTTP 路径，精简任务状态响应，分层组织纪要内容。以 OpenAPI 和中文 JSON 场景为公开契约测试边界，覆盖完整结果、证据及发布顺序。
4. 校验接口示例、图和链接，登记静态验收与未来实现的回放用例。

## 多轮审查与纪要 Agent 交付及验证（2026-11-25）

- [算法设计](../../modules/sop_review/design.md)给出主会 20 段或 180 秒、补录 5 段或 30 秒的独立配置。LangChain 负责模型与结构化输出，LangGraph 负责按 SOP 阶段分组并行、归并及恢复。每组读完整历史和本轮增量，普通轮只传待覆盖要点，超窗时遍历完整原文。记录收到与已审游标、封口、证据、更正、依赖和发布事务。
- [接口说明](../../modules/sop_review/api.md)和 [OpenAPI JSON](../../modules/sop_review/openapi.json)沿用五条路径。GET 按状态返回所需字段并移除置信度。会议纪要从锁定原文独立终审，结构为阶段、议题和内容块。蓝区引用主会、绿区引用实际补录，跨阶段规则证据归入同次终审覆盖。图二和图三以同一成功任务更新。
- `uv run --locked --offline pytest -q tests/test_sop_v07_api_contract.py tests/test_sessions.py tests/test_rounds.py tests/test_qa_api_contract.py` 通过 17 项，有 1 条既有 Starlette 弃用警告。[静态契约测试](../../../tests/test_sop_v07_api_contract.py)覆盖任务字段、纪要分组、逐点结果和证据来源。全量 `uv run --locked --offline pytest -q` 在 3 个旧覆盖率评测模块的收集阶段失败，原因为 `any 规则应为 1 条，实际 13 条`。见 [旧评测校验](../../../tools/sop_coverage/rules.py#L92)。
- `uv run --no-project --offline --with openapi-spec-validator python <临时校验脚本>` 校验 5 条路径、142 项字段及参数、39 个接口样例、20 段 Markdown JSON 和当前 13 条静态规则，另检查 GET 状态条件、纪要块结构、必传的说话人标识和 54 个本地链接。`node <临时 Mermaid 校验脚本>` 解析 2 张流程图及 1 张时序图。`git diff HEAD --check` 通过。
- [回放与验收表](../../modules/sop_review/acceptance.md)列出下一阶段的定时触发、上下文分窗、分组恢复、跨段问答、原子发布和 30 秒收口测量用例。OpenAPI 已通过规范校验，后续需联调确认 Apifox 导入、实际模型语义质量、容量、成本和端到端时延。
