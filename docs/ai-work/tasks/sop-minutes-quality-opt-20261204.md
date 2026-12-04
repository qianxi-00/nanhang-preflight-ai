# SOP 与协作纪要质量优化及三场实会回归记录（2026-12-04）

## 目标

围绕三场真实航前协作会回归（`0919-23`、`0919-15`、`0919-33`）暴露的默认配置失败与质量短板，完成平台预算扩容、代理截断显式映射、终审分组收敛、ASR 行业同音词纠错、`sop-base-06` 核查规则澄清及纪要红蓝互斥/容错/单主归属优化。

## 核心改动

1. **平台预算、ASR 词表与代理截断映射（`platform` / `tools` / `deploy`）**
   - 扩容默认模型预算：`model.context_tokens` 由 `96000` 调整至 `112000`，`model.output_tokens` 由 `16384` 调整至 `32768`（适配 128k 窗口）。
   - 调整能力思考默认路由：`sop_final_review.thinking` 默认改为 `disabled`，`minutes_compose.thinking` 默认改为 `enabled`。
   - 更新 `tools/hiagent_mock_proxy.py`、`deploy/compose.hiagent-mock.standalone.yaml` 与 `deploy/compose.local.yaml` 默认值：`HIAGENT_MOCK_ENABLED_MAX_TOKENS=32768`、`HIAGENT_MOCK_DISABLED_MAX_TOKENS=16384`、`HIAGENT_MOCK_REASONING_EFFORT=medium`、`UPSTREAM_TIMEOUT_SECONDS=300`；代理上游输出截断显式透传并由 `src/preflight_ai/platform/hiagent_model.py` 映射为 `MODEL_OUTPUT_LIMIT`。
   - 新增 `src/preflight_ai/platform/asr_glossary.py` 内置客舱常用 ASR 同音纠错词表，并在 `config.py` / `config.example.yaml` 中新增 `sop.asr_glossary` 可选扩展项。
2. **SOP 终审分组与规则识别优化（`sop_review` / `docs/静态SOP.json`）**
   - 新增 `sop.final_group_max_points: 8`，将终审动态分组上限收敛至 8 个核查点，提升终审稳定性并确保 `main_final <= 30s`。
   - 在 SOP 审查、终审与 worker 链路注入 ASR 行业词表提示。
   - 明确 `docs/静态SOP.json` 中 `sop-base-06`（党员身份确认）识别边界：乘务长明确核查并确认本班无党员时视同已履行核查义务，判定覆盖。
3. **协作纪要互斥、容错与单主归属（`meeting_minutes` / `evals`）**
   - 严格保证红区（未覆盖）与蓝/绿区（已覆盖正文）互斥，禁止未覆盖规则泄漏进入 `minutes.sections`。
   - 增强 `INVALID_EVIDENCE` 容错与恢复机制，收紧单主规则归属以消除单一规则（如 `sop-base-07`）碎片化膨胀，同步完善 QA 与案例块结构一致性。
   - 同步更新 `evals/sop_review/v08_eval_synthetic.py` 及全量单元测试。

## 验证命令与结果（Stage 1–2）

### 1. 静态检查、契约与敏感信息扫描

- `uv lock --check --offline` → 退出码 `0`
- `node --test tools/test_console/web_test.mjs` → **`10 passed, 0 failed`**
- 正式契约零改动核查：`git diff fe5f06a` 对 `docs/modules/sop_review/openapi.json`、`docs/modules/qa/openapi.json`、`src/preflight_ai/app/qa_api.py`、`src/preflight_ai/contracts/sop_v07.py` 均无变更
- 敏感信息扫描（`git diff fe5f06a` + `src/preflight_ai/platform/asr_glossary.py`）→ **`0` 命中**

### 2. 全量 PostgreSQL 测试（`pgvector/pgvector:0.8.2-pg16`）

- 命令：`uv run --no-env-file --locked --isolated pytest -q -p no:cacheprovider -rs --basetemp ".runtime/opt-verify-pg" --tb=short`
- 结果：**`1151 passed, 4 skipped, 0 failed`**（耗时 `185.06s`；4 个 skip 为需显式开启的外部 `QA_TEST_DOCREADER_ADDRESS` / SQLite CLI 用例）

### 3. 三场真实会议默认配置回归对比（纯 HiAgent 模拟代理 + `deepseek-flash`）

脱敏汇总报告：`runtime/real_meeting_eval_20261204_opt_compare.json`（0 密钥、0 会议原文摘录）。默认配置已通过 `Settings(_env_file=None)` 验证（`context_tokens=112000`、`output_tokens=32768`、`sop_final_group_max_points=8`、`sop_final_review.thinking=disabled`、`minutes_compose.thinking=enabled`、`reasoning_effort=medium`）。

| 指标 | `0919-23`（优化前 → 优化后） | `0919-15`（优化前 → 优化后） | `0919-33`（优化前 → 优化后） |
| --- | --- | --- | --- |
| `main_final` 状态 / 耗时 | `succeeded` `16.38s` → `succeeded` `14.05s`（`<=30s`） | `succeeded` `12.22s` → `succeeded` `9.75s`（`<=30s`） | `succeeded` `6.78s` → `succeeded` `13.26s`（`<=30s`） |
| `main_final` 覆盖率 | `9/13` → `10/13` | `9/13` → `10/13` | `6/13` → `7/13` |
| `supplement_final` 耗时 / 覆盖 | `4.21s` (`12/13`) → `4.13s` (`12/13`) | `4.19s` (`11/13`) → `4.14s` (`11/13`) | `4.20s` (`11/13`) → `4.15s` (`10/13`) |
| `minutes_generate` 默认配置 | `succeeded` (`93.67s`) → `succeeded` (`168.51s`, 0 重跑) | **`FAILED` (`MODEL_INVALID_OUTPUT`)**（调优后 `193.09s`）→ `succeeded` (`158.37s` 处理 / `195.27s` 墙钟，1 次终审子批瞬态自动恢复) | **`FAILED` (`MODEL_INVALID_OUTPUT`)**（调优后 `124.87s`）→ `succeeded` (`154.37s`, 0 重跑) |
| 最终覆盖率 | `13/13` → `11/13`（未覆盖 `sop-base-12,13`） | `11/13` → `11/13`（未覆盖 `sop-base-03,04`） | `11/13` → `11/13`（未覆盖 `sop-base-03,04`） |
| 红蓝互斥 | `PASS`（0 重叠）→ `PASS`（0 重叠） | **`FAIL`（`sop-base-03` 泄漏入蓝区）** → **`PASS`（0 重叠）** | `PASS`（0 重叠）→ `PASS`（0 重叠） |
| `sop-base-07` 纪要块数 | `3` → `4` | **`10` → `1`** | `1` → `2` |
| OpenAPI 契约错误 / `'原文摘录：'` | `0/0` · `0` → `0/0` · `0` | `0/0` · `0` → `0/0` · `0` | `0/0` · `0` → `0/0` · `0` |
| QA 异常（`single_q` / `ends_with_q`） | `0 / 1` → `0 / 0`（3 组） | `0 / 0` → `0 / 0`（3 组） | `0 / 0` → `0 / 0`（2 组） |
| 案例块形态（`case`） | `2 turns_only` → `2 text_only`（0 mixed） | `1 turns_only + 1 text_only` → `2 turns_only`（0 mixed） | `0` → `0` |
| 正文残留 ASR 误识别词 | `淡美客舱:1, 新HOP:1` → **`{}`（清零）** | `九测:2, 签到手序:1, 30R:2` → **`{}`（清零）** | `{}` → `{}` |

- **代理日志审计（`/admin/logs`）**：共 `112` 次模型调用，**`112/112` 成功、`0` 错误**（`sop_review` 23 次 avg `3.59s` / max `10.03s` / max_tokens `12197`；`sop_final_review` 52 次 avg `2.16s` / max `6.93s` / max_tokens `11839`；`minutes_compose` 37 次 avg `21.28s` / max `107.47s` / max_tokens `28819`；`0` 次 `MODEL_OUTPUT_LIMIT`、`0` 次 `INVALID_EVIDENCE`、`0` 次 `minutes_compose` 错误）。
- **观察项记录**：`0919-15` 在 `sop_final_review`（`thinking=disabled`）其中 1 个扫描子批上出现 1 次瞬态 `MODEL_INVALID_OUTPUT`，经 `v08_final_reruns` 复用 6 份缓存备忘录自动重试成功；`0919-23` 终审在 `thinking=disabled` 下收敛至 `11/13`（`sop-base-12,13` 未覆盖，优化前为 `13/13`）。

## 发布基线与二轮高思考加固（`cfe7859`，`dev` / `test` + `192.168.16.69`）

1. **一轮发布归档**：`26c4e3b` 已晋级 `prod`/`main` 并打标 `release-20261204`（本地与 `192.168.16.69` 完成升级及冒烟验证）。
2. **二轮质量加固改动（`cfe7859`）**：
   - 默认策略切换：`sop_review.thinking=enabled`（代理默认 `HIAGENT_MOCK_CAPABILITY_REASONING_EFFORT=sop_review=high`）、`sop_final_review.thinking=enabled`（`medium`）、`sop.group_max_points=8`、`sop.main_final_deadline_seconds=120`。
   - 提示词与冲突复核防线：`v07_review.py` 扫描/回读提示词增加非封闭枚举等效措施禁机械否决约束；`v08_final_evidence.py` 的 `_RECHECK_PROMPT` 显式区分并保护 `conflict_kind=revoked` 与 `conflict_kind=phase_downgrade`。
   - 代理稳定性与词表：新增 `HIAGENT_MOCK_CAPABILITY_REASONING_EFFORT`、15s `connect_timeout` 与 `httpx.TransportError` 指数退避重试（`0.5s, 1.5s`）；`asr_glossary.py` 扩充至 `27` 词条（新增 `淡美值仓/舱`、`新H O P/H O P`、`帕斯/怕是→PSI`、`五格→五个`）。
3. **验证与实测结果**：
   - 定向单测与契约检查（12 个测试文件，`--basetemp` 隔离目录）：**`256 passed, 10 skipped, 0 failed`**。
   - 测试服 `192.168.16.69`（`nanhang-sop-primary:cfe7859`）3 场真实会议端到端全流程（默认配置零调参）：
     - **可用性与词表**：3/3 全部一次成功，`120/120` 次代理调用成功（`0` 失败、`0` 截断、`0` `INVALID_EVIDENCE`），9/9 OpenAPI `TaskResponse` 校验 OK，3 场正文残余 ASR 错词全部为 `{}`（`750帕斯/五格` 已精准输出 `750 PSI/5个`）。
     - **`sop-base-11` 与 `phase_downgrade` 修复生效**：`0919-33`（`7/13 → 11/13 → 11/13`）不再误推翻高风险锂电池项，蓝绿红 100% 一致；`0919-15`（`10/13 → 11/13 → 12/13`）`sop-base-07/13` 与 `0919-33` `sop-base-07` 稳定锁定 `covered_by=main`。
     - **已记录权衡与边界**：开启 `sop_review(high)` 后主会耗时升至 `67.5s–79.6s`（超出 30s 预期），补录 `7.0s–31.1s`，纪要 `270.1s–364.1s`；`0919-23` 主会凭 `main-0008` 宽松覆盖 `03/04` 达 `12/13` 后，终审将 `04` 纠偏改引补录而触发 V0.8 `main_omitted_rule_ids` 蓝绿缺席边界；`0919-15` `sop-base-08` QA #1 含 1 处末句 `role=question`。详情见 `runtime/real_meeting_eval_20261204/`。
   - **当前待决定事项**：是否因 30s SLA 与防开场泛称过宽将 `sop_review` 从 `high` 回调至 `medium`/`low` 并收紧 `sop-base-03/04` 规则，以及确认 `cfe7859` 是否晋级 `prod`/`main`。
