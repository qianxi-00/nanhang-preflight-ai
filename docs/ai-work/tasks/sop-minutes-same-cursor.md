# SOP 同游标末检复核

**目标**　实时轮与封口游标相同时，主会和补录仍按锁定的本阶段全文核查尚缺候选。候选为空时复用实时结果。

**基线**　2026-11-27 从公司 GitLab 核对 `origin/dev`、`origin/test` 及本机 `dev`、`test` 均为 `57045f95eada23659eb1738b0fb410b202388af0`。独立工作分支为 `agent/sop-minutes-next`。历史失败证据见[切换审查](18117-cutover-review.md#L15)。

## 计划与结果

- [x] 核对 V0.7 需求、V0.2 §2.2.1 原图及 §2.2.2 异常表、静态规则、iPad V3 与后台 V6 原型，再按 V0.8 契约追踪兼容路由、收稿、封口、worker、审查、纪要和发送器。阶段判定以已确认的 V0.8 契约为准。[接口](../../modules/sop_review/api.md) · [OpenAPI](../../modules/sop_review/openapi.json) · [设计](../../modules/sop_review/design.md) · [验收](../../modules/sop_review/acceptance.md)
- [x] 增加合成回归。让主会 `all`、主会 `any`、补录 `all` 的实时轮漏掉原文已有的「清点」，实时轮完成后用空批在第 2 段封口。修复前 3 例均残留该缺点。`any` 用例也覆盖规则级已经达标但仍有逐点候选的情况。[合成回归](../../../tests/test_sop_v08_runtime.py#L111)
- [x] 将同游标复用条件移到候选筛选之后。V0.8 末检有候选时走现有扫描和证据合并。主会仅扫描主会锁定全文，补录仅扫描补录锁定全文，既有覆盖证据继续继承。候选为空及 V0.7 走原有复用路径。[审查入口](../../../src/preflight_ai/modules/sop_review/v07_review.py#L708)
- [x] 核对主会全覆盖自动纪要、明确跳过、补录末检后自动纪要、历史 V0.7 兼容、同批封口重放，以及有序回调和 GET 的终态逐字段一致。[业务分支回归](../../../tests/test_sop_v08_runtime.py#L44) · [历史路由回归](../../../tests/test_sop_port_cutover.py#L9) · [PostgreSQL 同游标回归](../../../tests/test_sop_v07_postgres.py#L200)
- [x] 记录运行、验证边界和后续事项。API 和 OpenAPI 定义的 diff 为空。本轮沿用 Apifox 统一联调分支 `8909508`、SOP 模块 `8950149` 的既有契约和合成用例。

## 测试记录

执行日期为 2026-11-27。Windows 本机 Python 3.13.15，依赖按锁文件同步。命令设置 `UV_CACHE_DIR=.runtime/uv-cache` 和 `PYTHONIOENCODING=utf-8`，pytest 使用工作树内的 `--basetemp`。初次默认目录运行因 Windows 缓存及 pytest 没有可写的临时目录产生权限错误，最终运行使用了下列工作树内的测试目录。

| 验证 | 命令 | 观察结果 |
|---|---|---|
| 锁定依赖 | `uv sync --locked` | 退出 0，核查 67 个包。 |
| 修复前复现 | `uv run --locked pytest -q -p no:cacheprovider --basetemp=.runtime/pytest-same-cursor-red tests/test_sop_v08_runtime.py -k same_cursor --tb=short` | 3 例均在 `missing_points` 断言失败，实际 `['清点']`，期望 `[]`。 |
| 修复后首轮 SOP 回归 | `uv run --locked pytest -q -p no:cacheprovider --basetemp=.runtime/pytest-same-cursor-green tests/test_sop_v08_runtime.py tests/test_sop_v07_review.py tests/test_sop_v07_runtime.py tests/test_sop_v07_api_contract.py --tb=short` | 62 通过，退出 0，用时 5.06 秒。 |
| 最终全量及 PostgreSQL | `uv run --locked pytest -q -p no:cacheprovider --basetemp=.runtime/pytest-sop-minutes-full --tb=short` | 224 通过，0 跳过，退出 0，用时 42.72 秒。包括主会和补录同游标的 PostgreSQL 回归、进程接管与发送器重试。 |
| 差异检查 | `git -c core.autocrlf=true diff --check` | 退出 0。 |

全量运行通过 `SOP_V07_TEST_POSTGRES` 指向本轮临时 PostgreSQL 16 容器，宿主机回环端口为动态分配的 `127.0.0.1:55091`。测试夹具为每例创建并清理 `sop_v07_test_<uuid>`，并验证 `current_schema()`。容器已自动清理。入站 HTTP 用 FastAPI TestClient，出站通过实际发送器构造请求，由 `httpx.MockTransport` 返回 `204`。测试检查回调顺序、事件序号和任务内容，网络 TLS 与真实接收方持久化待联调。原始测试日志保存在工作树忽略目录 `.runtime/`。

## 验证边界

- 本轮通过的是确定性合成回归，覆盖真实 PostgreSQL 上的调用链和事务存储。模型以合成转写为输入，故意在实时轮漏判，再用同一原文验证末检调度和证据归属。
- 已有授权原文的真实模型回放见交接前 A/B/C 记录。修复版本的原文复跑及与旧版本对照待安排，复跑应记录模型版本、冻结规则、封口游标、调用次数及证据差异。[历史真实回放](18117-cutover-review.md#L47)
- 人工逐点语义盲评、真实后端 HTTPS 接收与证书信任、有效测试记录、持久 `204` 和业务投影仍待验证。共享入口 `18117`、候选 `18128` 和模拟接收 `18129` 沿用交接配置。

## 后续事项

| 优先级 | 事项与验收条件 |
|---|---|
| P1 | 为已发布 `failed/retryable=true` 的末检或纪要明确重算入口或内部恢复策略。复测冻结输入复用、旧任务与旧事件留存，以及同一重试操作幂等。 |
| P1 | 将 `pg_notify` 与业务结算提交解耦。模拟唤醒失败，验证终态、后继纪要和 outbox 持久提交并可被扫描投递。 |
| P1 | 真实回放客户端发送凭证和正文前校验获准的 HTTPS 目的地与重定向策略。合成回归覆盖配置错误时的拒绝。 |
| P2 | 补录封口吸收未启动的实时轮，并约定已回执 task ID 的终态和可查询性。 |
| P2 | 为跨阶段 `all` 的简短补答提供结构化继承点状态和证据地址。验收用例检查模型输入仅含补录原文及获准的结构化信息。 |
| P2 | 模拟接收器按全量 IDL 校验终态，覆盖首条缺号、乱序、同键异文及告警，验证 `204` 前的持久化门槛。 |

缺陷触发条件和证据见[切换审查](18117-cutover-review.md#L15)。QA 项由并行工作跟进。

### 全场终审逐点盲评

1. 优先抽取 A/B/C 的 `sop-base-07`，以及 C 从补录末检 `9/13` 到全场终审 `5/13` 时发生变化的规则。固定规则快照和分阶段原文，分别准备阶段末检和全场终审所允许的材料。[历史差异](18117-cutover-review.md#L49)
2. 两名业务评审独立标注。盲评材料隐藏模型判断和覆盖率，每点记覆盖结论、证据所在阶段及段号、理由，对证据不足和有歧义的点单独记录。对分歧按原文裁决，保存原始标注和裁决结果。
3. 对照阶段末检和全场终审分别统计逐点误覆盖、漏覆盖、证据来源错误和规则聚合差异。报告评审分母、分歧数、裁决理由、样本授权及版本，再以业务确认的结果判断覆盖变化是否合理。
