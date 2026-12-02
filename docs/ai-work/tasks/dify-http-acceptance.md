# Dify 三模块合成文本 HTTP 联调补验

> 验收范围更正（2026-12-02）：本轮输入是合成转写文本和合成 TXT 知识资料，没有输入真实会议音频，也没有生成或识别合成音频。本文的真实 HTTP、真实 Worker 和真实模型只描述执行链路，不表示使用真实会议资料。37 条执行断言及 22 次业务模型调用不能作为真实会议质量验收或“录音 → ASR → 算法”的完整端到端验收。用户要求主会使用真实会议，只有补录可用合成素材；补验进度见[真实主会补验记录](dify-real-meeting-acceptance.md)。

## 请求与边界

2026-12-02：核实 Dify 工作流数量、实际模型及 SOP、协作纪要、智能问答的模型调用覆盖；补充模拟业务后端的完整接口测试。质量瑕疵仅调查并形成修复方案，不实现业务算法、提示词或金标修改。

测试边界沿用既有 `tests/test_qa_integration.py`、`tests/test_qa_workbench.py` 和 `evals/sop_review/v08_eval.py`：正式 HTTP API、真实 Worker/队列、持久化结果、HTTPS 业务接收端和 QA SSE。仅用仓库自编合成数据和本地获准模型。监听回环地址，不访问 18117 或真实业务后端。

## 已完成步骤

1. 核实应用列表、发布工作流图、模型与配置；重新盘点三模块模型工厂和非模型分支。
2. 复用三路由合成 fixture，经真实 TCP API 提交规则与转写；实际 Worker 调 Dify，任务轮询与 HTTPS `204` 回调逐项比对。
3. 经正式 QA 推送接口建立 FAQ/文档，使用已有首批对账确认工具；验收精确/语义 FAQ、文档下载入库和回调、文档回答、历史指代、SSE 重放、改名和停用。
4. 分开记录任务执行、模型调用和内容金标分数。对照现有同模型直连回执定位质量问题，提出最小修复计划；不修改质量代码。

## 执行方式

运行入口：主仓库被忽略的 `runtime/dify-local/http_acceptance.ps1`，调用同目录 `http_acceptance.py`。PowerShell 创建独立临时 PostgreSQL 16、只绑定随机回环端口，以进程环境变量传连接串，设置 `PYTHONPATH` 为实施工作树并使用该树 `.venv/Scripts/python.exe`。结束时导出合成数据库并停止本次创建的容器；不连接 Dify 自身库或现有业务库。

脚本读取主仓库 `runtime/dify-local/client.env`，不输出凭据。真实 Dify 请求限制在该文件指定的本机 base、发布版本和 profile；模拟业务回调使用临时自签证书且客户端显式信任该证书，不关闭 TLS 验证。

接收端只模拟业务后端和原件下载，模型响应不模拟；API、算法 Worker、索引与回调处理均复用正式实现。TXT 原件按现有正式路径解析，不调用 DocReader。输出为 `runtime/dify-local/acceptance-http.json` 与同目录下按时间命名的 `http-*` 合成证据目录。

## 结果

2026-12-02，分阶段真实 HTTP 验收通过，共 **37 条执行断言、22 次成功业务模型调用**。同一个已发布工作流/profile，模型响应未模拟。原整轮在完成 SOP/纪要后停于 QA 首批对账的显式 schema 保护校验；修正测试库配置后单独重跑 QA，没有把原失败回执改写为通过，也没有重复已通过的 SOP 模型调用。

| 项目 | 本轮证据 |
|---|---|
| 工作流/模型 | 应用清单仅 1 个 workflow，`start → llm → end`；`deepseek/deepseek-flash`；profile `nanhang-local-json-v2`；两阶段版本绑定完全相同 |
| SOP/纪要 | 22 条断言；全覆盖、跳过补录、使用补录三路径；7 个最终结果均 succeeded；1 个补录实时结果 succeeded；8 条事件全部 confirmed、顺序连续且快照等于 GET |
| SOP/纪要模型 | 17 次业务模型调用均成功；同目录 `sop-calls.json` 保留合成请求和结构化结果 |
| QA | 15 条断言；联想、精确 FAQ 零模型调用、语义 FAQ、真实 TXT 下载与入库、processing/completed HTTPS 回调、文档回答及引文、指代改写、SSE 重放、请求 ID 冲突、改名不重索引、停用及历史引用均通过 |
| QA 模型 | 5 次业务模型调用均成功：FAQ 匹配 1、回答 3、改写 1；QA 单独回执耗时 17.28 秒 |
| 内容评分 | 本轮只有补录末检的歧义要点出现 `missed_coverage=1`、`wrong_rule=1`；三份纪要的已标注事实在本次词面评分中均通过。不能据此宣称真实业务语义质量通过 |
| 环境与清理 | 每阶段用独立临时 PostgreSQL；业务回调为真实 HTTPS；临时库已导出合成快照并停止，未访问 18117 |

主仓库运行产物：

- `runtime/dify-local/acceptance-http-sop-before-qa-bootstrap.json`：SOP/纪要 22 条断言全部通过，原整轮 `passed:false` 及 QA 初始化失败仍保留。
- `runtime/dify-local/acceptance-http-qa.json`：补齐显式 schema 后 QA 独立重跑，`passed:true`。
- `runtime/dify-local/acceptance-http-summary.json`：`http_summary.py` 重新核对两份绑定、断言、7 个最终结果、实际模型记录和数据库中 8 个 confirmed 后生成的分阶段汇总，`passed:true`；明确保留源整轮的停止原因。
- 两份回执的 `artifacts` 指向实际合成请求、模型结果与 `database.sql`。QA 重跑命令为根目录 `runtime/dify-local/http_acceptance.ps1 -QaOnly`；汇总由实施工作树 `.venv/Scripts/python.exe` 执行根目录 `runtime/dify-local/http_summary.py`。

既有离线回归 `864 passed / 11 skipped`、QA 调试台 `17 passed` 属前一集成轮结果，本轮没有将它们重报为新执行。已有协议实测和同模型直连对照见 [总任务记录](dify-model-gateway-implementation.md)。

## 试跑与验收脚本修正

- SQLite 首轮真实并发出现 `database is locked`，未将其归为 Dify 故障，也未修改业务存储层；失败回执保留在主仓库 `runtime/dify-local/acceptance-http-sqlite.json`。最终改用独立 PostgreSQL，以符合正式部署的行锁并发路径。
- Python 子进程无 Docker named pipe 权限，容器创建改由本次 PowerShell 包装器执行；连接串不经 stdout，运行结束在 `finally` 关闭该容器。
- QA 首批对账工具拒绝缺少显式 schema 的 PostgreSQL 连接，属于预期保护行为。本轮只给独立测试库创建 `acceptance` schema，并显式设置连接 `options=-csearch_path=acceptance`；保留保护逻辑。就绪检查使用 TCP，避免把 PostgreSQL 初始建库阶段的临时 Unix socket 服务误判为正式可用。
- 验收接收器原来把会议 ID 错当事件顶层字段，现按 `body.task.meeting_id` 关联；过窄的固定事件数断言也已修正。真实并发允许 `supplement.live`，现在验证全部 `event_seq` 连续、最终事件顺序正确、每个快照与 GET 相同；实时事件另外验证没有百分比。对应原始试跑回执分别保留为 `acceptance-http-harness-envelope.json` 和 `acceptance-http-harness-live-events.json`，不把这些脚本错误当成算法服务失败。
- 独立只读审查发现 SSE 合法心跳可能使原解析器抛 `StopIteration`、合法的“30天”可能被“三十天”字面断言拒绝，以及关闭失败可能遗留 `passed:true`。仅修测试脚本：忽略 SSE 注释/空块、认可该合成事实的两种等义表达且继续严格核对来源、退出资源成功后才标成功，异常明确置 false。三种 SSE 格式及三种天数表达的纯内存检查 `6 passed`，未改正式 SSE 或事实生成代码。

## 质量结论修订

原 Dify 与同模型直连回执的补录评分相同，不能据此判为接入引入的质量回归。该 plumbing fixture 的“第二项也已完成”没有明确口头先行词，其 gold 又直接要求清点覆盖；纪要事实还依赖完整子串和块角色，评分失败不自动等于语义丢失。

本轮保留的新成功模型调用明确给出“第二项”指代不清的解释，并经历 `needs_context`、定向回读、仍然 `uncovered`。因此不能将“缺少回读”直接认定为这次原因。先完成金标裁决和明确正负例、同模型双后端对照，再决定是否修算法。完整 [诊断与条件化修复方案](../plans/2026-12-02-supplement-quality-diagnosis.md) 已形成，独立只读复核通过；本轮未实施质量算法、提示词或 gold 修改。

## 未验证与下一步

本轮验证本地 Dify 1.20.0，不是用户旧 Dify 0.11.0 实例；当前适配器的固定版本路径不兼容旧实例。工作流里使用的模型标识是本机网关已有的 `deepseek/deepseek-flash`，不是旧实例的 `deepseek-chat`，没有将二者混为同一个测试模型。

三模块当前启用的文本 LLM 调用已接入共享后端并经上述实际接口测试；精确 FAQ 和检索等非生成步骤按原逻辑处理。Embedding 未启用，也未声称完成其迁移；PDF/Word 真实 DocReader、真实业务后端、授权业务原文质量、长场景容量/成本及切换验收未由本轮覆盖。离线工具既有 C4 五阶段合成实调不替代代表性质量评测。

后续先审议质量方案中的金标与代表样本，再决定修复和切换。代码仍在 `agent/dify-model-gateway` 本地集成工作树，未新增提交、推送或改变生产配置。

## 2026-12-02 调用级报告补充计划

用户要求参照主仓库 `runtime/SOP准确率评测-v08-C-60e0a8760d2e/` 的报告，查看每次模型调用的输入、输出、耗时等明细。

1. 对照原报告的章节和展开结构，核实录制器与本地 Dify 可恢复字段；不复制参考目录中的真实会议原文进本轮合成报告。
2. 只读提取本地指定应用的执行/LLM 节点记录，按本轮两阶段时间范围、原始 payload 和结构化结果关联 22 次业务调用；保留历史试跑/探测附录及匹配依据。
3. 输出离线 HTML、机器可读 JSON 和来源说明；逐次列出 system/user、Schema、原始及校验后输出、工作流/节点耗时、token、结束原因和执行 ID。客户端墙钟耗时未记录时明确留空，不以平台耗时代填。
4. 核对记录总数、关联唯一性、已知合成标记、输入输出完整性与敏感值；验证 HTML 展开/筛选和可读性。不额外调用模型、不修改质量代码。

### 调用级报告结果及适用范围

调用报告已生成到主仓库 `runtime/Dify三模块联调明细-20261202/`。HTML 为 `04-Dify三模块调用明细报告.html`，机器可读记录为 `02-逐次调用明细.json` 和 `03-本轮22次业务调用.json`。来源是该测试应用执行记录的只读导出；本轮 22 次逐一关联，历史附录 139 次包括合成探测及失败试跑，不是 139 次业务调用。每次保留完整输入、原始输出和校验结果；客户端墙钟耗时未记录，平台耗时不能替代。该报告仍然只证明合成文本接口联调，不证明真实会议或音频链路验收。相关生成脚本及原始回执保留，不将后续更正改写成一次已经完成的真实会议测试。
