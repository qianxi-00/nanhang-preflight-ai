# QA、SOP 与协作纪要本地 dev 集成

从本地 dev 与公司 GitLab 的共同基线 `57045f95eada23659eb1738b0fb410b202388af0` 建独立工作树。按 [SOP 与纪要交接](../handoffs/sop-minutes-local-dev.md) 和 [QA 集成交接](../handoffs/qa-local-dev.md) 先合 SOP 与纪要 `4db597ec5d24f6e785204e35fb442b4d9f092252`，再合 QA `ada2d2b90f87001f0f7aea6379ca2fbc69b762ec`。合并点为 `000fc2ebed91c82633f9ea29a2dbd744fa5d1740`。工作索引取并集，保留两边依赖并锁定版本。根工作区的原有改动由 Git 差异指纹复核。本轮只在本机集成与验收。

## 核验方法

执行 `uv sync --locked`。后端完整回归使用 `uv run --no-env-file --locked pytest -q -p no:cacheprovider`，启用独立 pgvector PostgreSQL 和本机真实 DocReader。前端使用 `node --test tools/qa_workbench/*.test.mjs`。合并版 QA 只读工作台使用 18123；正式 Worker 在独立 schema 对合成资料做首次发布、更新、停用和重放，并独立检查持久帧及 PDF 物理页。

SOP 使用官方 `deepseek-flash`、`json_mode`，分别执行 `v08_eval --mode flow` 内置场景与授权 A/B/C 原始批次回放，每场重复三轮。记录每阶段路由、任务状态、引文证据、耗时和调用量。受限样本、模型请求明细与逐点证据留在本工作树 `.runtime` 私有目录。

## 验收记录

合并点后端 501 项与前端 17 项通过。首次真实 SOP 运行出现模型超时和终审结构拒绝。用现有实验配置显式关闭思考，保留 45 秒请求时限和原任务预算。终审修复 `c9d5379e18bfcc9d8422c42e6153a9896e2906a1` 为每条旧引文分配要点范围内的候选号，要求逐条处置，并维持段址及逐字反查。该提交后端 509 项、前端 17 项通过。QA 正式 Worker 八轮通过，四条 PDF 引文唯一命中物理第 2 页，旧轮重放与持久帧一致。

同一提交的三个合成 SOP 场景均生成纪要，补录场景有一个覆盖点、一个规则和一个关键事实与标注不符。A/B/C 九轮主会终审全部成功，C 三轮补录终审全部成功，九轮纪要任务在独立终审内返回 `MODEL_INVALID_OUTPUT`。C 场受限遥测确认模型为一个未覆盖的非装具要点附带了装具专用条件，旧候选已经全部处置，终审仍被拒绝。修复将专用条件的校验限于已覆盖的装具要点，其余裁决清空此字段。完成验收后再将实测提交快进到本地 dev。
