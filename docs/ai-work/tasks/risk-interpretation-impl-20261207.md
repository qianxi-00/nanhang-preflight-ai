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

### 4.1 部署拓扑与配置变更

- **检出分支与镜像**：`/data/caoke/nanhang-preflight-ai` 切换并同步至 `dev` @ `77bc633`（`77bc6330fedd0f397e3a80264a5735120bcd9a24`），按 69 既有 release 惯例创建 `/data/caoke/.nanhang-sop-v07/releases/77bc6330fedd0f397e3a80264a5735120bcd9a24/`，构建镜像 `nanhang-sop-primary:77bc633` 并仅重建重启 `api` 与 `test-console`（原有 `deploy.sh`/`config.yaml`/`api.env`/`console.env` 均留有 `*-20261207` 备份，`worker`/`qa-worker`/`sender`/`ingress`/`postgres`/`hiagent-mock` 无中断运行）。
- **模块启用与安全隔离**：
  - `/data/caoke/.nanhang-sop-v07/config/config.yaml` 显式启用 `risk_interpretation.enabled: true` 及 `model.capabilities.risk_interpretation.thinking: disabled`；
  - 生成独立随机 `RISK_SERVICE_TOKEN`（43 字符，与 `SERVICE_TOKEN`/`QA_SERVICE_TOKEN` 严格区分，未在任何日志或输出打印明文），同步写入 `api.env` 与 `console.env`（`CONSOLE_RISK_TOKEN`）；
  - `nanhang-sop-v07-api-1` 挂载 `model.env` / `model-route:ro` / `config:ro`，并同时接入 `nanhang-hiagent-net`、`nanhang-sop-v07_default`、`nanhang-sop-v07_ingress`（保留 `sop-api` alias）。
- **基础健康与既有业务回归**：
  - `GET http://192.168.16.69:18117/healthz` → `200 OK`（`17ms`）
  - `GET http://127.0.0.1:18118/healthz` → `200 OK`（`6ms`）；`GET /api/config` → `200 OK`（`has_sop_token: true`、`has_qa_token: true`、`has_risk_token: true`、`has_hiagent_mock: true`）
  - 既有 SOP：控制台 `GET /api/sop/history?limit=1` → `200 OK`；直调 `GET /api/v1/sop/meetings/health-probe-nonexistent`（带 `SERVICE_TOKEN`）→ `404 Not Found`（鉴权与路由正常）
  - 既有 QA：直调 `POST /api/v1/qa/suggestions`（带 `CONSOLE_QA_TOKEN`）→ `200 OK`（`{"items":[]}`）

### 4.2 逐条真实模型实测（4 组 `SYN` 合成预设 · 全部 `200 OK`）

经测试台 BFF（`POST /api/risk/interpret`）通过真实 HiAgent 网关（`deepseek-flash`、`thinking=disabled`）执行：

| # | 预设 ID | HTTP | 算法耗时 / 墙钟耗时 | `knowledge_truncated` | 要点数 | 出处（`references`） | 结果摘要 |
|---|---|---:|---:|:---:|---:|---|---|
| 1 | `risk-preset-door-coop` | `200` | `5602ms` / `5642ms` | `false` | `6` | 3 条（`2.3.3`、`3.3.1.5（10）-（12）`、`3.3.2.1`） | 准确覆盖 `SYN3102`、`A330-300`、`AT3/L4(95天)`、`AT4/R4(70天)` 双新放单督导与口令复核 |
| 2 | `risk-preset-special-pax` | `200` | `6646ms` / `6667ms` | `false` | `7` | **`[]`**（无知识严守零编造） | 准确覆盖 `SYN5208`、`51A(WCHC)`、`61C(UM/8岁)`、`58A-58C(STCR)` 与 `58A(DBML)` |
| 3 | `risk-preset-weather-diversion` | `200` | `9657ms` / `9671ms` | `false` | `8` | 3 条（`4.2.3`、`4.2.4`、`5.4.2`） | 准确覆盖 `SYN6805`、`28 kt` 侧风、`1200 m` 能见度、`EDR 0.48`、`FL310-FL350` 与备降重庆江北 |
| 4 | `risk-preset-cabin-mel` | `200` | `6644ms` / `6658ms` | `false` | `6` | 2 条（`6.8.3.2`、`6.8.5.1`） | 准确覆盖 `SY7412`、前厨房 2 号烤箱（`SIM-MEL-OVEN-02`）与 `32B`（`SIM-DEF-01`），省略 `factor_code` 正常通过 |

### 4.3 4 路并发真实模型实测

并发同时发送全部 4 组 `SYN` 预设，**4/4 全部 `200 OK`**，**总墙钟耗时 `6712ms`**（无 502、无 429 限流）：

- `#1 risk-preset-door-coop`：`200`，算法 `6646ms` / 墙钟 `6673ms`（`7` 要点、`3` 出处）
- `#2 risk-preset-special-pax`：`200`，算法 `6658ms` / 墙钟 `6704ms`（`7` 要点、`0` 出处）
- `#3 risk-preset-weather-diversion`：`200`，算法 `6649ms` / 墙钟 `6688ms`（`7` 要点、`0` 出处）
- `#4 risk-preset-cabin-mel`：`200`，算法 `4115ms` / 墙钟 `4164ms`（`6` 要点、`2` 出处）

### 4.4 鉴权与边界实测（直调 `http://192.168.16.69:18117/api/v1/risk/interpret`）

- 不带 Token → `401 UNAUTHENTICATED`（`retryable: false`）
- 携带 `SERVICE_TOKEN` → `403 FORBIDDEN`（`retryable: false`）
- 携带 `QA_SERVICE_TOKEN` → `403 FORBIDDEN`（`retryable: false`）
- 合法 `RISK_SERVICE_TOKEN` + `factors: []` → `422 INVALID_REQUEST`（`retryable: false`）

### 4.5 HiAgent 网关日志核验

查询 `GET /api/hiagent/logs?capability=risk_interpretation&limit=20` 返回 `200 OK`，共 `9` 条记录全部满足 `capability="risk_interpretation"`、`thinking="disabled"`、`status="success"`、`code=0`、`http_status=200`、`transport="async"`、`upstream_model="deepseek-flash"`：

- 首次模型结构能力探测 1 条（`run-9bc8a16f3f984b10bbfaeeb648280b74`）：`cost_ms=738`、`cost_token=183`；
- 业务请求 8 条（4 逐条 + 4 并发，均一次通过 4 级校验、0 次纠错重试）：单次 `cost_ms` 范围 `2946–7484ms`，单次 `cost_token` 范围 `1330–1728`。

## 5. 未验证项与下一步

- **未验证项**：超长知识（`> 24,000` UTF-8 字节触发 `knowledge_truncated: true`）与真实业务侧并发联调（当前 4 组 `SYN` 合成预设均为未裁剪场景，裁剪逻辑已由本地单测覆盖）；内网真实生产 HiAgent（非 `hiagent-mock`）实测。
- **下一步**：通知业务后端基于 `192.168.16.69`（API `18117` / 测试控制台 `http://192.168.16.69:18118`「AI 风险解读」Tab）与 Apifox 项目 `9082858` 开展联调，确认后按单向分支流 `dev → test → prod → main` 晋级发布。
