# SOP 统一封口与结果推送契约修订

范围：只更新接口文档、机器契约、设计、静态契约测试和 Apifox 独立 AI 分支。不改运行时，不部署，不动已共享的主版本和旧联调用例。

1. 核对需求、原型和原 IDL，固定两阶段封口、候选范围、三种纪要触发路径。
2. 更新模块 OpenAPI、中文示例、流程/算法设计和投递协议，补契约验收；旧 Demo 明示版本差异。
3. 验证契约和示例后，在南航项目新契约分支同步 SOP 模块，核对接口和模型读回、原 main 不变。
4. 记录命令、验证边界、Apifox 位置及后端联调待办。

## 交付与验证

- 后端评审从[单独的接收接口文档](../../modules/sop_review/backend-result-receiver.md)开始：一个固定的 `POST /api/v1/sop-provider/task-results`，按 `main.final`、`supplement.live`、`supplement.final`、`minutes.final` 分流。四种成功示例和失败示例均为合成数据。独立鉴权、重复/乱序、成功写库才回 `204` 在同一处说明；[可靠投递方案](../../modules/sop_review/push-draft.md)单列算法侧职责。
- [中文接口说明](../../modules/sop_review/api.md)、[OpenAPI 3.1 契约](../../modules/sop_review/openapi.json)、[算法设计](../../modules/sop_review/design.md)和[验收表](../../modules/sop_review/acceptance.md)对齐。主会与补录均用最终分句批封口；补录只检查主会原遗漏规则的待补要点；整场纪要读取所有阶段原文、复查全部规则，结果与纪要一起发布。已部署 V0.7 仍需独立 `main/end`，不能混用两版协议。
- `uv run --no-project --offline --with openapi-spec-validator==0.9.0 python -m openapi_spec_validator docs/modules/sop_review/openapi.json` 通过；相同隔离环境运行 `.runtime/sop08-validate.py`，59 个 HTTP 样例通过 JSON Schema Draft 2020-12。校验器是临时工具，不是项目依赖。Mermaid 解析器验证了流程图、时序图、纪要流程图。
- 契约测试 `PYTHONDONTWRITEBYTECODE=1 .venv/Scripts/python.exe -m pytest -q -p no:cacheprovider --tb=short --basetemp=.runtime/v08-test/pytest-lead-update tests/test_sop_v07_api_contract.py`：13 项通过。全仓回归 `PYTHONDONTWRITEBYTECODE=1 .venv/Scripts/python.exe -m pytest -q -p no:cacheprovider --tb=short --basetemp=.runtime/v08-test/pytest-final`：212 通过、1 跳过。93 个 Markdown 本地链接和 `git diff --check` 通过。验证的是接口约束、例子和既有实现回归，不是新业务回调已成功联调。
- Apifox：南航 `9082858` → SOP 模块 `8950149` → 独立 AI 分支 `ai/20261126-from-main-sop-phase-seal-push-v08`（`8909508`）。分支读回 4 个入站操作（`540860896`、`540860897`、`540860899`、`540860900`）和 1 个出站接收端（`541868450`）。仅该分支移除了旧 `main/end`（`540860898`）；main 仍可读到旧路径，未合并、未更新旧场景及 QA 接口。
- Apifox 最终读回：回调的 12 个请求示例与本地 IDL 逐值相同，四种事件与任务类型的条件约束，以及 `MinutesBlock` 的 paragraph/qa/case 分支必填项均已核对。回调使用独立安全方案 `2034857` 与不含真实值的调试变量。main 的模块 OpenAPI 导出前后逐字节不变（SHA-256 `36e684b5eba6da4b327657cb89b4ff3845c4b831e065121731a3dbe659002069`）。Apifox 导出仍标为 3.0.1、共享元数据版本为 `0.7.0-draft`，未保留 4 处 requestBody.description，且导出残留零引用的 `MainEndRequest`；该独立分支中旧模型和旧端点均已不可查询。正式字段约束及解释以本地 0.8.0 IDL 和后端手册为准。
- 未实现、未部署或实测 V0.8 网络投递；下一步由后端确认各环境的 HTTPS 地址和专用凭证交付方式、事务提交/幂等约定、最大请求体和重试保留期，再联调三条纪要触发路径及重复/乱序/中断恢复。
