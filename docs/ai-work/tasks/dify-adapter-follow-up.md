# Dify 适配器预算与错误诊断修复

日期：2026-12-02。工作树 `agent/dify-model-gateway`，接手 HEAD `9892696d9c9453a5187679b122d598629ae6b617`。用户已批准 C 的实现、回归和本地提交；所有合并等待用户另行通知。本任务不推送、合并、部署或操作其他工作树。未跟踪的 `pytest-of-hello_world/` 保留。

## 目标与实现约束

单次结构化调用的探测锁等待、客户端初始化锁等待、`/info`、`/parameters`、探测 POST、业务 POST 使用同一个单调时钟截止时刻。公开 `probe(timeout)`、`check_app(timeout)`、`run(..., timeout=...)` 独立调用时建立自己的预算，签名和返回契约保持不变。每次锁等待和 HTTP 请求前重算剩余时间，耗尽后抛出 `TransportError('MODEL_TIMEOUT')`；成功探测继续缓存，异常释放锁，不缓存失败。

在 Dify 传输错误上附带真实 HTTP 状态；只接受 Retry-After 的非负 delta-seconds 数值并封顶 30 秒，非法值和 HTTP 日期忽略。共享 `TransportError` 只补充可选 `status=None`、`retry_after=None` 属性，原 `TransportError(code)` 继续可用。客户端不重试、不回退、不切换后端，保持固定 workflow/profile/contract 校验、`trust_env=False`、禁止跳转、真实 usage 和日志脱敏。

内部使用绝对截止时刻和少量私有辅助函数，避免嵌套公开入口重新获得完整预算。HTTPX 的分阶段超时不等于远端工作流取消，客户端超时不能证明远端停止或不计费。

## 执行与验证计划

公共测试边界已由派发确认：`DifyStructuredModel.__call__/probe`、`DifyWorkflowClient.check_app/run`、错误对象属性；MockTransport 截获真实客户端发出的请求预算，受控单调时钟与同步原语模拟等待。生产代码若重新传完整 timeout、取消锁时限、缓存失败或丢失状态/Retry-After，回归应失败。

- [x] 预算切片：先新增请求预算递减的失败回归并确认旧实现失败，再最小修复；补齐锁等待、耗尽阻断、缓存、恢复、独立入口、注入客户端和关闭行为。
- [x] 诊断切片：先新增状态和 Retry-After 的失败回归，再扩展错误构造函数与 Dify 映射；覆盖非负值、负数、非法值、日期、非有限值和 30 秒上限，保留错误分类。
- [x] 定向回归：五个现有 Dify 文件、新增适配器文件和 `tests/test_sop_v07_model.py`；同时检查版本、profile、contract、截断、JSON/Pydantic、usage 和日志用例。
- [x] 环境与全量：`uv sync --locked`、`uv lock --check`；显式禁用 dotenv 和 pytest 缓存，使用已忽略的 `runtime/dify-adapter-follow-up/` 下独立 basetemp，执行 `uv run --no-env-file --locked pytest -q -p no:cacheprovider --tb=short -rs`。清除模型凭据，只运行合成数据与离线传输，不访问真实模型或付费网关。
- [x] 收尾：记录真实命令、红绿结果、skip、未验证项和集成注意事项，更新工作索引；`git diff --check` 后仅暂存自己的明确文件，按仓库现有 `Cao Ke <1964055097@qq.com>` 身份本地提交，SHA 与最终状态随回报提供。

## 执行记录

接手检查：分支、HEAD 与派发一致，已跟踪文件无改动；已读工作索引、架构、Dify 交接、接入计划及 SOP/QA 模块契约。调用方包括结构化模型、历史 ChatModel 与 SOP coverage 工具。现有 `TransportError` 是 `ExecutionError` 子类，现有日志能记录传输错误码；缺少的是状态和 Retry-After 属性。

协调者于本轮明确批准扩展写入范围：仅调整 `tests/test_qa_dify_worker.py` 一处和 `tests/test_dify_tools.py` 两处原先要求“每次请求等于完整 timeout”的断言。每个请求仍断言 connect/read/write/pool 四阶段一致，且 `0 < timeout <=` 本次入口上限；不同请求之间允许递减。保留请求内容、次数、路由、输出上限、QA 不重试和关闭断言；新增可控时钟回归独立验证预算逐步消耗。

### 根因与修复

原实现使用无时限 `with lock`，且 `/info`、`/parameters`、探测生成、正式生成分别得到完整 timeout。新增私有 `_Budget` 保存单调时钟截止时刻，四个公开入口只在最外层建立预算，嵌套调用复用同一对象；两个锁均用剩余时间限时获取，获得后再检查并在异常路径释放。请求发送前重新计算剩余时间；成功响应和结构化校验后检查是否已迟到，不接受迟到成功、不缓存失败探测。

瞬时 HTTP 408/429/5xx 继续映射为 `MODEL_UNAVAILABLE`，增加实际 `status` 和有限非负数值 `retry_after`，上限 30 秒；非法值、负数、非有限值和 HTTP 日期保持未知。连接错误和网络超时仍分别为 `MODEL_UNAVAILABLE` / `MODEL_TIMEOUT`，其 HTTP 状态和重试提示为 `None`。共享层只对 `TransportError` 构造函数增加两个可选关键字及属性，原调用保持兼容。没有添加重试；现有日志的错误码、HTTP 状态、真实 usage、截断诊断与脱敏行为均保留。

### 红绿证据与验证命令

预算红测先于实现：`uv run --no-env-file --locked pytest tests/test_dify_model_budget.py -q -p no:cacheprovider --tb=short -rs --basetemp runtime/dify-adapter-follow-up/red-budget`，结果 **1 failed**；旧实现的四次请求预算为 `[10, 10, 10, 10]`，期望为 `[10, 9, 7, 4]`。修复后同一回归通过，补齐边界用例后该文件 **37 passed**（`green-budget-boundaries`）。

诊断红测先于构造函数与映射改动：`uv run --no-env-file --locked pytest tests/test_dify_model.py -k 'transient_http or retry_after or transport_diagnostics or unknown_status' -q -p no:cacheprovider --tb=short -rs --basetemp runtime/dify-adapter-follow-up/red-diagnostics`，结果 **27 failed, 114 deselected**，失败原因为 `AttributeError: 'TransportError' object has no attribute 'status'`。实现后更换 basetemp 为 `green-diagnostics`，结果 **27 passed, 114 deselected**。

最终验证前按 `Settings.model_fields` 和常用模型凭据前缀清除测试进程配置、密钥、代理以及 `QA_TEST_*` / `SOP_V07_TEST_*` 真实服务 opt-in；工作树根目录不存在 `.env`，`uv` 使用 `--no-env-file` 和 `UV_OFFLINE=1`。在忽略的 `runtime/dify-adapter-follow-up/offline/sitecustomize.py` 中注册 Python audit hook，通过测试进程 `PYTHONPATH` 加载，阻断外部 DNS/套接字，只允许测试自建的 loopback 服务。新增适配器回归另以 MockTransport 和禁止真实 HTTP/DNS 的 fixture 隔离，无真实 Dify 或付费模型调用。

```text
uv sync --locked
uv lock --check
uv run --no-env-file --locked pytest tests/test_dify_model.py tests/test_dify_tools.py tests/test_dify_eval_guard.py tests/test_sop_dify_integration.py tests/test_qa_dify_worker.py tests/test_dify_model_budget.py tests/test_sop_v07_model.py -q -p no:cacheprovider --tb=short -rs --basetemp runtime/dify-adapter-follow-up/targeted
uv run --no-env-file --locked pytest -q -p no:cacheprovider --tb=short -rs --basetemp runtime/dify-adapter-follow-up/full
git diff --check
```

`uv sync --locked` 成功（75 packages resolved / 74 checked），`uv lock --check` 成功（75 packages resolved）。定向结果 **357 passed in 20.69s**，无 skip；全量结果 **928 passed, 11 skipped in 67.58s**。输出保留在忽略的 `runtime/dify-adapter-follow-up/targeted.txt`、`full.txt`。`git diff --check` 通过，仅有 Git 的 LF→CRLF 提示，未产生空白错误。

全量 skip 明细：

- `tests/test_qa_integration.py:61`：1 项，缺少 `QA_TEST_DOCREADER_ADDRESS`，未运行真实 PDF 集成。
- `tests/test_qa_weknora_pdf.py:47`：2 项，同上，未运行真实 parser 测试。
- `tests/test_sop_v07_postgres.py:124` / `:200`：1 + 2 项，未设置 `SOP_V07_TEST_POSTGRES`。
- `tests/test_sop_v08_notify.py:16`：4 项，未设置 `SOP_V07_TEST_POSTGRES`。
- `tests/test_sop_v08_postgres.py:16`：1 项，未设置 `SOP_V07_TEST_POSTGRES`。

只暂存明确的八个任务文件；生成的日志、basetemp 和网络阻断 helper 均留在忽略的 `runtime/`，不提交。Git 现有身份为 `Cao Ke <1964055097@qq.com>`；未修改 Git 身份、其他分支或工作树。

## 未验证与后续集成

本任务只验证 C 的适配器；不修改 QA Worker、向量/重排、SOP Queue/Runtime、纪要图或提示词。QA Worker 的文本 Dify 与向量直连组合，以及与 A/B 分支的共享模型改动，留给协调者在用户允许合并后集成；本任务结果不得称为三方集成通过。不做真实模型质量评测和生产验收。
