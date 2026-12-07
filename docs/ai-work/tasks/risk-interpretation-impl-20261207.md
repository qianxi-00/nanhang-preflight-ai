# 2026-12-07 AI 风险解读（`risk_interpretation`）模块实现、控制台接入与测试服验收记录

基线提交：`bfc173d`（`dev` 分支）。在前期设计定稿（[设计方案与接口契约定稿记录](risk-interpretation-design-20261207.md)）基础上，完成 AI 风险解读后端模块、独立配置与安全隔离、Docker Compose 编排、统一测试控制台接入、Apifox 自动化测试用例补充，并推进 `192.168.16.69` 测试环境部署与真实模型端到端验收。

## 1. 架构与实现摘要

- **默认关闭与独立鉴权**：
  - `config.yaml` 中 `risk_interpretation.enabled` 默认 `false`（需显式开启），旧版 V0.7 子应用（`src/preflight_ai/app/sop_primary.py`）显式关闭 `risk_interpretation_enabled=False` 避免连接池泄漏。
  - 独立 Bearer Token `RISK_SERVICE_TOKEN`：缺失或与 `SERVICE_TOKEN`/`QA_SERVICE_TOKEN` 复用时返回 `503 SERVICE_UNAVAILABLE`；携带他模块凭证返回 `403 FORBIDDEN`；缺失或无效凭证返回 `401 UNAUTHENTICATED`（含 `WWW-Authenticate: Bearer`）。
  - 路由挂载在 `src/preflight_ai/app/risk_api.py`（`POST /api/v1/risk/interpret`），限制单请求体积 `request_max_bytes`（默认 `262144`），统一输出 OpenAPI `Problem` 9 类错误码。
- **32k UTF-8 预算裁剪与并发超时控制**：
  - `src/preflight_ai/modules/risk_interpretation/budget.py`：面向 `32,768` token 上下文与非思考模式（`model.capabilities.risk_interpretation.thinking: disabled`，`output_tokens: 2048`），总预算 `48,000` UTF-8 字节、事实上限 `44,000` 字节（超限直返 `422 INPUT_TOO_LARGE` 不静默截断）、知识软上限 `24,000` 字节（按 `\n` → `。`/`；` 边界裁剪并置 `knowledge_truncated=true`）。
  - `src/preflight_ai/modules/risk_interpretation/service.py`：单实例 `StructuredModel` 复用 + 路由注册 `('risk_interpretation', 'hiagent_risk_interpretation')`；`asyncio.Semaphore`（支持空闲快路径，修复 `queue_wait_seconds=0` 误限流）超等返 `429 RATE_LIMITED`；`asyncio.to_thread` + `cancel_event` 超时取消返 `504 MODEL_TIMEOUT`；脱敏日志不落业务原文与凭据。
- **4 级防幻觉校验 + 定向纠错重试**：
  - `src/preflight_ai/modules/risk_interpretation/validator.py`：依次执行（1）结构与空白清洗、（2）反模板与提示词回声检测、（3）手册条款与出处溯源（无 `knowledge_content` 时强制 `references == []` 且禁编造手册章节）、（4）座位/舱门/号位与带单位数值锚点校验（适配真实大模型常见中文表达如 `提前15分钟`/`58A-58C` 区间展开，同时硬拦截编造座位/舱门/号位/数值与越界条款）。
  - 首次校验不通过且剩余超时 `>= 5s` 时执行 1 次定向纠错重试；仍不通过则返回 `502 VALIDATION_FAILED`（`retryable: true`）。
- **Docker Compose 与统一测试控制台**：
  - `deploy/compose.v07.yaml` 与 `deploy/compose.local.yaml` 为 `api` 增加 `model.env`（`required: false`）与 `model-route` 只读挂载；`deploy/compose.hiagent-net.yaml` 将 `api` 接入 `hiagent_net`（`nanhang-hiagent-net`）；`deploy/compose.local.yaml` 对 `test-console` 使用 `CONSOLE_RISK_TOKEN:` 空值透传以免覆盖 `console.env`。
  - `tools/test_console/` 新增第 3 Tab「AI 风险解读」（纯会话态不入历史库）：内置 4 组 `SYN` 合成预设（双人舱门协作 `AND` + 手册依据、特殊旅客单因子 + 数组明细 + 无知识、航路复杂天气 `OR` + 多段手册、客舱设施保留故障 MEL `AND` + 省略 `factor_code`）、4 路并发一键实测（`Promise.allSettled`）、独立 `X-Target-Risk-Token`（严禁回退 `sop_token`/`qa_token`）、iPad 弹窗预览与 HiAgent 日志 `risk_interpretation` 能力筛选。

## 2. Apifox 测试用例补齐（项目 `9082858` · `main` 分支）

在模块 `9013877`、接口 `545325159`（`POST /api/v1/risk/interpret`）新增 7 条合成数据用例（全部通过 `apifox cli-schema validate test-case-create` 与 `apifox test-case get` 回读核验，`apifox test-case list` 共 `total: 7`）：

1. `439465535`（正向 `14877654`）：`正常-组合规则(AND)+手册依据-双人舱门操作协作`（6 条断言）
2. `439465598`（正向 `14877654`）：`正常-单因子(SINGLE)+数组明细+无手册依据-特殊旅客保障`（3 条断言，含 `$.references` `isEmpty`）
3. `439465654`（正向 `14877654`）：`正常-组合规则(OR)+多段手册依据-航路恶劣天气与颠簸风险`（3 条断言）
4. `439465671`（正向 `14877654`）：`正常-省略factor_code通用形态(AND)-客舱设施保留故障(MEL)`（2 条断言）
5. `439465678`（正向 `14877654`）：`正常-多因子复合(AND)-新乘务员与生疏航线资历组合`（2 条断言）
6. `439465683`（负向 `14877655`）：`异常-422参数校验失败-空factors列表`（3 条断言：`422` / `INVALID_REQUEST` / `retryable==false`）
7. `439465687`（安全性 `14877657`）：`异常-401鉴权失败-缺失或无效Token`（3 条断言：`401` / `UNAUTHENTICATED` / `retryable==false`）

## 3. 本地全量门禁验证结果

- **Python 全量测试**（`uv run --locked pytest -q`）：`1171 passed, 26 skipped in 112.50s (0:01:52)`（0 failed，exit code 0）
- **前端 JS 测试**（`node --test tools/test_console/web_test.mjs`）：`16 passed, 0 failed`（exit code 0）
- **契约与审查**：4 组 `SYN` 预设全部通过 `RiskInterpretRequest` 严格校验；完成 4 项审查修复（校验器真实模型常见表达误杀收窄、`sop_primary.py` 子应用模型泄漏、`queue_wait_seconds=0` 并发快路径、`openapi.json` 鉴权描述同步）并复验通过。

## 4. `192.168.16.69` 测试环境部署与真实模型端到端验收

> 待 69 测试环境部署与真实 HiAgent 网关实测完成后回填（含检出分支与 commit SHA、4 组预设逐条实测、4 路并发实测、鉴权与边界实测及 HiAgent 网关日志核验）。

## 5. 未验证项与下一步

- 待补充 69 测试环境真实模型端到端验收证据；
- 待业务侧基于测试服（`18117` / 控制台 `18118`）联调确认后，按单向分支流 `dev → test → prod → main` 晋级发布。
