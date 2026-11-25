# V0.7 静态 SOP 与协作纪要 Demo

## 实施计划

- 从 `dev@120772f` 创建独立工作树。保留旧 Demo 的离线回归入口。以 [接口说明](../../modules/sop_review/api.md)、[OpenAPI](../../modules/sop_review/openapi.json) 和 [算法方案](../../modules/sop_review/design.md) 为实施依据。
- 以实际 HTTP 作为契约测试边界，以 API、Worker、PostgreSQL 与模型替身作为流程和恢复测试边界。先接通入会、收稿、主会封口、补录和纪要受理，再验证状态、游标、幂等及错误口径。
- 用 LangChain 连接已配置模型。用 LangGraph 实现分组审查、逐点证据归并及独立纪要流程。中文证据回放使用合成文本。补录范围固定为主会原遗漏，纪要与整场覆盖同事务发布。
- 运行全量测试和 PostgreSQL 故障回放。校正旧评测对规则覆盖模式的过时断言。完成实时模型的两条合成联调和内网 HTTPS 冒烟。
- 将已验证提交部署到 `192.168.16.69` 下新的 Git 工作副本 `/data/caoke/nanhang-preflight-ai`，跟踪公司 GitLab 的 `origin/test`。重新确认端口，使用独立 Compose 项目、数据库卷与服务凭证。交付启动命令、版本和验证结果。

## 实施与验证记录（2026-11-25）

- 五条 HTTP 接口接入已确认转写和冻结的规则快照。主会按 20 段或 180 秒触发内部审查，补录按 5 段或 30 秒触发，归并各组逐点证据。纪要独立复核全部确认转写，对段号和原文引文进行验证，与整场覆盖同事务发布。[接口与示例](../../modules/sop_review/api.md) · [算法方案](../../modules/sop_review/design.md)
- 首轮 `uv run --locked --offline pytest -q --basetemp=.venv/pytest-v07-verify` 通过 137 个测试。旧 SOP 评测按实际规则取 `any` 或 `all`，全量测试可以正常收集。
- `docker compose` 在 `192.168.16.69:18117` 运行独立 API、Worker 和 PostgreSQL 16.15，持久卷为 `nanhang-sop-v07_data`。一次性迁移成功退出，API 和数据库均健康，局域网客户端可用测试 CA 验证 HTTPS。首轮合成冒烟通过 SSH 反向 Unix socket 连接工作站的现有模型，能力探测采用 `json_schema`。[联调与运维](../../modules/sop_review/demo-runbook.md)
- 用部署的服务和真实模型回放两场合成会议。主会直接生成纪要的一场，规则覆盖率 `100% → 100%`，主会末检 `5.626 s`、纪要 `22.903 s`，检查通过 5 处引文和 1 组真实问答。带补录的一场，主会、补录末检和纪要终审的规则覆盖率为 `50% → 100% → 100%`，耗时依次记为主会 `7.841 s`、实时补录 `12.154 s`、补录末检 `0.035 s`、纪要 `72.958 s`，检查通过 10 处引文和 1 组真实问答。以上为任务处理耗时。[合成冒烟脚本](../../../evals/sop_review/v07_smoke.py)
- PostgreSQL 16.15 多进程接管回归在 Windows Docker 开发库和服务器独立 Compose 数据库分别通过，耗时 35.48 s 和 19.30 s。用临时 schema 验证竞争认领、进程终止后工作接管、旧租约拒写，以及复用已保存的检查点和模型产物。[接管测试](../../../tests/test_sop_v07_postgres.py)
- 调整单请求输入预算至 500,000、输出上限至 64,000。纪要抽取阶段校验候选逐字引文，正文生成阶段由模型选原文地址，服务从提供给该次模型调用的窗口提取逐字引文。修复后 `uv run --locked --offline pytest -q --tb=short --basetemp=.venv/pytest-v07-full` 通过 142 个测试，另有 1 个需显式开启的 PostgreSQL 用例跳过。
- 经本地脱敏的主会分句和合成补录使用 [VAD 回放脚本](../../../evals/sop_review/v07_vad_replay.py) 在开发和测试环境验证。记录覆盖率、分句引文、处理时间和任务状态。

## 后续验收

- 用获准脱敏样本开展盲标质量评测，测量长会及多会议并发的时延、模型用量和容量。和业务后端联调 Apifox 契约、iPad 三页结果换版及归档。两场合成联调的耗时属于本次采样。[验收表](../../modules/sop_review/acceptance.md)
