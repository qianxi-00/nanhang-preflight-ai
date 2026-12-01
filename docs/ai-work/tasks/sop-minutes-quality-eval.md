# SOP 与协作纪要三阶段质量评测

## 2026-11-30 · 18117 单场真实回放

- 使用 18117 HTTPS 测试服务和官方 deepseek-flash，以 156 段确认转写及 24 段合成补录跑通 C 路径。服务端执行 `nanhang-primary-18117-nov30-c.service`，以 `systemctl show nanhang-primary-18117-nov30-c.service -p Result -p ExecMainStatus` 核对退出结果。九个任务均完成并逐项对照 HTTPS GET 与对应 outbox。
- 主会末检为 6/13 条、17/43 点，补录末检为 9/13 条、23/43 点，纪要独立终审为 9/13 条、22/43 点。六次补录中检为 7→9→9→9→9→9。378 处引文通过阶段、游标、时间戳及原文对应核验。当前单场未使用独立人工裁决标签。
- 业务回调首条 HTTP 400 后隔离，后续 8 条在审计时待发送。18129 联调接收器对同一批九份冻结事件全部返回 204，持久化内容摘要逐条一致。业务接收端仍需核对首条响应原因与入库状态。
- 离线交付物保存在工作区的运行时目录。单份 HTML 可浏览阶段判定、回读证据及纪要。原音播放经 Chromium 实测，四件套经实际解压和 SHA-256 逐件比对。原始素材及报告正文留在本次交付目录内。


2026-11-27 方案获批。工作分支为 `agent/sop-minutes-next`，起点 `57045f95eada23659eb1738b0fb410b202388af0`。质量对照基线为 `a24c62cd346f0d0f7a06b0e1d912d3556b1ba975`，包含同游标末检修复 `52b0cfe` 和固定业务 HTTP 发送器支持 `a24c62c`。[首轮修复](sop-minutes-same-cursor.md) · [V0.8 验收](../../modules/sop_review/acceptance.md)

## 三阶段改动与证据

| 阶段 | 改动 | 本机验证 |
|---|---|---|
| 主会 | V0.8 末检的单点回读遇到无效结构化输出时，沿同一锁定证据范围重试一次，按原任务预算计量。 | 两条回归分别验证一次修复成功、连续失败后停止。跨窗多点分包、明确确认与条件/否定、`any` 同游标仍有缺点、自动纪要幂等及 V0.7 一并回归。[实现](../../../src/preflight_ai/modules/sop_review/v07_review.py#L355) · [测试](../../../tests/test_sop_v07_review.py#L280) |
| 补录 | V0.8 主会遗漏的 `all` 规则把已覆盖要点名、状态及证据段址加入补录模型输入，参与预算估算。新增覆盖仍须有该缺点的补录原文证据。 | 断言扫描、回读和纠错的模型输入只含补录转写，验证短答可用、否定或含糊证据不能补勾、主会证据正确继承，以及有无剩余遗漏都自动进入纪要。[实现](../../../src/preflight_ai/modules/sop_review/v07_review.py#L747) · [测试](../../../tests/test_sop_v08_supplement_quality.py) |
| 协作纪要 | 纪要正文修复将前窗历史问句作为对应问答的问句锚，答复或其他正文仍须使用本次回读范围内的证据。 | 测试阻止历史问句充当答复、充当无关问句或其他正文的唯一证据，保留有合法远距答复的问答。独立终审与正文定向修复上限仍按验收契约执行。[问答校验](../../../src/preflight_ai/modules/meeting_minutes/_v07_content.py#L163) · [测试](../../../tests/test_sop_v08_minutes_quality.py) |

## 本机命令与结果

在 Windows 使用 `UV_CACHE_DIR=.runtime/uv-cache` 与 `PYTHONIOENCODING=utf-8`。测试库为一次性 PostgreSQL 16 容器和逐例测试 schema，容器连接绑定到本机回环 `127.0.0.1:56140`，退出后清理。

| 验证 | 命令或样本 | 结果 |
|---|---|---|
| 安装 | `uv sync --locked` | 锁定依赖核查 74 个包，退出 0。 |
| 全量 | `uv run --no-env-file --locked pytest -q -p no:cacheprovider --basetemp=.runtime/pytest-sop-quality-full --tb=short` | 292 通过，0 跳过，36.90 秒，退出 0。 |
| 合成对照 | `uv run --no-env-file --locked python -m evals.sop_review.v08_eval --mode both --repeats 3 --revision <Git-SHA> --output <新报告路径>` | 基线和候选各三次，42 对阶段记录，其中 33 对评分，9 对固定主会仅作预置输入。全流程和固定上游两模式的三条纪要路径均匹配预期。 |
| 阶段报告 | `uv run --no-env-file --locked python -m evals.sop_review.v08_eval --compare <基线报告> <候选报告> --output <新报告路径>` | 样本、阶段、模式、轮次、输入和模型预算指纹配对。补录两模式均为漏覆盖和规则聚合错误 `3 → 0`，每种模式的分母是同一场合成短答的三次运行。 |
| 契约 | `git -c core.autocrlf=true diff --exit-code a24c62c -- docs/modules tests/test_sop_v07_api_contract.py` | 退出 0。测试含历史 V0.7、同操作重放、冻结的 outbox 事件与 GET 对账。 |

补录每次仍为 1 次模型调用，预算预留 token 从 67,528 到 68,174，增加 646（约 0.96%）。主会全流程每次 1 次、67,526，纪要全流程每次 4 次、中位 271,815，基线与候选相同。此处 token 是任务运行时预留预算。毫秒结果见本机 `.runtime/quality-comparison/paired-by-stage.json`，覆盖中位数、最大值及样本分母，反映合成模型替身和本机运行耗时。主会和纪要的边缘改动有定向失败回归，三条合成对照路径上两版的主会与纪要评分相同。实际模型效果、token 用量及延迟仍待授权回放。[评测入口](../../../evals/sop_review/v08_eval.py) · [合成样本](../../../evals/sop_review/v08_eval_synthetic.py) · [评分实现](../../../evals/sop_review/v08_eval_score.py)

## 首轮后续事项

| 事项 | 结果 |
|---|---|
| 提交后唤醒 | `pg_notify` 改为终态、游标、下游纪要和 outbox 提交后，在独立事务通知。真实 PostgreSQL 注入通知失败，覆盖成功、失败及租约耗尽，验证 Sender 扫描已提交事件及无重复建任务。[实现](../../../src/preflight_ai/modules/sop_review/v07_queue.py#L162) · [测试](../../../tests/test_sop_v08_notify.py) |
| 回放和隔离接收器 | 真实转写回放验证获准 HTTPS 入口与 CA，禁重定向和环境代理。合成回放的 HTTP 仅限数字回环。隔离接收器按现有 OpenAPI 校验、检查首序和连续号、幂等和事务持久投影，共享 `18129` 保留在运行实例。[客户端](../../../evals/sop_review/v07_smoke.py) · [接收器](../../../evals/sop_review/v08_receiver.py) · [测试](../../../tests/test_sop_v08_isolated_receiver.py) |
| 已发布失败的重算 | 同操作重放返回同一失败任务，模型与 outbox 无新增。业务需定义重算触发条件、旧任务与旧事件留存、重算幂等键。[复现](../../../tests/test_sop_v08_runtime.py#L120) |
| 补录已回执轮次的吸收 | 当前排队实时轮先结算，随后末检，公开 task ID 可查且事件有序。合成全覆盖补录复现为实时 1 次调用、末检 0 次。需业务明确吸收后的可查询终态及回调顺序，再度量获准数据里的延迟和调用收益。[复现](../../../tests/test_sop_v08_runtime.py#L72) |

## 双人盲评与 A/B/C 成对回放

2026-11-27 已在 `192.168.16.69` 的受限目录 `/data/caoke/.nanhang-sop-v07/quality-eval-abc-20261127/` 建好 7 份分阶段盲评材料。目录及文件权限为 `0700` 和 `0600`。每份有 13 条规则、43 个空白要点标注和该阶段可见的转写。回放输入底稿 `inputs-awaiting-adjudication.json` 按 138 个历史首次收稿回执重建批次，末检游标为 A 主会 64、B 主会 156、C 主会 156 和补录 24。已核对 B/C 主会批次完全相同。输入底稿 SHA-256 为 `1e6850b00df5adc8567d6a1cda43ec4635a10c45dc1ab0cc2587a402c78e655a`。`source-index.json` 记录原件哈希和历史补录实时游标。本机成对回放的 worker 调度保持可复现，线上原速回放的调度和时延另行测量。

1. 由授权业务评审领取 `blind-*.json`。每份包含规则和阶段许可的转写，标签为空。协调人优先跟踪 B/C 的 `sop-base-07` 和 C 从补录 `9/13` 变为全场 `5/13` 的点，并选定至少一份授权独立样本或一组冻结的验收点。B/C 主会使用相同金标，两个输入用于检查实际模型波动。[A/B/C 历史记录](18117-cutover-review.md#L47)
2. 两名业务评审独立填写下表，保存两份原始标注。分歧由业务裁决，记录证据组合和理由。仍有歧义的 SOP 要点标为 `ambiguous`。报告使用 `ambiguous_points` 单列数量并保留该点的模型判定，覆盖率和误判使用已裁决要点作为分母。纪要记录主会、补录的必保事实、真实问答、未答和更正，错误示例用禁用事实记录。

| 样本 ID | 阶段 | SOP 规则 ID / 要点或纪要主题、事实 ID | 覆盖、未覆盖、必保、禁用或有歧义 | 证据阶段、段 ID、序号、原话 | 充分证据同组 / 可替代组 | 关键项 / 理由 |
|---|---|---|---|---|---|---|
| 示例 `SYN01` | 主会末检 | `r` / 清点 | 未覆盖 | `main` / `main-2` / `2` / 合成「目前未完成」 | 无 | 否定当前完成状态 |

3. 在受限目录将裁决结果填入 `version: 1` manifest，可参照 `fixtures()` 的完整合成示例。每个样本包含 `id`、`route`、`rules`、`meeting_info`、`batches`、`gold`。每阶段的 `points` 用 `rule_id`、`point_name`、`status`、`evidence`，其中 `evidence` 外层是可替代组，组内段址和引文需同时成立。`facts` 用 `id`、`phase`、`role`、`contains`、`evidence`，按需加 `critical` 或 `forbidden`。固定模式的 `fixed` 填裁决后的 `main.final` 与 `minutes.final` 覆盖形状，分别用来隔离补录判定与纪要正文；全流程独立终审评分仍用实际模型结果。[示例格式](../../../evals/sop_review/v08_eval_synthetic.py#L12)
4. 在获准环境配置模型、预算和批准的 HTTPS 模型地址，两版使用同一 manifest 和配置，各执行 `uv run --no-env-file --locked python -m evals.sop_review.v08_eval --manifest <受限路径> --mode both --repeats 3 --revision <Git-SHA> --output <受限报告路径>`。按阶段对照误覆盖、漏覆盖、证据充分性、关键事实、问答、更正、实际分支、失败、重复波动和成本。事实评分覆盖已标注短语及证据链，语义同义改写和额外事实由业务补审。发布要求目标失败用例改善，冻结验收点无新增误覆盖、关键漏项、无证事实或跨阶段错引，预算上升提交成对证据复核。

歧义标签回归先用 `pytest -k 'ambiguous_gold or unknown_gold'` 复现 3 项失败。修复后仍使用本机命令表的全量命令，独立 PostgreSQL 监听 `127.0.0.1:57318`，295 通过、0 跳过、52.93 秒。候选合成评测仍生成 42 条阶段记录，其中 33 条参与评分，均显示 `ambiguous_points=0`。[歧义评分回归](../../../tests/test_sop_v08_eval.py#L52)

## 测试环境门禁

- 服务器只读核对时，`18117` API/Worker 为 `e6fac96`，`18128` API/Worker 为 `84b2e46`，两环境的 Sender 均为 `business-callback-20261127`。算法入站用 HTTPS，出站以受限配置注入独立 Bearer，固定走 `http://192.168.16.102:8088/api/v1/sop-provider/task-results`。历史会议 `402` 四次 `204`，`356` 返回会议不存在的 `400`。
- 当前本机合成门禁通过。授权目录里已有真实原文及历史结果，本轮尚缺双人裁决金标及冻结验收点，尚无基线和候选各三次真实模型对照，也未取得三条联调路径对应的新有效业务测试会议记录。
- 真实质量门禁通过后，用固定候选 SHA 更新 `18128`，先记镜像 SHA、配置和在途任务，再用新有效会议分别验证主会全覆盖、明确跳过、补录完成。按 `event_id`、`event_seq`、`task_id` 对账 HTTP `204`、后端持久事件、业务投影和算法 GET。接着协调 QA 窗口，定向更新 `18117` 的 SOP Worker。回滚目标为上一可用的 V0.8 Worker 镜像，保留数据库、outbox、Sender、共享 API 与 QA 服务。[部署分工与配置](../../modules/sop_review/demo-runbook.md#L14)

### 更新与回滚预检

- 本机从固定 SHA 的 `git archive --format=tar <SHA> Dockerfile pyproject.toml uv.lock src` 构建生产镜像，镜像 ID 为 `sha256:c2b541779d5e50535c1c699801b297fdf03b9f00bb35b91e29aa904bd793d494`。锁定生产依赖安装通过，容器用户为 `10001:10001`。在 `--network none` 容器里验证 Worker、Sender 和两个算法模块可导入，`jsonschema` 未安装。用各自的临时 SQLite 验证候选和主入口工厂的 `/healthz` 均返回 `200`。
- 以 `421e5d420f1c03c6ce1f1eddda1e308dff0dbc20` 为候选代码快照。2026-11-27 只读核对两个 HTTPS `/healthz`，均返回 `200`。当时 `18128` 的 API 与 Worker 镜像 ID 为 `sha256:91c670041fcdb6b0691bae0658a627c377fd77764af26ecf5fa4218f2dccb85a`，`18117` SOP Worker 镜像 ID 为 `sha256:e7f38880f563aaaf953221fee41d205eecf6721bf4251c6d78caecd07607caff`。更新窗口开始时重新记录实际镜像和容器 ID。
- 本机用占位环境执行 `docker compose config --no-env-resolution --format json`，逐字段比较加镜像覆盖层前后的结果。`18128` 覆盖 `api` 和 `worker` 的 `image`，`18117` 仅覆盖 `worker` 的 `image`，其余渲染字段相同。实施前在服务器以现行受限配置复验一次。保留每套服务的现行 Compose 参数，把仅含 `image` 的覆盖层附在现行文件列表之后。
- 确认目标环境在途 SOP 任务结清后，`18128` 执行 `up -d --no-deps --no-build --pull never api worker`。通过三路径联调并对齐 QA 窗口后，`18117` 执行 `up -d --no-deps --no-build --pull never worker`。核对目标容器镜像 ID、其他服务容器 ID、HTTPS 健康和新任务出站。回滚时将同一覆盖层改为窗口开始前记录的 V0.8 镜像，按对应服务名单执行同一命令，再复查任务、outbox 和回调。
