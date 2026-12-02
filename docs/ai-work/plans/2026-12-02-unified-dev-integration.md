# ABC 三线合入统一 dev：实施与验收方案

2026-12-02，用户已审核批准。实施只在隔离候选 `agent/abc-dev-integration-20261202`；通过全部门槛后才快进本地 dev。执行证据见[任务记录](../tasks/unified-dev-integration.md)。

## 一、目标、基线与边界

维护统一 dev：`MODEL_BACKEND=openai` 默认使用 OpenAI 兼容接口；`MODEL_BACKEND=dify_workflow` 使用固定发布的 Dify 文本工作流。QA Embedding、Reranker 独立直连。切换使用停止认领、处理在途任务及有序重启，不加热切换、自动回退或后端重试。

锁定提交，合并不用移动的来源分支名：

| 角色 | 分支 | SHA |
| --- | --- | --- |
| 基线 | dev | `0abd922138c54fa5ceecd7815591246d414fbf83` |
| B：SOP／纪要 | agent/sop-minutes-next | `3eec192e984ba707aaa3b000bdad2df8fb367f03` |
| A：QA | agent/qa-next | `813f2f82eb0375c62e30322e6c5a508c36f38b5d` |
| C：Dify | agent/dify-model-gateway | `b81b56bb47e524341f83431c01238fdb07d0f088` |

接收已关闭修复，不改业务提示词、算法判断、金标或评分器。来源分支测试保留为交付证据，不能相加或代替集成验证。不推送、不晋级 test/prod/main、不部署 18117、不删除来源分支。原会话、交接快照和历史失败报告保留。

## 二、集成顺序及冲突处理

通过 Orca 从锁定 dev 创建独立候选工作树，保留合并历史，依次 **B → A → C**；每一步处理冲突并定向验证。共享文件只有协调者修改，模块行为可独立审查。

A、B 不含 dev 后续七个提交，包括 18117 同端口 HTTP/HTTPS 入口，必须三方合并，不能用模块目录覆盖 dev。两两预演的 11 个不同文本冲突文件只是风险清单，最终冲突和自动合并语义均须实查。

| 范围 | 处理原则 |
| --- | --- |
| 共享模型层 | A 的可取消异步请求、总预算、限时探测锁、每请求客户端生命周期为基础；叠加 B 调用遥测、任务上下文、传输诊断与 C 双后端工厂。 |
| QA Worker | 保留 A 并发、续租、轮次预算、维度、重排和维护命令，再接 C 工厂；删除旧的 Dify 文本禁止 Embedding 限制。 |
| SOP Worker/Queue/Runtime | 保留 B 失败缓存恢复、跨代计数、成功成品复用、重跑上限、fencing、唯一发布；叠加 C 冻结绑定及漂移检查。 |
| 评测 | 合并 A 异步批准客户端工厂与 C 批准目的地、workflow、profile 守卫。 |
| 配置及依赖 | 取有效并集，保留 B 运行依赖和锁文件调整；文档保留历史结论，更新当前统一后端和独立检索配置。 |

工厂采用 `create_structured_model(settings, *, http_client=None, http_client_factory=None)`：OpenAI 用异步 factory，Dify 用同步 client。互斥参数或错误后端注入立即报错，不静默忽略、不加同步转异步兼容层。业务同步调用形态、返回值、错误码、HTTP/SSE 契约不变。

保留 `TransportError(code, *, status=None, retry_after=None)`；QA 不加重试，SOP 仍由 Runtime 控制，Dify 客户端无重试/回退。Dify 文本不依赖 OpenAI base/key，保留模型身份字段；`--embedding-status` 不创建文本模型、不调模型、不写库；旧无绑定计划仅按 OpenAI 兼容规则继续；内部重跑不可改绑。

## 三、回归与隔离接口验收

先定向，再全仓，再正式进程链路；集成缺陷先补失败回归，再最小修复。测试接缝使用已批准的结构化模型公开接口、Worker、HTTP/SSE、真实数据库和接收器，不放宽断言。

- 模型层：探测缓存/锁等待、预算递减、慢 DNS/收包、取消、超时、截断、JSON/Schema、status/Retry-After、关闭与日志边界。
- SOP/纪要：缓存恢复、同代接管、跨代计数、冻结输入、成功正文及生成时间不变、旧租约拒绝、耗尽唯一失败；内部重跑、恢复和结算前配置变化不得发布错误绑定结果。
- QA：HTTP 装配/schema gate、租约、快照、引用、SSE、并发、维护及工作台只读隔离。
- sender：零读取/记录响应正文，大响应关闭、断线、隔离、会议顺序、人工重放及积压告警。
- 两文本后端 × 词项/Embedding/Reranker/两者并用，共八种协议替身组合；核对路由、独立配置、维度、调用数和失败行为，不做真实模型并发压测。

```powershell
uv sync --locked
uv lock --check --offline
uv run --no-env-file --locked pytest -q -p no:cacheprovider -rs --tb=short
node --test tools/qa_workbench/*.test.mjs
```

另跑真实 PostgreSQL 全仓、OpenAPI、文档链接和差异检查。PG 用一次性本地库及随机 schema，不接业务库。PDF 用加载仓库补丁的隔离解析实例，原三项逐字保真测试不变；不修改现有未打补丁服务。每次记录候选 SHA、命令、条件及 pass/fail/skip，关键验收不能用 skip 代替。

复用 B 正式 Dockerfile/隔离 Compose 五场景，为假网关补 Dify 协议，两后端分别验收。QA 另验真实 HTTP、Worker、PG、文件下载、回调、SSE；GET/回调/DB/outbox 对账、有序唯一、幂等和资源清理。上述通过后才启动真实模型。

## 四、双后端完整真实回放

复用真实主会 156 段已确认 ASR、合成补录 24 段、13 规则/43 要点，校验哈希。不重做 ASR、不改素材或规则。模拟业务后端请求算法服务，同一候选 SHA，OpenAI 后 Dify，全新会议和隔离数据库各一轮。

按原时间戳 1 倍速投递，主会 3 段/批、补录 2 段/批；投递与结果观察独立，不逐批等识别结果。主会全覆盖则依契约直接纪要，不强开补录。不恢复旧失败当新结果，不额外人工重跑整场；已有有限重试/内部重跑照常且全留痕。适配现有硬编码 Dify/同步客户端的工具，必要回放/报告工具纳入 Git，输入/凭据/产物留忽略目录。

执行前核对 OpenAI 端点、Dify 发布节点、固定 workflow/profile 和有效参数，确认 `deepseek/deepseek-flash` 实际模型一致；无法确认即停止实模，不将模型差异归因于适配器。共用输入 64,000 UTF-8 字节及既有协议开销口径、输出 32,768 token、单次 timeout 180 秒；任务 deadline、重试/重跑使用合并后的共同配置并冻结。不临时放宽时限、上限或校验。Dify 仍为单个文本 workflow，无向量/重排 workflow。

QA 两后端另用已有合成知识串行实模 HTTP 验 FAQ、引文、指代改写、unsupported、历史重放；与真实主会报告分开。

两份逐调用报告及一份对照总览包含：后端/模块/操作/阶段、task/call/run ID、完整 System/User/Schema/原始响应/业务校验结果、起止及客户端总耗时/HTTP 耗时/可得平台耗时、tokens/上限/结束原因/错误、重试/重跑/缓存与最终任务关联。未知留 null，超时用量不记零，节点时间不冒充客户端时间。完整正文只供本地 runtime 报告，不入 Git/聊天；请求头、凭据、私钥不进报告。原始证据和 DB 快照另存新目录，不覆盖历史五项失败。

## 五、合入门槛及失败处理

全部满足才更新本地 dev：三锁定来源为候选祖先且旧入口/发布历史保留；定向/全仓/PG/PDF/Node/契约/隔离接口通过；两后端主会所有应出结果业务任务最终成功、最终纪要可验证；QA 实模及回调/GET/outbox/引用对账通过；独立 Spec/Standards 无未关闭确定 P0/P1/P2。

内部尝试失败后按机制恢复可算业务成功，但保留失败尝试。合法 SOP 遗漏不等于任务失败，不能把成功写成全部覆盖/准确率 100%。

有业务失败则留候选、dev 不动，按请求/响应/状态/历史区分集成、环境、质量原因。集成缺陷本次修；算法/提示词/金标/评分器另给方案审批。不无限重试、不掩盖失败、不改历史。全通过后再核对 dev：仍在基线则快进；漂移则先纳新提交重验，不强制覆盖。

最终交付来源/候选 SHA、冲突记录、配置说明、完整验证、双后端回放/明细、未验证项和部署清单。来源分支/工作树保留，推送/部署/清理另行安排。
