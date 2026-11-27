# 给本地 dev 集成 Agent：SOP 审查与协作纪要

**交付目标**　在独立工作树合并 SOP 和智能问答两个已提交的版本，用合并后的代码完成本地回归和真实模型调用，再把已验证的提交快进到本地 `dev`。本文负责 SOP 与纪要。QA 的提交号、运行配置和验收结果由 QA 交接提供。推送和更新共享测试服务留待后续发布安排。

## 1. 固定两个合并输入

2026-11-27 交接时，本机仓库为 `C:/Users/15146/Job Coding/NanHang`。SOP 工作树在其 `.agents/worktrees/agent/sop-minutes-next`。从该工作树先读本文。从新工作树查模块契约时读 [API](../../modules/sop_review/api.md) 和 [验收表](../../modules/sop_review/acceptance.md)。

| 用途 | 交接时已核对的本地引用 |
|---|---|
| `dev` 及其与 SOP 的 merge-base | `57045f95eada23659eb1738b0fb410b202388af0` |
| SOP 分支 | `agent/sop-minutes-next`。合并该分支的固定 SHA，包含同游标修复、回调投递、评测、证据核验及纪要改动 |
| SOP 完整交付锚点 | `5ccafac6417395bc182c35a6c26ea81c7d4c227b`，相对上述基线共 15 个提交。本文随后作为文档提交加入该分支 |
| 通过全量测试的算法提交 | `fddd98ae97117f7dd287f4163c137bb94d7e6edf` |
| QA | 交接时 `agent/qa-next` 的已提交 HEAD 仍在 `57045f95`，工作树有待提交改动。等 QA 给出最终 SHA，再执行下面的双分支合并 |

根工作树停在 `agent/dev-wip-before-primary-alignment` 并保有其他工作。另一个 `sop-v08-runtime` 工作树用于查历史资料。所有合并和冲突处理都放在新工作树中。以下命令按 Windows Git Bash 编写，路径有空格。每段遇到错误先核查原因。

```bash
set -e
ROOT='C:/Users/15146/Job Coding/NanHang'
export SOP_WT="$ROOT/.agents/worktrees/agent/sop-minutes-next"
INTEGRATION="$ROOT/.agents/worktrees/agent/local-dev-sop-qa"
git -C "$ROOT" worktree list
git -C "$ROOT" fetch origin dev test
BASE=$(git -C "$ROOT" rev-parse dev)
SOP_SHA=$(git -C "$ROOT" rev-parse agent/sop-minutes-next)
: "${QA_SHA:?先将 QA Agent 交付的完整提交号设为 QA_SHA}"
git -C "$ROOT" show -s --oneline "$BASE" "$SOP_SHA" "$QA_SHA"
git -C "$ROOT" log --oneline --left-right dev...origin/dev
git -C "$ROOT" merge-base --is-ancestor 5ccafac6417395bc182c35a6c26ea81c7d4c227b "$SOP_SHA"
git -C "$ROOT" diff --exit-code 5ccafac6417395bc182c35a6c26ea81c7d4c227b "$SOP_SHA" -- . ':(exclude)docs/ai-work/**'
```

如果 `dev` 或 `origin/dev` 已推进，先列出新提交并记录选择的本地合并起点。如果 SOP 锚点之后还有代码，向 SOP 交接记录核对该版本。下面使用尚未占用的分支和路径，已有同名工作树时改用新的名称。

```bash
git -C "$ROOT" worktree add -b agent/local-dev-sop-qa "$INTEGRATION" "$BASE"
cd "$INTEGRATION"
git merge --no-ff --no-edit "$SOP_SHA"
git merge --no-ff --no-edit "$QA_SHA"
git merge-base --is-ancestor "$SOP_SHA" HEAD
git merge-base --is-ancestor "$QA_SHA" HEAD
git diff --check "$BASE" HEAD
```

双方都动过工作索引、`pyproject.toml` 和 `uv.lock`。遇到锁文件冲突，先合并两边依赖声明，保留 SOP 严格回调接收器使用的 **dev** 依赖 `jsonschema` 和 `rfc3339-validator`，再用项目的 `uv lock` 重新生成锁文件，审阅差异后执行 `uv sync --locked`。检查 SOP Worker、模型客户端及 QA 共用的应用配置和协议路由。V0.8 终审要经过 `review_coverage → reconcile_final → generate`，V0.7 历史任务走原路径。SOP 对外接口沿用本地 OpenAPI。[Worker](../../../src/preflight_ai/app/v07_worker.py) · [协议定义](../../modules/sop_review/openapi.json)

## 2. 在合并工作树跑本地回归

先 `uv sync --locked`。将 QA 需要的独立测试配置按其交接注入。下列脚本只在 SOP 源工作树的 `.runtime` 中，**从合并工作树执行**。它使用当前目录的代码和虚拟环境，新起本机 `postgres:16-alpine`，在环回随机端口上提供 `SOP_V07_TEST_POSTGRES`，每个 PostgreSQL 测试使用临时 schema，并在退出时清理容器。需要本机 Docker 和已缓存的该镜像。若 QA 测试还需要 pgvector，按 QA 交接提供相应的独立测试库。

```bash
cd "$INTEGRATION"
uv sync --locked
bash "$SOP_WT/.runtime/sop-final-evidence-suite.sh"
```

若无法访问旧工作树脚本，给 `SOP_V07_TEST_POSTGRES` 注入**本机专用测试 PostgreSQL** 的连接串，账号须可创建 schema，再运行 `uv run --no-env-file --locked pytest -q -p no:cacheprovider --basetemp=.runtime/pytest-integrated-01 --tb=short -rs`。连接串留在进程环境内。优先定位失败的测试包括 `test_sop_v08_reread_scope.py`、`test_sop_v08_final_evidence.py`、`test_sop_v08_final_worker.py`、`test_sop_v08_minutes_alignment.py`、`test_sop_v08_runtime.py`、`test_sop_v08_sender.py`、`test_sop_v08_notify.py`、两版 PostgreSQL 用例和 `test_sop_v07_api_contract.py`，均在 `tests/` 下。

**通过依据**　保存合并 SHA、命令、通过/失败/跳过数和跳过原因。SOP 单分支已有独立 PostgreSQL 全量 **375 passed，0 skipped**。合并后的用例数随 QA 变化。核对主会全覆盖自动纪要、明确跳过、补录末检自动纪要、同游标封口、重复请求幂等、事件顺序和 GET 一致。[单分支实测记录](../tasks/sop-v08-evidence-quality.md)

## 3. 用本地 API 和 Worker 跑真实模型，直到生成纪要

`v08_eval --mode flow --manifest ...` 在本地 TestClient 和临时 SQLite 上执行入会、主会/补录、独立终审、纪要，逐个核对 outbox 快照与 GET。它显式关闭 QA，整个过程可以单独验证 SOP。`--manifest` 选择真实模型，省略它会运行内置替身。`fixed` 会冻结上游和终审，`v08_final_replay` 只做独立终审。完整纪要验收请选 **`flow`**。[入口和实际分支](../../../evals/sop_review/v08_eval.py)

**先用合成文本跑通真实模型。** 使用项目获准的本机模型配置注入 `MODEL_API_KEY`。已知配置为 `MODEL_NAME=deepseek-flash`、`MODEL_BASE_URL=https://api.deepseek.com/v1`、`SOP_EVAL_APPROVED_MODEL_BASE=https://api.deepseek.com/v1`。按批准的现网参数设置结构化模式（已有小样本使用 `V07_MODEL_STRUCTURE=json_mode`）。客户端验证 HTTPS 和 CA，直连且关闭重定向。凭证只经本机授权环境注入。创建全新输出目录，下面的 Python 仅把仓库的三个**合成用例**打包为输入。

```bash
cd "$INTEGRATION"
export RUN=".runtime/sop-merge-$(date +%Y%m%d-%H%M%S)"
mkdir -p "$RUN"
uv run --no-env-file --locked python -c "import json,os; from pathlib import Path; from evals.sop_review.v08_eval_synthetic import fixtures; (Path(os.environ['RUN'])/'authored.json').write_text(json.dumps(fixtures(),ensure_ascii=False),encoding='utf-8')"
export MODEL_NAME=deepseek-flash MODEL_BASE_URL=https://api.deepseek.com/v1
export SOP_EVAL_APPROVED_MODEL_BASE=https://api.deepseek.com/v1
uv run --no-env-file --locked python -m evals.sop_review.v08_eval --manifest "$RUN/authored.json" --mode flow --repeats 1 --revision "$(git rev-parse HEAD)" --output "$RUN/real-model-authored.json"
```

**核对报告本身。** 要求 `provenance=approved_model`、主会及纪要各阶段 `status=succeeded`、预期补录的场景出现 `supplement.final`、`actual_route=expected_route`、纪要有模型调用。逐项看 `score` 中的漏点、错引、跨阶段证据及纪要事实。进程退出 0 时，报告中仍可能有 `failed`、`missing` 或实际路由不同，应逐条记入结果。本地 outbox 与 GET 的通过证据仅覆盖进程内核对。真实发件器的 HTTP/204 和数据库恢复另用第 2 节回归验证。共享测试环境固定 HTTP 业务回调只用于另行安排的联调，本地全链评测不启动那套 sender。

## 4. 在获准范围复查真实主会样本

授权环境内已有的输入和索引如下。`.runtime` 里的内容不随 Git 迁移。原转写、含引文的 JSON、纪要全文和密钥留在受限目录。发到 Apifox 的数据仅使用合成文本。

| 需要的材料 | 在本机哪里找 |
|---|---|
| C 主会原文、合成补录和历史四份材料 | `$ROOT/.agents/worktrees/agent/sop-v08-runtime/.runtime/SOP准确率评测-v08-C-45d536df1dfa/`，主会 156 段、补录 24 段 |
| 结构化段址及历史封口 | `$SOP_WT/.runtime/paired_sop_local.py` 的 `cases()` 已记录本机受限备份 ZIP、成员名、输入 SHA-256 和 A/B/C 映射。只复用装载方法。历史回调在相邻 `sop-v08-runtime/.runtime/primary-results/`，C 文件为 `v08-C-45d536df1dfa.json` |
| 同源旧 Agent 对照 | `$ROOT/SOP覆盖率结果_20261123/01_会议明细/`，A 对应 `0919-12`，B/C 共用 `0919-21` 主会。在 13 条 `any` 规则、43 个点上按点和原址比较。旧 Agent 的判断用于发现差异 |

从第 3 节生成的 `authored.json` 取 manifest 结构。为 A/B/C 建 `version: 1`、`samples` 数组，样本 `route` 依次为 `all`、`skip`、`supplement`。使用本次冻结的 [13 条静态规则](../../静态SOP.json)、`meeting_info` 及原始 `batches.main`，C 另加 `batches.supplement`，每批具有原始 `segments` 和 `is_final`。保留段 ID、seq、说话人、原字和收稿/封口边界。`gold` 按路由设 `main.final`、`minutes.final`，C 再设 `supplement.final`。只填已对照原文的点与证据链。未标注阶段可以用空对象，仅用于跑通流程，报告同时写明评分分母。输入落在授权目录后，设 `AUTH_FLOW_MANIFEST` 为该文件路径，复用同一项目批准模型和预算。

```bash
uv run --no-env-file --locked python -m evals.sop_review.v08_eval --manifest "$AUTH_FLOW_MANIFEST" --mode flow --repeats 3 --revision "$(git rev-parse HEAD)" --output "$RUN/real-model-abc.json"
```

`v08_eval` 默认报告保留得分、调用和耗时。若要逐字检查生成的纪要，应在授权目录保留本地 GET 的 `minutes.final` 成功结果。已有 [V0.8 回放脚本](../../../evals/sop_review/v08_replay.py) 可对**自建本机 HTTPS V0.8 API、Worker、Sender 和隔离接收器**留存 `events` 与 `stages`。用本机 CA、`SOP_REPLAY_APPROVED_URL`、新入站凭证、新接收凭证和独立 inbox，`--help` 可查参数。该脚本使用冻结规则文件的字节摘要，须选当时的规则快照。它按实际主会结果决定后续路径，报告中记录 `taken`。未获准的模型配置或原件不可用时，记录该层待验与缺少的输入，保留已经跑完的本地结果。

### 判读 C 场与纪要

- `07` 人的因素。项目方确认“说清具体特殊旅客类别及针对性交接”算覆盖，主会 050–051 应可追溯。仅提及旅客类别仍缺处置。`07` 管理因素主会 053 的 ASR 近音单列。
- 核对 `01` 仪容的补录 012、`03` 飞行物品的补录 006–007、`09` 舱门案例的主会 022 与 024。`01` 装具另查“检查”和“全程保持”两项。`12` 核对服务主题主会 030–031 与补录 017–019。`10` 的三个争议细分点分别列出证据。
- 每个前序正证变负、换话题或换来源的要点，要能说明检查过的原句、缺少的条件或后文更正。纪要正文应与本次 `final_sop_coverage` 对应，主会发言、实际补录和后续安排各有来源。用“安排交接”检查是否被写成“已完成”。
- 历史真实 C 为 `6→9→5`。冻结替身上候选 C 三轮均为 `6→9→9`，B `5→6`，A `13→13`。B/C 的三个/五个诊断检查点均有预期段址。C 整场调用 62→82，预留量 +26.4%。真实小样本在 C 的合成补录切片上已做 3 对调用。**完整候选的整场真实模型质量、账单和延时仍待本次实测**。允许真实更正使覆盖率下降，验收依据是逐点证据。[成对结果](../tasks/sop-v08-evidence-quality.md) · [历史根因](../tasks/sop-final-coverage-diagnosis.md)

## 5. 本地 dev 收口

按 QA 交接完成 QA 侧验收后，记录集成工作树 `git rev-parse HEAD` 为 `TESTED`，确认工作区干净。重查 `git worktree list` 与 `git rev-parse dev`。若 `dev` 仍在起初的 `$BASE`，在干净的 `dev` 工作树执行 `git merge --ff-only "$TESTED"`。若 `dev` 未被检出，用 `git -C "$ROOT" worktree add "$ROOT/.agents/worktrees/agent/dev-local-verified" dev` 创建专用工作树。若 `dev` 并发推进，先在集成工作树吸收新提交、按影响复测，再快进。最后验证 `git rev-parse dev` 与 `TESTED` 相同，且 SOP 和 QA 两个交付 SHA 均是 `dev` 的祖先。

交付给项目方的记录应能回答四个问题：本地 `dev` 合入了哪两个 SHA，哪些回归通过或跳过，哪几条路径实际调用了哪个模型，C 场哪些点有充分证据或仍有分歧。报告给出受限产物路径、逐阶段状态、调用数、耗时、预算预留和可取得的实际用量。
