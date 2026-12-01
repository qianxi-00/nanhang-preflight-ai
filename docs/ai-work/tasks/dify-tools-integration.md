# Dify 改造 2c：旧 ChatModel、离线评测及目的地授权

日期：2026-12-01。工作树：`C:/Users/15146/orca/workspaces/NanHang/dify-tools`；分支：`agent/dify-tools`；起点：`28ce89f701767d7aba1820687415d2144d500e89`。

## 目标与边界

执行已批准的 [模型网关方案](../plans/2026-12-01-dify-model-gateway.md) §4.2–4.6、§6.1–6.2 的 2c 部分。沿用公共接口 `ChatModel.__call__`、`HttpChatClient.complete` 和 `approved_model_client` 三个已批准测试接缝。HTTP 只复用共享 `DifyWorkflowClient`，保留 C2 的 dict / ModelFailure、C4 五阶段及纠错校验、原 OpenAI 行为。模型平台字段统一经 `Settings` 读取。

只修改授权文件及必要相邻工具元数据代码、相关测试和本记录。共享核心、worker、Queue、算法、提示词、公共索引/README/runbook、环境文件及其他工作树不改。Embedding 未启用，不涉及。全部模型测试使用 `httpx.MockTransport` 和合成数据，不调用真实模型、网络或服务器。

## 实施计划

- [x] 核对适用约定、架构/模块契约、批准方案和真实调用链；`uv sync --locked` 建立本工作树环境。
- [x] C2 纵向红→绿：MockTransport 证明无需 OpenAI base/key、返回 dict、错误仍为 ModelFailure；最小接入共享 transport，保持原 OpenAI 分支。
- [x] C4 纵向红→绿：集中 Settings、120 秒/16384 tokens/并发 5 默认与旧构造兼容；单轮角色原样、多轮按 role/content 有序转录；三项 usage 严格校验；截断和绑定变化拒绝；保留五阶段/纠错校验，明确非原生多轮等价。
- [x] 目的地 guard 纵向红→绿：明确批准 Dify 精确 base、发布 workflow/profile；仅 GET info/parameters 与固定 POST run；拒绝重定向、越界路径和 payload 地址；保留旧 DeepSeek 白名单。报告写非敏感 binding，所有新增长连接由调用方释放。
- [x] 执行针对测试、完整 `uv run --locked pytest -q -rs`、方案要求的 Node 测试及 `git diff --check`；自审范围、脱敏和资源释放，记录未验证项后仅暂存明确路径并本地提交。

## 初始核对

- `git status --short`：无输出；`git branch --show-current`：`agent/dify-tools`；`git rev-parse HEAD`：上述基线。
- Git dir 与 common dir 不同，确认为既有独占 linked worktree；不另建分支/工作树。
- `git config --get user.name` / `user.email`：已有 `Cao Ke` / `1964055097@qq.com`，不改身份。
- `Test-Path .env`：False；不读取 root `.env`。
- 本记录是本分支唯一工作记录；公共工作索引由主会话集成时更新。

## 验证记录

测试前将 `TMP` / `TEMP` 指向本独占工作树内 `runtime/pytest-dify-tools`，不在 root 工作树创建文件。后续 uv 命令设 `UV_OFFLINE=1`；pytest 未提供真实 PostgreSQL / DocReader 集成参数。所有新增模型 HTTP 测试只用 `httpx.MockTransport` 和合成输入。

| 命令 / 阶段 | 实际结果 |
|---|---|
| `uv sync --locked` | 退出 0；本工作树创建 `.venv`，安装 74 个锁定包；唯一构建为本地项目。随后 `UV_OFFLINE=1` 再跑同命令，退出 0，75 resolved / 74 checked |
| `uv run --locked pytest -q tests/test_dify_tools.py`（C2 红） | 退出 1，9 failed / 1 passed；Dify 接入及 HTTP 注入尚不存在，旧 OpenAI 正常 |
| `uv run --locked pytest -q tests/test_dify_tools.py tests/test_rounds.py tests/test_sessions.py`（C2 绿） | 退出 0，17 passed |
| `uv run --locked pytest -q tests/test_dify_tools.py --tb=short`（C4 红） | 退出 1，29 failed / 10 passed；原配置错误要求 Dify 提供 OpenAI base/name |
| `uv run --locked pytest -q tests/test_dify_tools.py tests/test_sop_coverage_judge.py tests/test_sop_coverage_cli.py tests/test_sop_coverage_pipeline.py --tb=short`（C4 首轮绿） | 退出 0，53 passed |
| `uv run --locked pytest -q tests/test_dify_tools.py tests/test_dify_eval_guard.py --tb=short`（guard / 资源与缓存红） | 退出 1，22 failed / 39 passed；缺精确授权参数、跨 profile 误复用缓存、CLI 失败未关闭连接 |
| `uv run --locked pytest -q tests/test_dify_tools.py tests/test_dify_eval_guard.py tests/test_sop_v08_eval.py --tb=short`（guard / 资源与缓存绿） | 退出 0，73 passed |
| `uv run --locked pytest -q tests/test_dify_eval_guard.py -k eval_clis --tb=short`（三个入口红） | 退出 1，3 failed；两个 CLI 不识别授权参数，旧 compare 尚未接 guard |
| 针对 C2/C4、guard、旧轮次/会话及 V0.8 评测回归（首次） | 退出 0，94 passed |
| `uv run --locked pytest -q tests/test_dify_tools.py tests/test_dify_eval_guard.py --tb=short`（坏 manifest 红） | 退出 1，2 failed / 69 passed；final replay 和 compare 在读取 manifest 失败时留下已建连接。随后将本地文件读取及目录创建移至客户端创建前 |
| 针对回归（修复坏 manifest 后） | pytest 退出 0，108 passed。该组合命令的后续 PowerShell 通配符搜索报 os error 123，原始 `git diff --check` 报 CRLF 空白提示；两者都不是 pytest 失败，见下文 |
| `uv run --locked pytest -q -rs`（首轮全量） | 退出 0，760 passed / 11 skipped，55.75s；此后仅补充响应 workflow 漂移、传输异常、显式零 usage、精确 base 边界测试 |
| `uv run --locked pytest -q tests/test_dify_tools.py tests/test_dify_eval_guard.py tests/test_rounds.py tests/test_sessions.py tests/test_sop_coverage_judge.py tests/test_sop_coverage_cli.py tests/test_sop_coverage_pipeline.py tests/test_sop_v08_eval.py tests/test_sop_v08_final_replay.py --tb=short`（最终针对） | 退出 0，120 passed，13.43s |
| `node --test tools/qa_workbench/*.test.mjs` | 退出 0，17 passed / 0 failed / 0 skipped |
| `uv run --locked pytest -q -rs`（最终全量） | 退出 0，772 passed / 11 skipped，81.95s；跳过为真实 DocReader 3 项、PostgreSQL 8 项 |
| `git diff --exit-code 28ce89f --` 共享核心、`src/preflight_ai/app`、`src/preflight_ai/modules`、工具 prompts、公共 README/环境示例/工作索引 | 退出 0，无输出；受保护路径未改 |
| `git -c core.whitespace=cr-at-eol diff --cached --check` | 明确路径暂存后退出 0，无输出；仅有授权的 10 个文件 |

`git ls-files --eol` 确认三个被改的 `tools/sop_coverage/{config,judge,cli}.py` 原索引与工作树都是 CRLF；仓库 `core.autocrlf=true`，未设置 `core.whitespace`。原始 `git diff --check` 因这些新增行的 CR 报 trailing whitespace；为保留原文件行尾，不全文件换行重写，使用 `git -c core.whitespace=cr-at-eol diff --check`：退出 0，无输出。PowerShell 的文件匹配改用 `rg ... tests -g '*postgres*' -g '*docreader*'`，退出 0。

收尾再次核对既有 Git 身份仍为 `Cao Ke` / `1964055097@qq.com`，本工作树 `.env` 仍不存在。使用明确的 10 个路径 `git add -- ...` 暂存，提交说明为“避免 Dify 工具调用绕过旧契约和目的地授权”；最终提交 SHA 以本分支 `git log -1` 及交接回复为准。未创建新分支、未改 Git 身份或公共配置、未执行 push/merge。

## 实现与自审

- `platform/model.py`：Dify 只调用共享 `DifyWorkflowClient.run`；追加 JSON 对象约束、严格要求 dict，错误保留 `ModelFailure`。原 OpenAI 请求字段和异常分支不变。默认调用按次关闭自建连接，因此旧 worker 无需改动；评测注入的客户端由外部上下文释放。
- `tools/sop_coverage/config.py`：新增平台配置只从 `Settings` 获取，无散落 Dify 环境读取；超时仍用原工具解析与回退规则，保留 120 秒、16384 tokens、并发 5，旧七个位置参数兼容。`display()` 仅增加非敏感 Dify binding。
- `judge.py`：单轮 system/user 内容原样保留；多轮仅转录非 system 消息为有序 role/content JSON 数组，system 明示按最后纠错要求返回当前 JSON。三项 usage 逐项要求真正的非负 int，拒绝 bool、浮点、字符串、负数及缺失；显式零可通过。共享 transport 的截断、协议、profile/workflow 不符及传输错误转为 `ChatError`，不复制 HTTP 或增加内层重试。Dify binding 纳入缓存指纹，防止同模型名下复用另一发布配置的结果；旧 OpenAI 缓存身份不变。
- `cli.py`：仅在构造 Judge/Pipeline 与运行周围补 `finally: client.close()`，包括失败路径。五阶段、原提示词、证据校验、纠错与重试逻辑不变；MockTransport 集成验证虚构引文仍触发纠错，stage0 上限仍为 32768，其余阶段为 16384，纠错轮 usage 正确累计。
- 三个评测入口均按后端选择共享工厂/ChatModel；Dify 必须额外提供精确 `--approved-model-base`、`--approved-workflow-id`、`--approved-profile-id`，或相应 `SOP_EVAL_APPROVED_MODEL_BASE`、`SOP_EVAL_APPROVED_DIFY_WORKFLOW_ID`、`SOP_EVAL_APPROVED_DIFY_PROFILE_ID` 审批配置。它们是目的地审批信息，不能代替 `Settings` 中的模型配置。
- guard 只允许批准 base 下 `GET /info`、`GET /parameters`、`POST /workflows/{批准版本}/run`。拒绝越界路径/方法/查询、latest、额外 wire payload 地址字段、运行中绑定变化和重定向。业务正文中出现 URL 只是文本，不被当成端点。显式批准的内网 HTTP 可用；默认禁止环境代理，TLS 保留系统或指定 CA 校验。final replay 的旧 DeepSeek 模型/key/base 白名单继续有效。
- 报告增加不含 key 的 `model_binding`；V0.8 配置指纹也包含该绑定。所有新增持久客户端路径都经实际 `is_closed` 断言检查，包括重复调用、CLI 正常结束、流水线异常及坏 manifest。

## 未验证项与交接

未进行真实 Dify 联调、C4 五阶段/纠错语义质量评测、性能/成本评测或生产验收。离线契约通过不代表原生多轮等价，也不构成真实样本目的地授权。11 项跳过分别涉及真实 DocReader（3）及 PostgreSQL（8），不以跳过冒充通过。

主会话集成时更新公共工作索引、README/环境示例及运行手册；本分支按授权不改这些公共文件。共享核心、worker/Queue、业务算法和提示词由各自负责人继续维护；本次无需提出核心修改。后续须单独批准合成实例联调及 C4 真实模型质量评测；未达质量门槛时不能宣布 C4 全量切换。保留本工作树和分支，只作授权的本地提交，不 push、不 merge、不部署。
