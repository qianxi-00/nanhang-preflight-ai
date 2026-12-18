# Bug 全流程排查修复工作流与测试台 ASR 直连接入记录（2026-12-11）

## 目标与背景

建立「**腾讯文档 Bug 表 → 内网 GitLab Issue → 192.168.16.69 只读日志/OceanBase/ASR 复现排查 → 脱敏结构化评论与标签沉淀 → 下游 AGY Agent 认领修复提 MR**」的可复用自动化工作流，同时为统一测试台（`tools/test_console`，`18118` 端口）补齐可选的会议音频直连公司 `gz-yuyi-asr` 离线转写能力，在不触碰内网离线生产包的前提下压缩一线 Bug 定界与复现周期。

### 已对齐核心设计决策

| 维度 | 决策 |
|---|---|
| **架构分层** | AGY 编排层（仓库专属 `nanhang-bug-triage` / `nanhang-bug-fix` Skills，按需优先，后续可一键挂接工作日定时分诊）+ 确定性 Python CLI（`tools/bug_triage/`，零新增第三方依赖） |
| **Issue 同步范围** | 仅搬运 `bug状态=打开` 且（`研发人员=曹科` / 未分配 / `问题类型`含`算法`）条目；排除明确指派给其他研发与已关闭条目；按 `[bug_id]` + `<!-- bug-id:<id> -->` 幂等去重 |
| **GitLab 17-Label 状态机** | 5 个互斥 `triage:*` + 4 个互斥 `fix:*`（仅允许配合 `triage:algo-bug`）+ 3 个优先级 `P0/P1/P2` + 5 个模块 `module:*`；非算法/环境/无法复现单保持 `open` 等待复测，下游修复 Agent 仅消费 `list-ready`（`triage:algo-bug` + `fix:ready`） |
| **复现与 ASR 链路** | 排查复现优先 `export-transcript` 读取 OceanBase `icc_collab_transcript` 已有转写，缺失或需对比离线效果时再走 `gz-yuyi-asr`；测试台通过可选 `CONSOLE_ASR_BASE_URL` 启用音频上传（未配置时 UI 零变化，不改动 `deploy/intranet/`） |
| **修复安全门禁** | 下游修复 Agent 仅基于 `origin/dev` 创建 `agent/fix-issue-<iid>` 分支 → 红灯回归单测 + 最小根因修复 → 全量 `pytest` + `web_test.mjs` → 建指向 `dev` 的 MR 并切 `fix:mr-ready` 等待人工 Review（严禁直推主干、自动合并或自动部署） |

---

## 一、核心交付清单

### 1.1 测试台（`18118`）音频直连 `gz-yuyi-asr` 离线转写

- [`tools/test_console/parsers.py`](../../../tools/test_console/parsers.py)：扩展原生解析 `gz-yuyi-asr` 离线任务 JSON（`Response.Data.ResultDetail` / `Data.ResultDetail` / `ResultDetail`），导出共用函数 `parse_yuyi_asr_result_detail()`（支持 `SpeakerName` 命中回退 `Speaker{id}`）。
- [`tools/test_console/asr_client.py`](../../../tools/test_console/asr_client.py)：基于标准库 + `httpx`（`trust_env=False` 绕过外网代理）实现异步与同步离线转写客户端（`probe_asr_health`、`create_asr_upload_task`、`get_asr_task_status`、`cancel_asr_task`、`transcribe_audio_file_sync`），供测试台 BFF 与 `tools/bug_triage` 共同复用。
- [`tools/test_console/server.py`](../../../tools/test_console/server.py)：新增可选配置 `CONSOLE_ASR_BASE_URL` / `CONSOLE_ASR_HOTWORD_ID`、`GET /api/config` `has_asr` 标志、`POST /api/env/health` `asr` 探活，以及 3 条受会话鉴权保护的 BFF 代理路由（`POST /api/sop/asr/tasks`、`GET /api/sop/asr/tasks/{task_id}`、`POST /api/sop/asr/tasks/{task_id}/cancel`）。
- [`tools/test_console/web/api.mjs`](../../../tools/test_console/web/api.mjs)、[`app.mjs`](../../../tools/test_console/web/app.mjs)、[`meeting.mjs`](../../../tools/test_console/web/meeting.mjs) 与 [`web_test.mjs`](../../../tools/test_console/web_test.mjs)：`has_asr=true` 时扩展主会/补录音频上传、展示实时阶段进度与取消按钮并自动回填标准分句；`has_asr=false` 时保持原界面零变化。
- [`deploy/compose.console.yaml`](../../../deploy/compose.console.yaml)：补充可选环境变量 `CONSOLE_ASR_BASE_URL` / `CONSOLE_ASR_HOTWORD_ID` 注释说明（不改动 `deploy/intranet/`）。
- [`tests/test_console_asr.py`](../../../tests/test_console_asr.py)：覆盖解析器、ASR 客户端与 FastAPI BFF 鉴权/状态码/探活全路径单元测试。

### 1.2 确定性 Bug 分诊与诊断工具包（`tools/bug_triage/`）

- [`tools/bug_triage/models.py`](../../../tools/bug_triage/models.py)：`BugItem` 数据模型、`should_import_bug()` 筛选逻辑、17 个标准 Label 定义、`validate_label_transition()` 互斥守卫、`assert_no_secrets()` 防泄露校验与 Issue 格式化函数。
- [`tools/bug_triage/gitlab_client.py`](../../../tools/bug_triage/gitlab_client.py)：内网 GitLab v4 API 封装（`trust_env=False` 直连 `192.168.16.90:8888`），支持 `ensure_labels`、`upsert_bug_issue`、`post_comment_and_transition`（含幂等锚点）、`list_ready_for_fix`、`create_merge_request`（强制 `agent/* → dev`）。
- [`tools/bug_triage/server_diag.py`](../../../tools/bug_triage/server_diag.py)：基于 `~/.ssh/config` 的 `192.168.16.69` 只读诊断采集（容器日志统计、非敏感 env 元数据、OceanBase `sop_v07_*` / `icc_collab_*` 表统计）与 `export_business_transcript()`（仅落 `.runtime/bug-repro/`，stdout 零原文）。
- [`tools/bug_triage/cli.py`](../../../tools/bug_triage/cli.py)、[`__init__.py`](../../../tools/bug_triage/__init__.py)、[`__main__.py`](../../../tools/bug_triage/__main__.py)：统一子命令 `labels ensure` / `sync` / `diag` / `export-transcript` / `asr-transcribe` / `comment` / `list-ready` / `create-mr`。
- [`tests/test_bug_triage.py`](../../../tests/test_bug_triage.py)：离线单测覆盖筛选规则、标签互斥守卫、脱敏拦阻、GitLab 客户端幂等与分支安全门禁、CLI 子命令解析。

### 1.3 AGY 专属 Skills 与流程文档

- [`.agents/skills/nanhang-bug-triage/SKILL.md`](../../../.agents/skills/nanhang-bug-triage/SKILL.md)：面向分诊 Agent 的标准作业程序（腾讯文档 + 截图识别 → 幂等建单 → 69 诊断 → 决策树与复现优先级 → 5 段式脱敏评论与标签流转）。
- [`.agents/skills/nanhang-bug-fix/SKILL.md`](../../../.agents/skills/nanhang-bug-fix/SKILL.md)：面向下游修复 Agent 的标准作业程序（`list-ready` → 抢占 `fix:in-progress` → `agent/fix-issue-<iid>` → `lazy-senior-dev` 红绿回归修复 → 全量门禁 → 推分支建 `dev` MR → 切 `fix:mr-ready`）。
- [`docs/workflows/bug-triage-and-fix-workflow.md`](../../workflows/bug-triage-and-fix-workflow.md)：全流程架构图、17-Label 状态机、CLI 速查、Issue/评论/MR 模板、测试台 `CONSOLE_ASR_BASE_URL` 配置手册、隐私核查表与工作日定时巡检 `sidecar.json` 参考配置。

---

## 二、外部依赖与隐私合规边界

1. **外部环境待对齐项（不阻塞本轮交付与 GitLab 首轮验收）**：
   - **业务测试后端 Token 与回调地址**：`192.168.16.89:10880` / `10881` 已实测为 Nginx 静态前端（`POST /api/v1/sop-provider/task-results` 返回 `405`），需业务后端对齐 `69` 的 20 位统一 `SERVICE_TOKEN` 并提供真实后端回调地址与端口。
   - **公司 ASR 服务 HTTP 地址**：将新版测试台上线 `192.168.16.69` 前，需确认 `192.168.16.105` 上 `gz-yuyi-asr` 的实际 HTTP 端口并写入 `console.env` 的 `CONSOLE_ASR_BASE_URL`。
2. **合规与零侵入红线**：
   - 严禁在 Issue、评论、日志或 Git 提交中输出任何密钥、明文 Token 或含密 DSN；
   - 严禁将完整真实会议转写写入 GitLab 或 Git 仓库，亦禁止发往未批准外部模型；本地导出固定位于 `.gitignore` 忽略的 `.runtime/bug-repro/`；
   - `deploy/intranet/` 内网生产离线包保持原样，零影响。

---

## 三、独立审计、自动化门禁与首轮实弹验收结果（已通过）

### 3.1 跨组件契约与安全审计（PASS，0 阻塞）

- `tools/bug_triage/cli.py` ↔ `tools/test_console/asr_client.py` / `parsers.py`：`transcribe_audio_file_sync` 与 `parse_yuyi_asr_result_detail` 签名与返回键 100% 对齐。
- `.agents/skills/nanhang-bug-{triage,fix}/SKILL.md` 及 [`docs/workflows/bug-triage-and-fix-workflow.md`](../../workflows/bug-triage-and-fix-workflow.md) ↔ `tools/bug_triage/{cli.py,models.py}`：8 个子命令、全部参数、18 个 `BugItem` 字段、17 个标准标签及色值 100% 一致（Section 4.1 模板标题亦已与 `format_issue_description` 对齐）。
- `tools/test_console/server.py` 与前端：3 条 `/api/sop/asr/*` 路由均受 `auth_and_headers`（会话鉴权 `401` + CSRF `403`）保护，`trust_env=False`；`has_asr=false` 保持界面零变化并返回 `503 ASR_UNCONFIGURED`；`deploy/intranet/` 未触碰；全部新增/修改文件经 `assert_no_secrets` 复检 0 密钥泄露。

### 3.2 自动化测试门禁（全绿）

- [x] **新增与关联 Python 单测**（`tests/test_console_asr.py tests/test_bug_triage.py tests/test_console_bff.py tests/test_intranet_deploy_and_logging.py`）：**`88 passed, 0 failed`**（`3.75s`）
- [x] **全量 Python 离线门禁**（`pytest -q`）：**`1388 passed, 36 skipped, 0 failed`**（`174.34s`）
- [x] **测试控制台前端单测**（`node tools/test_console/web_test.mjs`）：**`32 passed, 0 failed`**（`40.05ms`）

### 3.3 内网 GitLab 与 `192.168.16.69` 首轮实弹验收（`20261211_03`、`20261211_04`，PASS）

- [x] **`labels ensure` 幂等初始化**：首轮在 `caoke/nanhang-preflight-ai` 创建 **`17/17`** 标准 Label（`created=17, existing=0`），二次执行确认 100% 幂等（`created=0, existing=17`）。
- [x] **`sync` 筛选与二次幂等复测**（4 条在线文档记录）：
  - 首轮：`filtered=2`（`20261211_01`、`20261211_02` 为 `assigned_to_other` 过滤），`created=2`：
    - `20261211_03` → **Issue [#1](http://192.168.16.90:8888/caoke/nanhang-preflight-ai/-/issues/1)**（初始标签 `P0`、`module:sop`、`triage:new`）
    - `20261211_04` → **Issue [#2](http://192.168.16.90:8888/caoke/nanhang-preflight-ai/-/issues/2)**（初始标签 `P0`、`module:sop`、`triage:new`）
  - 二次执行：`created=0, skipped=2, filtered=2`（100% 幂等，0 重复建单）。
- [x] **`192.168.16.69` 只读 `diag` 采集**（有效 JSON，通过 `assert_no_secrets`，零改动测试服）：
  - `20261211_03`（`record_id=953`，`2026-12-11T07:43:00Z` ~ `08:06:00Z`）：`start:401=2`、`transcripts:401=989`（`auth_rejected=991`，100% `invalid_token`）；`sop_v07_meetings` 当日 `0` 条；`icc_collab_transcript=109` 段；`api.env` 修改于 `2026-12-08T10:11:05Z`（20 位 Token vs 64 位 `api.env.bak-20261207`，一致性 `false`）；`sop_v08_outbox pending=28`。
  - `20261211_04`（`record_id=954`，`2026-12-11T08:48:00Z` ~ `09:22:00Z`）：`start:401=1`、`transcripts:401=4149`（`auth_rejected=4150`，100% `invalid_token`）；`sop_v07_meetings` 当日 `0` 条；`icc_collab_transcript=286` 段（`2 NORMAL + 2 SUPPLEMENT` 音频记录）。
- [x] **`comment` 脱敏评论与幂等状态流转**：
  - Issue [#1](http://192.168.16.90:8888/caoke/nanhang-preflight-ai/-/issues/1)（`triage-20261211-03-v1`）：写入 5 段式脱敏评论（`note_id=414`），原子切换标签至 `P0`、`module:sop`、`triage:env-config`；同 `--idempotency-key` 复跑验证 `note_created=false, labels_updated=false`（0 重复刷评）。
  - Issue [#2](http://192.168.16.90:8888/caoke/nanhang-preflight-ai/-/issues/2)（`triage-20261211-04-v1`）：写入 5 段式脱敏评论（`note_id=415`），原子切换标签至 `P0`、`module:sop`、`triage:env-config`。
- [x] **`list-ready` 隔离校验**：返回 `{"count": 0, "issues": []}`，确认下游 Fix Agent 不会误领 `triage:env-config` Issue；全部 Issue 与评论零密钥、零真实转写原文，`deploy/intranet/` 未被触碰。

---

## 四、测试台 ASR 设置增强与 `192.168.16.69:18118` 实机上线验收（2026-12-11 追加）

- **前端环境设置与一键直推增强**：
  - [`tools/test_console/server.py`](../../../tools/test_console/server.py)：`/api/config`（鉴权后）暴露 `default_env.asr_base_url`；新增 `_resolve_asr_url(request)` 支持请求头 `X-Target-Asr-Url` 运行时覆盖并复用 `validate_target_origin` SSRF 拦截（禁止回环/云元数据地址），覆盖 `/api/env/health` 与全部 3 条 `/api/sop/asr/*` 路由。
  - [`tools/test_console/web/{index.html,api.mjs,app.mjs,meeting.mjs}`](../../../tools/test_console/web/index.html)：右上角「当前环境」设置弹窗新增「公司 ASR 离线转写地址」输入框、`恢复默认` 按钮与 `ASR 服务` 健康探活卡片，保存后即时热更新页面音频上传能力；主会（Step 1）与补录（Step 3）新增显眼「上传录音转写」按钮与「录音转写完成后自动推送至算法接口」复选框（默认勾选），转写完成后自动转为标准 SOP 分句并可自动发起主会/补录推流。
  - [`deploy/compose.local.yaml`](../../../deploy/compose.local.yaml)：本地开发默认透传 `CONSOLE_ASR_BASE_URL=${CONSOLE_ASR_BASE_URL:-http://192.168.16.105:18080}`（`deploy/intranet/` 仍保持零侵入）。
- **追加验证结果**：
  - 本地专项回归：`uv run --locked pytest tests/test_console_asr.py tests/test_console_bff.py tests/test_bug_triage.py -q` → **`77 passed, 0 failed`**；`node tools/test_console/web_test.mjs` → **`33 passed, 0 failed`**。
  - **`192.168.16.69:18118` 实机上线与实连 `192.168.16.105:18080` 验收**：已同步 `tools/test_console/` 并在 `/data/caoke/.nanhang-sop-v07/console.env`（留存备份 `console.env.bak-20261211-asr`）写入 `CONSOLE_ASR_BASE_URL=http://192.168.16.105:18080`，仅重建 `nanhang-sop-v07-test-console-1`；实测 `/healthz` `200`、`/api/config` `has_asr=true`、`POST /api/env/health` 四项全绿（`asr`: `59.1ms`, `LicensedRoutes=10`, `url=http://192.168.16.105:18080`）、SSRF `127.0.0.1` 拦截 `400 INVALID_ASR_URL`、合成 1.5s WAV 实传 `POST /api/sop/asr/tasks`（`202`, `task_id=2465`）→ 轮询 `GET /api/sop/asr/tasks/2465` 返回 `200 status=succeeded, format=yuyi_asr`。

---

## 五、未验证项与下一步

1. **业务侧 401/405 联调闭环**：业务后端同步 20 位 `SERVICE_TOKEN` 与真实回调地址后，复测 `20261211_03` / `20261211_04` 并闭环关单。
2. **可选定时分诊上线**：按需运行多轮稳定后，参考 [`docs/workflows/bug-triage-and-fix-workflow.md`](../../workflows/bug-triage-and-fix-workflow.md) 第 7 节部署 `NanHang Bug Triage Patrol` Sidecar，经试跑验证权限后由人工在 Automations 面板启用。
3. **首个算法缺陷 MR 闭环验证**：待后续出现真实 `triage:algo-bug` + `fix:ready` Issue 时，实测 `nanhang-bug-fix` 全链路创建 `agent/fix-issue-<iid>` → `dev` MR 并人工 Review。
