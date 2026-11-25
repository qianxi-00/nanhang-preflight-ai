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
- 已确认分句的 `speaker_id` 必传，未知时为 `null`。设计给出全文复核、逐点判定、证据与计数校验、纪要及覆盖的原子发布流程。纪要包含带证据的正文、实际问答、归纳问答、案例及符合条件的补讲。见 [算法方案](../../modules/sop_review/design.md#L124)。
- `uv run --no-project --offline --with openapi-spec-validator python <临时校验脚本>` 校验 5 条路径、129 项字段及参数、38 个接口样例，以及接口说明中的 19 段 JSON。当前导出 13 条规则均可通过入会请求 Schema，校验同时覆盖已知、未知与缺失说话人标识。
- `node <临时 Mermaid 校验脚本>` 解析通过两份流程图和一份时序图。`git diff HEAD --check` 检查已跟踪变更通过。
- `uv run --locked pytest -q tests/test_sop_v07_api_contract.py tests/test_sessions.py tests/test_rounds.py` 通过 11 项。新增 [静态契约检查](../../../tests/test_sop_v07_api_contract.py)校验逐点状态、规则比例、引文和纪要样例。全量 pytest 仍在收集旧覆盖率测试时出现 `any 规则应为 1 条，实际 13 条`，涉及 3 个测试模块。见 [旧评测校验](../../../tools/sop_coverage/rules.py#L92)。

本轮验收范围是设计、公开契约和合成样例。后续联调需实测 Apifox 导入、补录更新与终审刷新、Agent 问答和案例抽取质量、端到端时延。
