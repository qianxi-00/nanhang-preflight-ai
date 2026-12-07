# 2026-12-07 AI 风险解读（`risk_interpretation`）设计方案与接口契约定稿记录

基线提交：`bfc173d`（分支 `dev` / `test` 已同步至 69 测试环境）。目标：基于最新版 `航前协作需求规格说明书V0.7.docx`、《风险因子详情-20261204.xlsx》（18 个风险因子）与前后台原型，完成 `risk_interpretation` 模块架构设计、契约定稿与 OpenAPI 3.1.0 规范制作，并按 Apifox 导入门禁完成校验。

## 1. 已确认的设计决策

1. **调用模式（同步直返无状态）**：采用 `POST /api/v1/risk/interpret` 同步 HTTP 200 直返；非思考模型单条耗时约 2–5 秒，算法侧不建任务表、Worker 或出站回调，定时刷新/单因子变更/状态管理/缓存复用与单条重生成均归业务后端。
2. **请求粒度（单条已触发规则）**：每次调用对应 1 条已触发风险规则（支持单因子及 `AND`/`OR` 多因子组合），业务端可并发请求、先完成先渲染。剔除后台 3 分页、前台 8 分类、`因子更新频率`及`启用状态`等纯展示冗余字段。
3. **通用因子数据结构与可选 `factor_code`**：`factors[].factor_code` 设为**选填**（仅用于可选日志聚合，不强制前后端同步枚举表）；`factors[].source_data` 采用 schema 无关的非空 JSON 对象或数组，统一覆盖 Excel 中 14 个一期有效因子、4 个橙色暂缓因子（`#4/#13/#17/#18`）以及后续任意扩展规则。
4. **知识依据解耦**：与本仓 `qa` 知识库严格解耦，仅消费请求中业务透传的选填 `rule.knowledge_content`；留空则仅依据已确认源数据作答并禁止编造《客舱乘务员手册》章节号。
5. **HiAgent 2.6 与 32k 上下文预算**：复用统一非思考工作流（`capability="risk_interpretation"`、`thinking="disabled"`）；按 `32,768` tokens 控制预算（输出预留 `2,048` tokens，安全输入上限 `48,000` UTF-8 字节）。事实源数据（`flight` + `factors` + `ai_prompt`）高于 `44,000` 字节时直接拒收 `422 INPUT_TOO_LARGE` 而不静默截断；仅超长 `knowledge_content`（软上限 `24,000` 字节）按段落/句边界裁剪并回传 `knowledge_truncated: true`。
6. **输出与 4 级反幻觉核验**：输出 `risk_summary` + `briefing_points` + `references`（无知识则 `[]`）；经结构、防模板/提示词泄露、知识条款溯源与关键事实锚点 4 级核验，未通过时在剩余时限内定向纠错重试 1 次，仍不过则返回 `502 VALIDATION_FAILED`（`retryable: true`），严禁发布半成品。

## 2. 本次交付文件

- [架构与算法设计文档](../../modules/risk_interpretation/design.md)
- [业务后端接口说明（0.1.0）](../../modules/risk_interpretation/api.md)
- [OpenAPI 3.1.0 契约文件](../../modules/risk_interpretation/openapi.json)
- [仓库与数据边界说明](../../architecture/README.md) · [工作索引](../README.md)

## 3. 验证与待办

- **自动化校验结果**：
  - `docs/modules/risk_interpretation/openapi.json`：OpenAPI `3.1.0` 解析通过，13 个唯一 `$ref` 全部有效，6 个 Schema 均通过 JSON Schema Draft 2020-12 校验；4 个请求示例与 11 个响应示例（`200/401/403/422/429/502/503/504`）全部通过对应 Schema 校验。
  - **Apifox 导入前质量指标**：`info.title="航前协作 AI 风险解读接口"`、`paths=1`、`operations=1`、`schemas=6`、`responses=7`、`writes=1`、`withBody=1`、`emptyObjectBodies=0`、`tags=["AI风险解读"]`。
  - 链接与合规扫描：5 篇关联 `.md` 文档相对链接 `broken=[]`，密钥/敏感串扫描 `SECRET_HITS=[]`，仅使用合成航班与模拟数据。
- **Apifox 导入与回读验证（已完成 · `main` 分支）**：
  - 导入至项目 `9082858`（「南航」`main` 分支 `8899213`），自动新建独立模块 `9013877`（「航前协作 AI 风险解读接口」）；
  - 导入计数：`apiCollection` `item.createCount=1, folder.createCount=1, ignoreCount=0, errorCount=0`；`schemaCollection` `createCount=6, ignoreCount=0`；`responseCollection` `createCount=7, ignoreCount=0`；`securitySchemeCollection` `createCount=1, ignoreCount=0`；`endpointCase` `createCount=1`；
  - 回读核验：`project get` 模块数 `4`；`endpoint list` 接口总数 `11`；`endpoint get 545325159` 确认 `POST /api/v1/risk/interpret`（`tags=["AI风险解读"]`）请求体 `#/definitions/334817356` 与 4 组示例、200 响应 `#/definitions/334817360` 与 3 组响应示例及 7 类引用错误响应均完整入库；`schema get 334817356`、`334817359` 确认 `TriggeredFactor.required=["factor_name","source_data"]`、`factor_code` 可选与 `source_data` 自由结构一致。
- **下一步**：与业务后端及需求侧评审对齐契约后，开展第二阶段模块代码与单测实现；当前工作区文档变更待按需随后续提交一并纳入 `dev`。
