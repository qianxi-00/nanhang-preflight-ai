# Dify 模型中间层实施与合成验收

## 范围与授权

用户已批准原实施方案及分阶段改造，并允许在本机 Docker 部署 Dify 1.20.0、自行导入、编辑、发布工作流及运行合成测试。沿用 `agent/dify-model-gateway`；本轮不切换 18117、不发送真实业务原文、不推送或发布生产环境。

## 接手续点（2026-12-01）

- 根工作树 `dev` 为 `0abd922`，Dify 工作树为 `fdcd3b5`，接手时 Dify 工作树干净。
- 已存在 `fe71cf1` 方案、`8d59582` 设置与测试、`fdcd3b5` 共享客户端实现。上轮的测试数字仅作历史记录，本轮重新验证。
- `runtime/dify-local/src` 已准备上游源码、Compose 本地覆盖和随机内部凭证；接手时没有本地 Dify 容器，镜像拉取尚未齐全。
- 原提供方会话与交接快照仅只读参考，不恢复、修改或删除。

## 执行计划

1. 核对方案、共享客户端、业务调用链及现有测试；确认实际缺口。
2. 审查并修复共享核心，以公共客户端和现有运行接口的契约测试验证。
3. 启动独立本地 Dify 1.20.0，完成工作流导入、模型配置、发布与合成验收。
4. 接入 SOP/纪要、QA、旧接口及离线工具；冻结任务模型绑定，保持原重试和校验语义。
5. 完成离线全量回归、记录真实模型与模拟验证的区别，并更新运行说明及工作索引。

## 命令与结果

- `uv sync --locked`：锁文件解析成功，现有依赖完整；未新增依赖。
- 共享核心原基线：限定测试 `112 passed`；全量 `683 passed, 11 skipped`。
- 独立 SPEC/质量审查发现：失败状态在校验 outputs 后分流，导致 `failed + outputs:null` 误分类；截断分支在记录 usage 前抛错，导致用量日志缺失。
- 增加六个公共客户端回归场景，红阶段为 `6 failed, 38 passed, 70 deselected`，失败原因与缺口一致。
- 最小修复：先分流已知失败状态，未知/缺失/非终态按协议不兼容处理；成功响应的 usage 在 finish_reason 前读取；实际输出超过请求上限时仅记录固定字段告警，仍按原结束原因处理。
- 修复后限定测试：`118 passed`；全量：`689 passed, 11 skipped`，跳过项为 DocReader 三项、未设置 PostgreSQL 测试配置八项。
- 独立复核：SPEC 和代码质量通过；额外 16 个状态/绑定场景、8 个 cap/日志场景通过。
- 本地 Compose 预检通过；仅 nginx 发布 `127.0.0.1:18190`。PostgreSQL、Redis、sandbox、ssrf_proxy、web 已启动；其余镜像仍在拉取。

## 2026-12-02：本地集成与真实 Dify 合成验收

共享核心基线为 `28ce89f701767d7aba1820687415d2144d500e89`。本次将以下已交付提交以 `git cherry-pick --no-commit` 集成到同一 Dify 工作树，无冲突；根工作树 `dev` 及三个交付分支未改动，没有新增提交或推送。

| 来源 | 提交 | 集成内容 |
|---|---|---|
| SOP/纪要 | `ea2e8990cf33b478f17a3b0556f5f98fdb0044e3` | 共享工厂、任务模型绑定冻结、租约恢复和结算前漂移检查 |
| QA | `ca9d8b483136b65efcdeb22fdf3200ceb23598c9` | 按后端检查配置、共享工厂、拒绝尚未支持的 Dify Embedding 组合 |
| C2/C4/评测 | `15ffeeef4dae4f1fe137b9761c4e1f8e5d94e2f0` | 共用 Dify transport、有序多轮转录、usage 校验、缓存绑定隔离和精确目的地 guard |

分项实施证据分别见 [SOP](dify-sop-integration.md)、[QA](dify-qa-integration.md)、[工具](dify-tools-integration.md)。SOP 原独立审查通过；QA/工具的集成复核发现 `ModelConfig.display()` 仍输出未经校验的原始 Dify base，误填 userinfo/query/fragment 时可将凭据信息写进报告。新增三项公共配置输出测试，先得到 `3 failed, 52 deselected`；最小修复为复用非敏感 `model_binding()['base']`，非法地址显示为 `None`，请求仍由共享客户端拒绝。

另外一次独立只读审查发现 `compare.py` 新增包导入破坏了原直接脚本入口，属于 P2 回归。新增子进程测试，在其他工作目录、无 `PYTHONPATH` 下直接执行脚本的 `--help`，红阶段为 `1 failed, 31 deselected`、错误 `ModuleNotFoundError: No module named 'evals'`。仅在直接脚本模式补齐仓库根路径后，评测 guard 测试 `32 passed`；模块执行模式不变。

独立审查随后复核此修复及子进程回归测试，结论为原 P2 可关闭；独立运行该单测 `1 passed`。首次单测运行曾因系统临时目录权限在 setup 阶段失败，改用独立临时目录后通过。最终指定范围没有其他已确认的 SPEC 或质量问题。

### 合并后离线回归

| 命令 | 结果 |
|---|---|
| `uv sync --locked` | 成功，75 个锁定包解析、74 个已安装包检查；未增依赖 |
| `uv run --locked pytest -q tests/test_dify_tools.py tests/test_dify_eval_guard.py tests/test_qa_dify_worker.py tests/test_sop_dify_integration.py tests/test_dify_model.py --tb=short` | `288 passed`，20.50 秒 |
| `uv run --locked pytest -q -rs`（首轮集成） | `863 passed, 11 skipped`，64.69 秒 |
| `uv run --locked pytest -q tests/test_dify_eval_guard.py --tb=short` | 入口修复后 `32 passed`，2.96 秒 |
| `uv run --locked pytest -q -rs`（入口修复后最终回归） | `864 passed, 11 skipped`，69.92 秒 |
| `node --test tools/qa_workbench/*.test.mjs` | `17 passed, 0 failed` |
| `git -c core.whitespace=cr-at-eol diff --check` 及 `--cached --check` | 通过；保留工具文件原有 CRLF |

11 个跳过项仍为真实 DocReader PDF 三项、未设置 `SOP_V07_TEST_POSTGRES` 的 PostgreSQL 八项。测试临时目录显式指向本工作树忽略的 `runtime/pytest-integration`。既有未跟踪 `pytest-of-hello_world/` 保留、不暂存；根目录 `.dsh-ops/` 未操作。

### 本地 Dify 实例

- 项目 `nanhang-dify-local`，运行目录为根仓库的 `runtime/dify-local/`；实际 `/info` 返回 `1.20.0`。唯一发布端口为 `127.0.0.1:18190`，数据库、Redis、API 和插件端口未对外发布。
- 已完成控制台初始化、安装 `langgenius/openai_api_compatible:0.0.87`、配置容器访问宿主机模型网关、导入三节点 DSL、发布应用和签发应用 API key。模型为本机已配置的 `deepseek/deepseek-flash`；没有向模型发送业务原文。
- 控制台发布名称最多 20 字符，最初把 21 字符的 profile 当作发布名称而得到 422，现使用独立短名称；导出接口默认返回二进制包，现显式指定 `format=yaml`。Agent 后台的本地随机服务密钥改为 URL-safe base64 编码的 32 字节，使服务正常启动；未打印密钥。
- 首个 profile `nanhang-local-json-v1` 的模型插件输出声明为 8192，C4 首阶段请求 32768 时被明确拒绝：`Model Parameter max_tokens should be less than or equal to 8192.0.`。没有降低 C4 原预算；根据模型元数据更新本地插件配置、另发 profile `nanhang-local-json-v2` 后，C4 五阶段合成调用通过。后续 SOP/纪要合成复测使用 32768 输出上限，最终本地 `client.env` 同步为 64000 输入字节预算、32768 输出上限。此结果不证明模型持续输出满额 32768 token 的容量。
- 运行凭据仅在 `runtime/dify-local/admin.json`、`client.env` 及 Compose `.env`；它们和全部本地测试脚本、回执均被根仓库 `runtime/` 忽略，不纳入提交。不要把 `admin.json` 或 `client.env` 内容贴入聊天或日志。

### 真实模型的合成检查

运行时将 `PYTHONPATH` 指向 Dify 工作树，使用该树 `.venv/Scripts/python.exe` 执行根仓库 `runtime/dify-local/` 中的脚本。

| 检查 | 实测结果 |
|---|---|
| `live_acceptance.py all` | 在 v1/v2 两个 profile 上通过共享工厂启动 probe、两种动态枚举 Schema、C2 dict 返回、缺参数 400、错误 key、未知版本和 profile 漂移检查；最终 v2 同时通过五阶段检查 |
| 动态输出上限 | 请求 64/128，实际 completion_tokens 为 64/128，均返回 `finish_reason=length`；共享客户端映射为可重试 `MODEL_OUTPUT_LIMIT` |
| 长中文输入 | 合成载荷 50232 字节，首尾标记均完整取回；未据此声明 500000 字节上限可用 |
| 多轮转录 | 一条合成纠错记录正确保留先前 marker 并按最后要求改值；三项 usage 为非负整数 |
| 平台 SSE | 收到开始及成功结束事件，结束事件版本 ID 与请求一致；客户端生产路径仍是 blocking |
| `publication_check.py` | 编辑 profile 后发布生成新版本；旧固定版本继续返回旧 profile；新版本配旧 profile 被拒绝，配新 profile 成功；最后恢复原 profile 并刷新 `client.env` |
| `live_acceptance.py stages` | `stage0/a/b/c/d` 均一次调用通过原 JSON/引文校验；usage 分别为 897/1304/764/402/583 total_tokens |

合成检查回执为 `runtime/dify-local/acceptance-*.json`，不包含 API key 或业务原文。发布后的 `client.env` 是当前运行配置来源，历史回执的 workflow ID 只标识当次测试版本，不能据其覆盖当前配置。

### SOP/纪要业务合成路由与质量边界

`flow_acceptance.py` 使用仓库自写的三条合成 fixture，通过本地真实 API、队列和 worker 调用 Dify；目的地 guard 仅批准本地 base、固定 workflow 和 profile，不运行 sender，不连接业务服务。

- 首次输出上限 8192：七项事件中六项任务成功，补录后的纪要任务为 `MODEL_REQUEST_REJECTED`。检查 Dify 失败运行后确认是底层网关报告推理输出耗尽 8192 token 限额，平台以失败运行返回，未提供正常的 `finish_reason=length`。原始回执保留在 `acceptance-flow-cap8192.json`；没有篡改失败映射或增加隐式重试。
- 将本地合成输出上限设为 32768 后复测：`all/skip/supplement` 三条路由均符合预期，七项终态均为 `succeeded`，用时 170.77 秒。此处的通过仅指运行和路由。
- **质量门槛没有通过：** `supplement-all` 的补录终审漏覆盖一项、规则结论不符一项；最终纪要也漏一项覆盖及一项关键事实。其他两条路由的 fixture 质量计数无错误。任务成功不能当作内容全部正确。
- 额外用相同本机模型、`json_mode`、32768 输出上限直接调用 OpenAI 后端，对补录 fixture 做对照。三项任务均成功，用时 86.09 秒，但复现相同的补录漏覆盖、规则结论和纪要关键事实缺失，回执为 `acceptance-baseline.json`。这提供了直连也存在问题的证据，不能据单样本断言所有质量差异已排除。
- 本轮遵守保持算法和提示词不变的边界，未为使评测变绿而放松引用校验、改写 fixture/gold 或调整业务判定。进一步修正补录指代与事实召回、代表性质量/成本评测仍是切换前工作。

## 未验证与下一步

- 离线契约、真实 Dify 合成调用和生产业务质量分别记录；已知补录合成质量问题仍未解决，未进行真实业务样本质量/成本基准，也不把一条转录纠错判成原生多轮语义等价。C4 全量切换仍以代表性样本五阶段质量评测为门槛。
- 用户原 Dify 0.11.0 不具备当前客户端使用的固定版本运行路径，且已发现其动态上限不生效；本轮没有实现或宣称旧版兼容，也没有改动用户原实例或环境文件。使用该旧实例须另做独立兼容配置及验收。
- Embedding 目前未启用；Dify 文本后端与向量配置组合会明确拒绝，其独立工作流不计入已完成的文本迁移。
- blocking 超时后平台可能继续执行、产生费用；本轮未增加取消、exactly-once 或自动直连回退。
- DocReader PDF 三项与 PostgreSQL 八项仍待相应测试环境。真实业务样本、推送晋级、18117 切换和生产内网平台协议不在本轮自动执行范围。

## 2026-12-02 补充：三模块真实 HTTP 与质量口径复核

- 按用户要求补充模拟业务后端、真实算法 HTTP API、正式 Worker、独立临时 PostgreSQL、真实 Dify/模型、HTTPS `204` 回调和 QA SSE。分阶段 37 条断言通过，17 次 SOP/纪要与 5 次 QA 业务模型调用全部成功；7 个最终结果及 8 条 SOP 事件对账通过。完整命令、失败试跑和回执见 [补充验收记录](dify-http-acceptance.md)。
- 这是分阶段验收：原整轮完成 SOP/纪要后，QA 初始化工具因测试连接未显式指定 schema 拒绝继续。补齐独立 schema 后 QA 单独重跑通过；原整轮失败回执保持不变，分阶段汇总另外核对绑定、实际模型调用和数据库快照。没有把单次脚本退出失败改称整轮通过。
- 前文“质量门槛未通过”“关键事实缺失”记录的是旧回执的自动金标评分，不足以证明生产业务语义缺陷。新核实发现该 plumbing fixture 的“第二项”缺少唯一口头先行词，纪要评分又依赖完整子串及块角色；需要先裁决金标。新调用已保留实际判负解释与回读证据。此次 HTTP 运行的三份纪要已标注事实均通过，只有补录末检保留该歧义点评分偏差，不能据单次结果外推稳定缺陷或质量达标。
- 已形成 [补录质量诊断、验收澄清与条件化修复方案](../plans/2026-12-02-supplement-quality-diagnosis.md)，独立只读复核通过。按用户要求仅出方案，不修改算法、提示词、fixture/gold 或降低引文要求。先裁决与双后端代表样本对照，再决定是否修复。
- 本轮本地 Dify 1.20.0 只有一个三节点文本工作流，实际模型标识为本机网关的 `deepseek/deepseek-flash`，不是用户旧 Dify 的 `deepseek-chat`。旧版兼容、Embedding、真实 DocReader 和真实业务/生产验收仍不在本轮通过范围；没有新增提交、推送或切换 18117。

## 2026-12-02：分支归并与真实回放归档

用户要求三个 Dify 子分支合入集成分支并完成剩余回放计划。本轮先重新运行全量离线回归，结果 `864 passed, 11 skipped`（98.23 秒）；Node `17 passed`，报告脚本 `8 passed`。跳过项仍是 DocReader/PDF 3 个及 PostgreSQL 8 个显式环境门禁。

原 `--no-commit` 集成的 23 个文件形成提交 `937b5da`，随后保留来源历史合并：SOP `8f785f7`、QA `4771ff8`、工具 `96a999d`。工具合并有四处内容/新增文件冲突，核对发现差异仅为此前集成审查修复的直接脚本入口、base 脱敏及其测试；保留已回归版本。`git diff 937b5da 96a999d` 无差异，三个来源分支均为集成 HEAD 的祖先。没有推送、合并到 dev 或切换 18117；三个来源工作树保持干净并保留。

真实主会回放已完成终态与回调对账归档，见[完整记录](dify-real-meeting-acceptance.md)：全部 180 段与冻结原文一致，14 个事件 confirmed、连续且与 GET 相同；新增 75 条对账检查通过，保留原 5 个失败，最终 `completed=true`、`reconciliation_passed=true`、`passed=false`。报告含全部 68 次调用及唯一任务关联；第 68 次模型超时未录到响应，按未知值保留。纪要任务在独立终审阶段耗尽 600 秒，未生成最终纪要。没有为归档再调用模型或修改质量代码。

当前用户截图中的执行、对账和报告计划已收尾；业务质量/容量达标、旧版兼容、Embedding、DocReader 及生产切换仍是独立未通过事项。运行产物在根仓库 `runtime/Dify真实主会回放-20261202-04-完成对账/`，交接入口见[分支交接](../handoffs/dify-model-gateway-follow-up.md)。
