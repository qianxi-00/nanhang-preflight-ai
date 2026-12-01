# SOP 审查与协作纪要开发交接

核对日期为 2026-11-27。开新会话时使用 [SOP 与协作纪要启动提示词](sop-and-minutes-prompt.md)。

## 代码基线与并行开发

| 项目 | 当前状态 |
|---|---|
| 公司 GitLab | [nanhang-preflight-ai](http://192.168.16.90:8888/caoke/nanhang-preflight-ai)。`origin/dev` 和 `origin/test` 同为 `57045f95eada23659eb1738b0fb410b202388af0`，即 `agent/sop-primary-18117` 的已提交基线。 |
| Windows | 本机 `dev`、`test` 同上。当前交接工作区为 [sop-v08-runtime](../../..)，检出 `agent/sop-primary-18117`。项目根目录 [NanHang](<C:/Users/15146/Job Coding/NanHang>) 在 `agent/dev-wip-before-primary-alignment`，保留历史未提交改动。 |
| 新会话 | 从核验过的 `origin/dev` 基线创建独立 worktree，例如 `agent/sop-minutes-next`。与 QA 会话各用自己的 worktree、分支及临时 PostgreSQL schema。基线之外的工作文件以各自 diff 为准。 |

源代码导航见 [仓库约定](../../../AGENTS.md)、[工作索引](../README.md)、[架构](../../architecture/README.md)和[基线对齐记录](../tasks/primary-baseline-alignment.md)。

## 需求、原型与验收依据

- V0.7 需求重点读 §2.2.2、§2.3.2、§3.1.3.3–4、§3.2.3.1–3。沿用仓库约定核对 V0.2 §2.2.1 原图、§2.2.2 轮次与异常表。运行协议以确认后的 V0.8 契约为准，封口和推送调整已写入设计及验收。出处见 [V0.7 原件](<C:/Users/15146/Job Coding/NanHang/docs/需求文档/航前协作需求规格说明书V0.7.docx>)、[V0.2 原件](<../../需求文档/航前协作需求规格说明书V0.2.docx>)、[V0.8 设计](../../modules/sop_review/design.md)、[V0.8 验收](../../modules/sop_review/acceptance.md)。
- iPad 原型看一键进会、可补充事项、补录打勾、AI 纪要覆盖概览、协作纪要详情。后台 V6 看记录详情与纪要展示。业务页面按主会、补录、最终遗漏显示相应结果，仍需真实后端与客户端联合验收。出处见 [iPad 遗漏页:62020](<C:/Users/15146/Job Coding/NanHang/docs/原型/ipad端V3(1).html#L62020>)、[iPad 纪要:62542](<C:/Users/15146/Job Coding/NanHang/docs/原型/ipad端V3(1).html#L62542>)、[后台记录:2236](<C:/Users/15146/Job Coding/NanHang/docs/原型/后台V6(1).html#L2236>)。
- 算法消费后端冻结的 SOP 规则与确认转写。录音、ASR、业务授权和用户页面由业务侧承担。当前规则样本有 13 个启用的基础规则、43 个要点，覆盖模式均为 `any`。实现支持请求快照中的 `any` 或 `all`，覆盖率分母是规则数。出处见 [规则文件](<C:/Users/15146/Job Coding/NanHang/docs/静态SOP.json>)、[接口契约](../../modules/sop_review/api.md)。

## V0.8 流程与代码入口

1. 开会冻结规则和会议信息。主会、补录共用分句入口，保持相位内序号连续和批次幂等。两阶段都用末批 `is_final=true` 封口。`18117` 按切换前已存在的会议 ID 兼容 V0.7 的收尾与查询。
2. 主会每 20 段或 180 秒触发内部审核。补录每 5 段或 30 秒触发实时审核，范围为主会原遗漏规则的未覆盖点。模型只读补录原文及允许的结构化继承信息，主会原文留给主会和纪要。补录实时推送省略覆盖率，阶段末检给出完整规则与逐点结果。
3. 主会全覆盖时自动生成纪要。主会有遗漏时由业务选择补录或使用 `supplement_used=false` 人工触发。补录末检成功即自动生成纪要。纪要独立读取锁定的全场原文和完整快照，输出终审、段落、问答或案例及可定位的原文证据。`speaker_id` 用于内部核验，可为 `null`。
4. 结果与 outbox 持久化后推送 `main.final`、`supplement.live`、`supplement.final`、`minutes.final`。独立 sender 处理故障重投。接收方按 `event_id` 持久去重、按会议 `event_seq` 处理顺序，持久化后回 `204`。任务 GET 用于补查和对账。

入口见 [主服务兼容路由](../../../src/preflight_ai/app/sop_primary.py)、[收稿与封口](../../../src/preflight_ai/modules/sop_review/v07_service.py)、[任务结算与 outbox](../../../src/preflight_ai/modules/sop_review/v07_queue.py)、[审核](../../../src/preflight_ai/modules/sop_review/v07_review.py)、[纪要](../../../src/preflight_ai/modules/meeting_minutes/v07.py)、[发送器](../../../src/preflight_ai/app/v08_sender.py)。现有模块文件名保留 `v07`，同一实现承载版本分支。

## 联调环境和 Apifox

| 环境 | 用途与已验证状态 |
|---|---|
| `https://192.168.16.69:18117` | 后端联调主入口。Server Deck 主机 `srv_mwvpd2nm_kssbjt`，工作副本 `/data/caoke/nanhang-preflight-ai`。源基线 `57045f9`，运行镜像 `nanhang-sop-primary:e6fac96`，两者之间为交接文档。维护使用四层 Compose，沿用现有 SOP 入站凭证。 |
| `https://192.168.16.69:18128` | V0.8 候选入口。工作副本 `/data/caoke/nanhang-sop-v08-candidate` 跟踪 `test`，运行镜像 `nanhang-sop-v08:84b2e46`。使用独立 `nanhang_sop_v08_candidate` 数据库和入站凭证。 |
| `https://192.168.16.69:18129` | 两套算法联调用的持久化模拟业务接收器。证书链使用服务器 `/data/caoke/.nanhang-sop-v07/tls/ca.crt`。出站 Bearer 与入站凭证分别配置。 |
| Windows | 用独立测试 schema 或数据库，Docker PostgreSQL `nanhang-qa-pgvector` 在 `127.0.0.1:15432`。测试 API 与接收器可按回放配置启动于本机空闲端口。 |
| 真实后端回调地址 | `http://192.168.16.102:8088/api/v1/sop-provider/task-results`。带专用凭证已进入业务校验，合成会议 ID 返回 `400`。8088 的 TLS 探测报 `wrong version number`。自动推送联调需后端提供有效 HTTPS 接收地址、信任链和可写入的测试协作记录 ID，再核验持久化 `204`。 |

服务器 SOP Worker 调用 DeepSeek 官方 `deepseek-flash`，单次输入预算 500,000，输出上限 64,000，另有任务截止时间与次数限制。运行配置和维护入口见 [18117 运行手册](../../modules/sop_review/demo-runbook.md)及[业务接收手册](../../modules/sop_review/backend-result-receiver.md)。

Apifox 南航项目 `9082858`，统一联调分支 `ai/20261126-from-main-sop-phase-seal-push-v08`（`8909508`），SOP 模块 `8950149`。共同联调分支读回 11 个操作。正式接口变化同步本地契约、IDL、测试和目标 Apifox 模块后读回。发布到 Apifox `main` 由业务另行确认。出处见 [Apifox 同步约定](../memory/apifox-api-sync.md)及[分支与后端环境记录](../tasks/apifox-unified-branch.md)。

| 方向 | HTTP 操作 | Apifox ID |
|---|---|---|
| 业务 → 算法 | `POST /api/v1/sop/meetings/start` | `540860896` |
| 业务 → 算法 | `POST /api/v1/sop/transcripts` | `540860897` |
| 业务 → 算法 | `POST /api/v1/sop/meetings/{meeting_id}/minutes/generate` | `540860899` |
| 业务 → 算法 | `GET /api/v1/sop/tasks/{task_id}` | `540860900` |
| 算法 → 业务 | `POST /api/v1/sop-provider/task-results` | `541868450` |

合成场景 A 全覆盖自动 `9074467`、B 有遗漏后跳过 `9074483`、C 持续补录 `9074487`、F 故障重送 `9074489`。后端测试环境 `50738600` 指向 `http://192.168.16.102:8088`。Runner 使用分别完整的算法和接收器 URL、本地迭代输入及测试 CA。接口字段与示例见 [OpenAPI 0.8.0](../../modules/sop_review/openapi.json)。

## 测试数据和已跑结果

| 数据 | 路径与用途 |
|---|---|
| A 主会 | `v07_paced_fixture.json`，18 分钟、64 段确认转写。用于全覆盖自动触发路径。 |
| B/C 主会、C 补录 | `v07_paced_fixture_alt.json`，主会 21 分钟、156 段确认转写，补录 5 分钟、24 段合成文本。主会 4 倍速、补录原速回放。 |
| 原始素材与小样本 | [音频目录](<C:/Users/15146/Job Coding/NanHang/音频>)含 0910、0911、0917、0919 的「剪辑版（按会议）」批次。[旧 22m40s 回放样本](<C:/Users/15146/Job Coding/NanHang/evals/9-19_13m55s-36m35s>)含 `asr_result.json`、`transcript.txt`。 |
| A/B/C 受限位置 | 服务器 `/data/caoke/.nanhang-sop-v07/paced/`。Windows [旧 SOP 工作区备份](<C:/Users/15146/AppData/Local/NanHang/worktree-backups/20261127-110643/sop-v07-demo.zip>)中的 `worktree/.runtime/` 已核验包含两份 fixture。按需取指定文件到私有测试目录。 |
| 回放与纪要结果 | 服务器 `/data/caoke/.nanhang-sop-v07/18117-abc`。[18117 纪要归档](<../../../.runtime/18117-联调纪要.zip>)、[Windows 候选归档](../../../.runtime/V08-windows-minutes.zip)、[服务器候选归档](../../../.runtime/V08-server-minutes.zip)含实际生成纪要。 |

凭证经受限环境注入。Apifox 和仓库测试使用合成数据。业务原件、原转写和真实输出留在授权环境。规则快照 SHA-256 为 `b8c2d34728224e1516a38cd50cdfb0ff9107ffb16f0f889c66ee3c82466ce503`。两份 fixture 哈希及细节见 [双环境验收记录](../tasks/sop-v08-runtime.md#L18)。

`18117` 的合成 Apifox A/B/C/F 运行通过 78 个请求、58 项断言。真实 PostgreSQL + DeepSeek A/B/C 验证了 138 个首次收稿回执、13 个连续回调并与 GET 对账。C 封口前收到 5 次更新。A/B/C 的规则数分别为 `13→12`、`5→4`、`6→9→5`。终审重判的差异待人工逐点核准，引用可定位已逐条验证。具体耗时、证据与结论见 [18117 联调与复核](../tasks/18117-cutover-review.md#L47)。

## 建议的第一轮开发

1. 优先复现同游标末检。已有用例呈现一个未覆盖点在实时轮漏判后被封口直接复用。先加回归，保证候选仍存在时按同阶段锁定原文核查，候选为空才复用。验证自动纪要分支及 V0.7 历史兼容。
2. 接着选一个流程问题独立处理。已知项有失败任务重算语义、事务中通知失败、回放 HTTPS 校验、吸收待审实时轮、跨阶段 `all` 规则的结构化继承，以及模拟接收器的完整 Schema 与缺号处理。详细复现见 [缺陷清单](../tasks/18117-cutover-review.md#L15)。
3. 独立评估终审准确性。对 `sop-base-07` 及 C 终审降级的规则做双人逐点盲标，记录误报和漏报。单列结构正确性、业务语义和性能。回放入口见 [驱动](../../../evals/sop_review/v08_replay.py)、[接收器](../../../evals/sop_review/v08_receiver.py)、[报告工具](../../../evals/sop_review/v08_report.py)。

先用 `uv sync --locked`，再跑 `uv run --locked pytest -q`。上次同基线默认套件 217 项通过、2 项 PostgreSQL 专项跳过，专项已另跑通过。用独立连接通过 `SOP_V07_TEST_POSTGRES` 重跑 `tests/test_sop_v07_postgres.py` 和 `tests/test_sop_v08_postgres.py`。首批用例见 [V0.8 运行时测试](../../../tests/test_sop_v08_runtime.py)、[旧会议兼容](../../../tests/test_sop_port_cutover.py)、[故障与回调](../../../tests/test_sop_v08_faults.py)及[契约测试](../../../tests/test_sop_v07_api_contract.py)。
