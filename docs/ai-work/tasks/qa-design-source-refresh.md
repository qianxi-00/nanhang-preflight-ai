# QA 架构文档源码核对

## 计划

1. 以 `agent/qa-next` 当前 HEAD 核对正式入口、Worker、问答、文档入库、数据库和本机调试台。
2. 更新[智能问答设计](../../modules/qa/design.md)，用 Mermaid 表达组件、问答时序、检索、推送、内容版本切换和数据关系。保留部署、业务验收与后续技术评测的边界。
3. 校验 Mermaid、相对路径、接口契约和最终差异，在本记录登记命令与结果。

## 实施与验证

- `docs/modules/qa/design.md` 已按当前 `agent/qa-next` 源码更新，覆盖 FastAPI 入口、三类 Worker、双向凭证、HTTP(S) 固定源、同步账本、FAQ 发布、文档状态、WeKnora DocReader、词项与可选 JSON 向量检索、问答编排、引用校验、SSE 重放、迁移、调试台边界和 ER 关系。
- 使用 Mermaid 11.17.2 解析四张流程图、两张时序图和一张 ER 图。通过本地浏览器页面检查七张图渲染所得 SVG，全部具有有效的视图尺寸。Node 脚本另核对设计文档和任务记录中 51 个相对链接的目标。
- `UV_CACHE_DIR=.runtime/uv-cache uv run --locked pytest -q tests/test_qa_api_contract.py` 验证结果为 `18 passed in 0.15s`。
- `git -c core.autocrlf=true -c core.safecrlf=false diff --check` 通过。本次变更范围为设计文档、工作索引和本任务记录。
