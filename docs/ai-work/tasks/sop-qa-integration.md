# SOP 工作树与问答评审稿集成

## 计划（2026-11-25）

1. 以已经发布到 GitLab `dev` 和 `test` 的 `04012b0` 为基点，验证并提交 SOP 工作树的审查、纪要、调用预算和回放记录。
2. 在本地 `agent/integrate-sop-qa` 收录主工作区的问答接口、设计和 OpenAPI；更新相关文档链接和静态契约测试。问答实现仍处开发状态。
3. 核对集成提交文件范围和两边工作区状态。运行全仓测试和 OpenAPI 校验，记录当前可交付范围。

## 集成与验证记录（2026-11-25）

- SOP 审查、纪要、单次请求预算和回放记录合入提交 `91f8fb4`。本地集成分支以该提交为基础收录问答评审稿。问答接口说明和 OpenAPI 取自主工作区，设计稿中的需求引用适配当前仓库路径，原件和解析补丁仍由问答开发线管理。
- 问答契约为 OpenAPI 3.1，包含 5 条路径和 6 个 HTTP 操作。静态测试核对接口和鉴权分组、请求字段、HTTP 样例、SSE 事件及出处。`uv run --locked --offline --with openapi-spec-validator==0.9.0 openapi-spec-validator docs/modules/qa/openapi.json` 校验通过。补充检查解析了 5 份 Markdown 中的 34 个本地链接、13 个 JSON 示例和 1 张 Mermaid 流程图。
- `uv run --locked --offline pytest -q --tb=short --basetemp=.venv/pytest-sop-qa-integration` 通过 160 项，跳过 1 个需显式开启的 PostgreSQL 用例。
- 问答运行时仍在主工作区开发，验证范围为接口与设计文档。集成分支保存在本地。后续在独立分支验证问答运行实现与新契约，覆盖完整索引、SSE 轮次重放和模型联调。
