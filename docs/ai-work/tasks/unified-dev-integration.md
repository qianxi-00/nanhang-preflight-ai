# ABC 统一 dev 集成与验收记录

2026-12-02，用户批准[实施方案](../plans/2026-12-02-unified-dev-integration.md)。本记录逐阶段追加真实结果，未执行的不记通过。

## 状态

- [x] 复核 dev 与 A/B/C 锁定 SHA、已跟踪文件干净、Git 身份。
- [x] 通过 Orca 从锁定 dev 创建 `agent/abc-dev-integration-20261202`，计划落盘。
- [x] B：SOP/纪要合并及定向验证。
- [x] A：QA 合并、共享层整合及定向验证。
- [ ] C：Dify 合并、双后端组合及定向验证。
- [ ] 全仓、PG、PDF、Node、契约及独立审查。
- [ ] 正式镜像双后端/QA HTTP 隔离验收。
- [ ] 两后端真实主会 1 倍速回放、QA 实模及详细报告。
- [ ] 全部门槛通过后快进本地 dev，或保留候选和失败诊断。

## 接手与隔离

锁定 SHA 见方案，2026-12-02 20:50 +08:00 再次通过 `git worktree list --porcelain` 核实。根及三来源已跟踪文件均干净；根 `.dsh-ops/`、来源未跟踪缓存保留。Git 身份为现有 `Cao Ke <1964055097@qq.com>`，未修改。

Orca 新候选路径：`C:/Users/15146/orca/workspaces/NanHang/abc-dev-integration-20261202`。基线 `0abd922138c54fa5ceecd7815591246d414fbf83`。本地 dev、来源、test/prod/main 暂未移动。来源历史测试不当作本次结果；未启动真实模型。

## 集成记录

### 基线与 B

计划提交 `1f91e4b`；`uv sync --locked` 成功，基线 `tests/test_sop_v07_model.py` **4 passed**。以 SHA `3eec192e984ba707aaa3b000bdad2df8fb367f03` 合并，只有索引与 SOP runbook 文本冲突：保留 dev 的凭证台账、18128/18129 已停用说明和部署入口，再接入 B 的接收器校验、内部重跑、安全日志、排障及隔离 Compose 验收说明。不恢复旧的运行中候选端口描述。

第一次定向命令因 basetemp 父目录未建立，**19 passed / 56 setup errors**（`FileNotFoundError: [WinError 3]`），属于 runner 配置错误，未记通过。建立忽略目录 `.runtime/abc-integration/` 后复跑：

```powershell
uv run --no-env-file --locked pytest tests/test_sop_v07_model.py tests/test_sop_model_telemetry.py tests/test_sop_minutes_semantic_rerun.py tests/test_sop_v08_rerun.py tests/test_sop_local_deadline.py tests/test_sop_sender_operations.py tests/test_sop_settlement_invariants.py -q -p no:cacheprovider --basetemp .runtime/abc-integration/b-targeted --tb=short -rs
```

结果 **64 passed / 11 skipped，18.03s**；11 项为未配专用 PG 的显式门禁，后续必须补跑。日志 `.runtime/abc-integration/b-targeted.log`。B 合并提交 `080a92b`。

### A 与共享调用层

以 SHA `813f2f82eb0375c62e30322e6c5a508c36f38b5d` 合并。保留 A 的 AsyncClient factory、可取消请求、总预算、慢 DNS 隔离，合入 B 的 ContextVar、usage/耗时/诊断及 status/Retry-After。保留双方模型测试；将 B 的遥测注入接缝迁移到 A 的异步 factory，不加同步兼容层。迁移前实跑 **5 failed / 18 passed**，失败为 `unexpected keyword argument 'http_client'`，日志 `a-red.log`。

文档保留已核实的 18117 同端口 HTTP/HTTPS 发布事实；A 的旧服务器快照仅作历史参考，不当成当前状态。QA 的新设计、迁移、独立向量服务说明并入。

```powershell
uv run --no-env-file --locked pytest tests/test_sop_v07_model.py tests/test_sop_model_telemetry.py tests/test_qa_http.py tests/test_qa_v08_worker.py tests/test_qa_provider.py tests/test_qa_turns.py tests/test_qa_v08_gate.py -q -p no:cacheprovider --basetemp .runtime/abc-integration/a-targeted --tb=short -rs
```

结果 **65 passed，8.07s**，日志 `a-targeted.log`。此前误用不存在的 `tests/test_qa_worker.py` 的命令未运行任何测试，不记结果。A 合并提交 `10de92d`。

### C 冲突整合与回归

以 SHA `b81b56bb47e524341f83431c01238fdb07d0f088` 合并。工厂新增测试红测 **5 failed / 1 passed**，证实旧同步注入不兼容 A；按批准的双接缝修正工厂。保持 A QA 装配及独立 embedding/rerank，去掉 C 旧禁用条件；评测守卫同时保留异步工厂和 Dify 目的地/版本/profile 校验。

首次联合定向 **377 passed / 18 failed，47.33s**，日志 `c-targeted.log`：11 项为旧 C 假定失败立即终态而 B 已新增有限内部重跑；2 项为默认传输重试由 2 增至 4；5 项为 QA mock 的旧注入/serve 参数与旧 embedding 禁令。现已迁移至实际组合语义：验证重跑仍保持冻结绑定并最终唯一失败、按五次传输尝试验证、不放宽业务校验。该失败轮原样保留。

后续定向结果：

| 范围 | 本次结果 |
|---|---|
| 双接缝工厂、Dify、预算、工具、目的地守卫、SOP 绑定、OpenAI、遥测 | 326 passed，17.11s |
| QA 接缝迁移及两后端 × 四检索组合、独立服务故障、smoke 检查 | 83 passed，43.17s |
| 双协议合成网关新增回归 | 26 passed，14.21s；扩展定向 213 passed，28.16s |
| 一次性 PostgreSQL、补丁 PDF、通知、纪要恢复等组件定向 | 37 passed，93.57s，无跳过 |

### 首轮全仓与组件门禁

```powershell
uv lock --check --offline
uv run --no-env-file --locked pytest -q -p no:cacheprovider -rs --tb=short --basetemp .runtime/abc-integration/full-default
uv run --no-env-file --locked python -m evals.integration.components --weknora-source C:/Users/15146/AppData/Local/Temp/nanhang-weknora-v0.9.1-smoke --output .runtime/abc-integration/full-postgres-pdf -- .venv/Scripts/python.exe -m pytest -q -p no:cacheprovider -rs --tb=short --basetemp .runtime/abc-integration/full-postgres-pdf/pytest
node --test tools/qa_workbench/*.test.mjs
```

- 默认全仓 **1259 passed / 27 skipped，155.87s**，日志 `full-default.log`。跳过项为 PG/PDF 显式门禁。
- 一次性 PG + 补丁 PDF 全仓 **1285 passed / 1 skipped，281.65s**，日志 `full-postgres-pdf/run.log`。唯一跳过 `test_qa_v08_migration.py:291` 是仅适用 SQLite 的 CLI 目标检查，已在默认全仓执行；PG/PDF 门禁全部实跑。
- 解析器从 WeKnora 锁定提交 `71c32af9273482e0dad013d0e3bea2f4d719516c` 取文件、应用仓库补丁并只读挂载；实际文件 SHA-256 `0d33968857caa44540517b25f983138dd54d51b4b7f57ada3cf62227285508a5`。初次应用因 Windows CRLF 报 `corrupt patch`，使用 LF 临时副本后完成，不修改来源或现有解析服务。
- Node **18 passed**；两个正式 OpenAPI 文件校验有效；`uv lock --check --offline` 成功。
- Windows CRLF 差异检查使用 `git -c core.whitespace=cr-at-eol diff --check`，避免把行末 CR 当作新增尾随空格。
- 当前共享生产层独立 Spec 只读审查未发现确定 P0/P1/P2；尚不等于最终提交或新验收工具审查完成。

以上全仓发生在随后新增的本地 TLS 工具测试前；最终候选仍需按实际文件集合复核。本机 OpenAI 原配置为回环 HTTP，评测守卫仍要求 HTTPS：新增仅转发到原回环地址的隔离 TLS 辅助工具，不放宽守卫、不改真实上游或调用参数。缺失工具红测为 ImportError，补齐后 **5 passed，1.76s**，验证禁止非回环/歧义地址、原请求与 429 响应透传且不重试。尚未因此调用真实模型。

### 提交后复核与正式进程链路

C 合并及验收工具提交为 `aec469b`。提交后默认全仓 **1268 passed / 27 skipped，171.84s**，日志 `full-committed.log`；无失败。此前 1259 的数字属于提交前文件集合，不作为最终结果。

正式 Dockerfile + 隔离 Compose（本地假网关，五场景：全覆盖、跳过补录、含补录、重启恢复、持久失败）两种文本协议分别执行：

| 后端 | 结果 | 镜像 |
|---|---|---|
| OpenAI | `result=passed`，五场景均 passed | `sha256:fb82b7325783…` |
| Dify workflow | `result=passed`，五场景均 passed | 重新构建后执行 |

QA 合成资料实模 HTTP 检查（一次性回环 PostgreSQL、随机 schema、串行 `--parallel 1`、逐调用证据）：

| 后端 | 结果 | 业务调用 | 模型 HTTP | tokens | 峰值并发 |
|---|---|---|---:|---:|---:|
| OpenAI | passed | 8 | 9 | 5,412 | 1 |
| Dify workflow | passed | 8 | 11 | 5,499 | 1 |

覆盖 FAQ、文档推送/下载、逐字引文、unsupported、改名、替换、停用、删除、历史重放；Embedding/Reranker 未配置，故未启用对应分支，不能据此声明向量检索通过。

第一次 QA 冒烟因驱动脚本未注入 `qa_database_url` 而落到默认 SQLite 文件，Dify 轮出现“版本已有其他内容”；这是验收脚本缺陷，不是产品缺陷。已改为一次性 PostgreSQL 后重跑两后端并通过；默认 SQLite 文件已删除，未提交。

另外记录两项环境事实：

- `uv run` 启动的子进程在本机偶尔无法访问 Docker Desktop 命名管道（`permission denied ... npipe:////./pipe/dockerDesktopLinuxEngine`），而同一命令在 shell 或 `.venv/Scripts/python.exe` 下正常。验收驱动改用 `.venv` 解释器执行，未修改产品代码。
- OpenAI 后端生产适配器没有自定义 CA 设置，评测入口要求 HTTPS 且必须与批准地址完全一致；本地回环 HTTP 网关只能经上述隔离 TLS 转发测试。生产若使用私有 CA 的 HTTPS 端点，需要另加配置，本次不实现。
