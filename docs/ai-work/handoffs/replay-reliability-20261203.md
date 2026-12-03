# 回放可靠性与容量修复交接（2026-12-03）

## 当前状态

- 工作树：`C:/Users/15146/orca/workspaces/NanHang/abc-dev-integration-20261202`
- 分支：`agent/abc-dev-integration-20261202`
- HEAD：`13e0d1194e60253531d05129afbe13d1651dfe99`，工作树干净
- 未推送、未合入本地 `dev`、未晋级 test/prod/main、未部署 18117
- 用户已批准尝试“按输出预算拆分扫描/起草”和“调整任务 deadline 或内部重跑次数”；随后要求停止继续测试，把进度交给下一个 Agent

已提交：

| 提交 | 内容 |
| --- | --- |
| `e589aea` | 有界修复预算、单要点不拆分、请求级 Schema、独立扫描/起草/终审并行、回放按 `worker_concurrency` 运行 |
| `184a470` | 记录两后端首次复跑仍失败，保留候选 |
| `13e0d11` | 纪要扫描按最多 4 条规则拆批，避免单次 reasoning 占满输出上限；回归改为不依赖并行调用顺序 |

方案与记录：

- [回放可靠性与性能修复方案](../plans/2026-12-02-replay-reliability-repair.md)
- [统一 dev 集成记录](../tasks/unified-dev-integration.md:152)
- [工作索引](../README.md)

## 已验证

在 `13e0d11` 上：

- 默认全仓：**1272 passed / 27 skipped**（`uv run --no-env-file --locked pytest -q -p no:cacheprovider -rs --tb=short`）
- `uv lock --check --offline` 通过；CRLF 差异检查通过
- Node 工作台 18 passed（QA 代码自 `aec469b` 未变，之前的 QA 实模 HTTP/SSE 结果继续有效）

在 `e589aea` 上（拆分扫描之前）：

- 一次性 PostgreSQL + 补丁 PDF 全仓：**1297 passed / 1 skipped**（唯一跳过是仅 SQLite 的 CLI 目标检查）
- 正式 Dockerfile + 隔离 Compose 五场景：OpenAI、Dify 均 `passed`，资源已清理

**尚未在 `13e0d11` 重跑**：PostgreSQL + 补丁 PDF 全仓、正式 Compose 五场景。拆分只改纪要扫描批次和测试断言，但合并前仍应补跑。

## 真实主会回放实验

同一素材（真实主会 156 段 + 合成补录 24 段）、同一模型 `deepseek/deepseek-flash`、输入 64,000 字节、输出 32,768 token、单次 180 秒；除下表注明外，任务 deadline 600 秒。

| 运行 | 代码 | 配置 | 结果 | 证据 |
| --- | --- | --- | --- | --- |
| OpenAI 1 | `e589aea` | reruns=1 | `passed=false`；第 1 次 `TASK_DEADLINE`（28 次调用），第 2 次 `MODEL_OUTPUT_LIMIT` | `runtime/abc-replay-openai-reliability/` |
| Dify 1 | `e589aea` | reruns=1 | `passed=false`；第 1 次 `TASK_DEADLINE`（35 次调用），第 2 次 `MODEL_OUTPUT_LIMIT` | `runtime/abc-replay-dify-reliability/` |
| OpenAI 2 | `13e0d11` | reruns=2 | `passed=false`；三次尝试均 `TASK_DEADLINE`（29 / 18 / 4 次调用） | `runtime/abc-replay-openai-reliability-2/` |
| OpenAI 3 | `13e0d11` | reruns=3 | `passed=false`；四次尝试均 `TASK_DEADLINE`（19 / 35 / 4 / 7 次调用）；第 4 次已完成扫描并进入起草，起草调用只剩约 22 秒 | `runtime/abc-replay-openai-reliability-3/` |
| OpenAI 4 | `13e0d11` | deadline 1200 秒，reruns=2 | **无任务结论**：1,508.6 秒时 `RemoteProtocolError` 中止，`completed=false`，55 次业务调用 | `runtime/abc-replay-openai-reliability-4/` |
| OpenAI 5 | `13e0d11` | deadline 1200 秒，reruns=2 | 用户要求停止时仍在运行；只有部分输出，不能作为结果 | `runtime/abc-replay-openai-reliability-5/` |

关键失败点：

- `e589aea` 两后端都卡在 `minutes/v08/aligned-3/rerun/1/scan/0/0`。OpenAI 该次 166.2 秒、`finish_reason=length`、completion 32,768 token，其中 reasoning 29,777 token；Dify 先两次 180 秒超时，第三次 173.2 秒后同样 `length`。
- `13e0d11` 拆分后，单批 4 条规则仍要约 130–180 秒、20,000–30,000 reasoning token；reasoning 主要随扫描段落和提示词复杂度增长，不随规则数线性下降。
- 600 秒内完不成“对齐终审 + 扫描 + 起草”。多次重跑确实在积累缓存：`reruns=3` 的第 4 次尝试完成了剩余扫描批次并进入起草，但只剩约 22 秒，起草全部超时。
- `v08_final_reruns` 配置上限是 3（`platform/config.py:34`），不能靠继续加 reruns 解决。
- 1200 秒实验的第 1 次运行被 `RemoteProtocolError` 中止，尚未得到“1200 秒是否足够”的结论；第 2 次运行被用户停止。

## 诊断

这是容量与输出契约问题，不是适配器差异或集成回归：

- 两后端同模型、同请求、同上限，失败点一致。
- 提示词、覆盖判定、金标和评分器相对 `0abd922` 未变。
- 适配器如实把 `finish_reason=length` 映射为 `MODEL_OUTPUT_LIMIT`，没有重试掩盖。
- 修复后的流程比上一轮推进更多：上一轮 OpenAI 纪要任务全部耗在独立终审、未进入纪要；本轮第 4 次尝试已进入起草。

## 建议下一步

1. **先补完 1200 秒实验**：在 `13e0d11` 上重跑 OpenAI，`V07_MINUTES_DEADLINE_SECONDS=1200`、`V08_FINAL_RERUNS=2`。若通过，再用同配置跑 Dify。命令见下。
2. 若 1200 秒仍在起草阶段失败，再考虑**拆分起草请求**（按议题或候选组分批）或**缩小扫描段落窗口**；这两项都会改变模型可见上下文，需要单独评审和回归，不能直接改提示词/金标/评分器。
3. 在 `13e0d11` 上补跑一次性 PostgreSQL + 补丁 PDF 全仓、正式 Compose 五场景。
4. 全部门槛通过后才讨论快进本地 `dev`；仍不推送、不晋级、不部署 18117。

回放命令（在候选工作树执行，输出目录必须在根仓库 `runtime/` 下且不存在）：

```powershell
$env:PYTHONIOENCODING='utf-8'
$env:V08_FINAL_RERUNS='2'
$env:V07_MINUTES_DEADLINE_SECONDS='1200'
& '.venv/Scripts/python.exe' 'C:/Users/15146/Job Coding/NanHang/runtime/abc-integration/replay_driver.py' `
  --backend openai `
  --output 'C:/Users/15146/Job Coding/NanHang/runtime/abc-replay-openai-<new>'
```

把 `--backend openai` 换成 `dify_workflow` 即 Dify 轮；Dify 使用 `runtime/dify-local/client.env` 中的已发布 workflow `62a40000-d6e4-46ba-8647-0b655dc56965`、profile `nanhang-local-json-v2`。

## 重要约束

- 不修改业务覆盖标准、金标、评分器；不改提示词或判定逻辑来“过测试”。
- 不放宽校验、不无限重试、不把失败回执改成成功、不覆盖历史失败报告。
- 回放期间工作树必须干净，`candidate_code_unchanged` 才算通过。
- 不打印或提交凭据、私钥、完整业务转写或模型 I/O；真实原文只留在本地忽略目录。
- 提交身份 `Cao Ke <1964055097@qq.com>`；公司 GitLab 为发布源，不推旧 GitHub 镜像。
- 已中止的运行 4/5 的容器和进程已停止；运行 4 有 `report.json`（`completed=false`），运行 5 只有部分输出，均不能当作通过或失败结论。
