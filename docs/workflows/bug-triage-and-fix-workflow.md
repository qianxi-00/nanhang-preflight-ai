# 航前协作 Bug 全流程排查修复工作流与测试台 ASR 接入指南

本文档定义航前协作算法仓库的「**腾讯文档 Bug 表 → 内网 GitLab Issue → 69 测试服只读诊断/ASR 复现 → 结构化评论与标签沉淀 → 下游 Agent 认领修复提 MR**」标准工作流，同时说明统一测试台（`tools/test_console`，`18118` 端口）可选直连公司 `gz-yuyi-asr` 离线转写的配置方式，以及后续一键挂接 AGY 定时巡检的参考配置。

- 排查分诊 Skill：[`.agents/skills/nanhang-bug-triage/SKILL.md`](../../.agents/skills/nanhang-bug-triage/SKILL.md)
- 下游修复 Skill：[`.agents/skills/nanhang-bug-fix/SKILL.md`](../../.agents/skills/nanhang-bug-fix/SKILL.md)
- 确定性工具包：`tools/bug_triage/`（统一入口 `uv run python -m tools.bug_triage`）
- 统一测试台 ASR 模块：`tools/test_console/asr_client.py`、`tools/test_console/parsers.py`、`tools/test_console/server.py`

---

## 1. 整体架构与数据流

```mermaid
flowchart TD
    D["腾讯文档 Bug 表 (docs.qq.com)"] -->|"AGY browser 子代理读取 + 截图 OCR"| S["Stage 1: tools.bug_triage sync (过滤 曹科/未分配/算法 + bug_id 幂等建单)"]
    S -->|"新建 Issue (triage:new)"| GL[("内网 GitLab Issues (caoke/nanhang-preflight-ai)")]
    GL -->|"nanhang-bug-triage Skill"| DIAG["Stage 2: tools.bug_triage diag (只读采集 69 容器日志 + OceanBase 元数据)"]
    DIAG --> R{"需要文本/音频复现？"}
    R -->|"OceanBase 已有转写"| DB["export-transcript (导出 icc_collab_transcript 至 .runtime/bug-repro/)"]
    R -->|"无转写或需对比离线 ASR"| ASR["asr-transcribe / 测试台 18118 (gz-yuyi-asr 离线上传与轮询)"]
    R -->|"日志已直接定界 (如 401/405)"| VERDICT
    DB --> VERDICT["脱敏结论 + 证据链 + 修复建议 (tools.bug_triage comment 写评论并切标签)"]
    ASR --> VERDICT
    VERDICT -->|"环境 / 非算法 / 无法复现"| HOLD["triage:env-config / triage:non-algo / triage:cannot-repro (保持 open 等待复测或外部对齐)"]
    VERDICT -->|"确认算法缺陷"| READY["triage:algo-bug + fix:ready"]
    READY -->|"nanhang-bug-fix Skill (下游 Agent 认领)"| FIX["Stage 3: 切 fix:in-progress -> dev 拉 agent/fix-issue-N -> 红灯回归单测 + 最小根因修复 + 全量门禁"]
    FIX -->|"tools.bug_triage create-mr"| MR["创建指向 dev 的 Merge Request -> 回写 MR 链接与测试结果 -> 切 fix:mr-ready"]
    MR --> HUMAN["人工 Review -> 合并 dev -> 单向晋级 test / prod"]
```

### 职责分层

| 层级 | 组件 | 职责 |
|---|---|---|
| **编排与判断层** | AGY 专属 Skills（`nanhang-bug-triage` / `nanhang-bug-fix`） | 浏览器读取腾讯文档与截图文字、研判日志/库/代码根因、编写回归单测与最小修复 |
| **确定性工具层** | `tools/bug_triage/` CLI | 零新增第三方依赖（标准库 + `httpx`）；负责过滤筛选、GitLab 幂等建单/评论/标签守卫/建 MR、69 只读诊断采集、脱敏防密钥泄露校验 |
| **音频转写复现层** | `tools/test_console/asr_client.py` + BFF/前端 | 复用同一套 `gz-yuyi-asr` 离线异步客户端，服务 CLI `asr-transcribe` 与测试台 `18118` 拖拽上传音频 |

---

## 2. GitLab 17-Label 状态机

由 `uv run python -m tools.bug_triage labels ensure` 幂等初始化以下 **17 个标准标签**：

| 分组 | Label 名称 | 颜色 | 语义与流转规则 |
|---|---|---|---|
| **分诊态（互斥，最多 1 个）** | `triage:new` | `#428BCA` | 刚从腾讯文档同步建单，尚未开始排查 |
| | `triage:algo-bug` | `#D9534F` | 已确认为算法代码、提示词、策略或测试台缺陷 |
| | `triage:env-config` | `#F0AD4E` | 测试环境配置、鉴权、回调或部署问题（如 `SERVICE_TOKEN` 失步） |
| | `triage:non-algo` | `#7F8C8D` | 已确认属前端、业务后端、上游 ASR 或业务数据侧问题 |
| | `triage:cannot-repro` | `#9B59B6` | 缺少航班/时间/样本且无法关联日志，评论已列出需补充项 |
| **修复态（互斥，最多 1 个，仅允许配合 `triage:algo-bug`）** | `fix:ready` | `#1AAA55` | 根因与修复方向已写入评论，可供下游 Fix Agent 认领 |
| | `fix:in-progress` | `#1F75CB` | 已有 Fix Agent 认领修复中（防止并发重复认领） |
| | `fix:mr-ready` | `#2ECC71` | 已提交指向 `dev` 的 Merge Request 且全量门禁通过，等待人工 Review |
| | `fix:verified` | `#009966` | 已合并且测试环境复测通过（人工核验后可关单） |
| **优先级（可 0–1 个）** | `P0` | `#CC0033` | 对应在线文档 P0 优先级（`list-ready` 最高排序） |
| | `P1` | `#E67E22` | 对应在线文档 P1 优先级 |
| | `P2` | `#3498DB` | 对应在线文档 P2 优先级 |
| **模块归属（自动推断）** | `module:sop` | `#5843AD` | SOP 审查、补录、校验、转写流相关 |
| | `module:minutes` | `#5843AD` | 协作纪要生成、路由、证据与 QA 块相关 |
| | `module:qa` | `#5843AD` | AI 智能问答、知识同步与文档解析相关 |
| | `module:risk` | `#5843AD` | AI 风险解读接口与核验相关 |
| | `module:console` | `#5843AD` | 统一测试控制台（`18118`）相关 |

### 状态守卫硬约束（`validate_label_transition` 强制校验）

1. 同一 Issue 任意时刻**最多存在 1 个 `triage:*` 标签**；切换分诊态必须同时移除旧标签（如 `--remove-labels triage:new`）。
2. 同一 Issue 任意时刻**最多存在 1 个 `fix:*` 标签**；切换修复态必须移除旧修复标签。
3. 任何 `fix:*` 标签**必须与 `triage:algo-bug` 共存**；对 `triage:env-config` / `triage:non-algo` / `triage:cannot-repro` 尝试添加 `fix:*` 会直接报错拒绝。
4. 非算法/环境/无法复现单**保持 `open`**，等待外部修复并由测试复测闭环；下游 Fix Agent 只消费 `list-ready`（即 `state=opened` 且同时带 `triage:algo-bug` + `fix:ready`）。

---

## 3. CLI 快速参考（`tools.bug_triage`）

所有子命令从仓库根目录运行 `uv run python -m tools.bug_triage <subcommand>`，标准输出统一返回结构化 UTF-8 JSON。

### 环境变量

| 变量 | 默认值 | 说明 |
|---|---|---|
| `GITLAB_HOST` | `http://192.168.16.90:8888` | 内网 GitLab 地址（客户端启用 `trust_env=False`，自动绕过本地外网 `HTTP_PROXY`） |
| `GITLAB_TOKEN` | 无（必填） | 内网 GitLab Personal Access Token（已注入用户环境变量，严禁打印或入库） |
| `GITLAB_PROJECT` | `caoke/nanhang-preflight-ai` | 目标项目路径（API 请求自动 URL 编码） |
| `YUYI_ASR_BASE_URL` | 无（`asr-transcribe` 可选） | 公司 `gz-yuyi-asr` 内网 HTTP 地址，可被 `--asr-url` 覆盖 |

### 子命令速查

| 子命令 | 用法与关键参数 | 作用 |
|---|---|---|
| `labels ensure` | `uv run python -m tools.bug_triage labels ensure` | 幂等创建缺失的 17 个标准 GitLab Label |
| `sync` | `uv run python -m tools.bug_triage sync --input <bugs.json> [--dry-run]` | 过滤 `打开` 且（`曹科`/未分配/`算法`）条目，按 `[bug_id]` + `<!-- bug-id:<id> -->` 幂等建单 |
| `diag` | `uv run python -m tools.bug_triage diag --start <UTC_ISO> --end <UTC_ISO> [--host 192.168.16.69] [--flight-no CZ3128] [--record-id 953] [--out diag.json]` | 通过 `~/.ssh/config` 只读采集 69 容器日志、脱敏 env 元数据与 OceanBase 表统计 |
| `export-transcript` | `uv run python -m tools.bug_triage export-transcript --record-id <id> [--out-dir .runtime/bug-repro] [--host 192.168.16.69]` | 只读导出 `icc_collab_transcript`（关联 `icc_collab_audio` 区分主会/补录）至本地 gitignored JSON；stdout 仅返元数据 |
| `asr-transcribe` | `uv run python -m tools.bug_triage asr-transcribe --audio <file> [--asr-url <url>] [--hotword-id <id>] [--timeout 600] --out-dir <dir>` | 调用公司 `gz-yuyi-asr` 离线转写音频并保存为标准 SOP JSON（超时自动尝试远端取消） |
| `comment` | `uv run python -m tools.bug_triage comment --iid <n> (--file <md> \| --body <str>) [--add-labels a,b] [--remove-labels c,d] [--idempotency-key <key>]` | 脱敏校验后发评论并原子更新标签；带 `--idempotency-key` 时防重复刷评 |
| `list-ready` | `uv run python -m tools.bug_triage list-ready` | 拉取 `triage:algo-bug` + `fix:ready` 开放单（按 `P0 → P1 → P2` 排序，附完整评论） |
| `create-mr` | `uv run python -m tools.bug_triage create-mr --iid <n> --source-branch <agent/...> --title <title> (--description-file <md> \| --description <str>) [--target-branch dev]` | 幂等创建指向 `dev` 的 MR；硬门禁拒绝非 `dev` 目标分支或非 `agent/` 源分支 |

---

## 4. 标准 Issue 与评论模板

### 4.1 同步建单正文模板（由 `tools/bug_triage/models.py:format_issue_description` 自动生成）

```markdown
<!-- bug-id:20261211_03 -->

## 元信息

| 字段 | 内容 |
| --- | --- |
| 问题编号 | 20261211_03 |
| 所属模块 | h6-航前一页纸-sop校验 |
| 严重程度 | 致命 |
| 优先级 | P0 |
| 问题类型 | 算法优化/缺陷 |
| Bug状态 | 打开 |
| 发现版本 | 测试版本 |
| 测试人员 | <tester> |
| 研发人员 | 曹科 |
| 表格行号 | <row_number> |
| 来源文档 | <source_url> |

## 问题描述

<verbatim description from sheet>

## 截图要点

<flight_no, Beijing time window, UI error banner, red-box details>

## 附件清单

- 截图附件：<attachment_screenshot>
- 音频附件：<attachment_audio>

## 补充记录

- **研发意见**：<dev_opinion>
- **验证情况**：<verification>
- **备注**：<remark>

来源文档：<source_url>
```

### 4.2 分诊排查结论评论模板（`nanhang-bug-triage` 必填）

```markdown
## 排查结论
- **定性**：`triage:algo-bug` + `fix:ready`（或 `triage:env-config` / `triage:non-algo` / `triage:cannot-repro`）
- **一句话结论**：<结论摘要>
- **当前责任方 / 阻塞项**：<算法侧 / 业务后端 / 运维 / 测试补充>

## 证据链
- **时间窗**：`<start_utc>` ~ `<end_utc>`（北京时间 `<start_cst>` ~ `<end_cst>`）
- **业务关联**：`bug_id=<id>`，`record_id=<id>`，`flight_no=<flight>`
- **服务日志**：<api-1 / ingress-1 / worker-1 / sender-1 / qa-worker-1 路径与状态码统计>
- **OceanBase 状态**：<sop_v07_* 与 icc_collab_* 元数据统计，严禁贴转写原文>

## 根因定位与代码指针
- `<path/to/file.py:Lxx-Lyy>`（`symbol_name`）：<根因机理>（环境/非算法单写明具体配置或上游故障点）

## 建议修复方案 / 下一步动作
- <算法单：最小外科手术式修复方向 + 合成样本回归测试要求>
- <非算法/环境/无法复现单：各方可执行的对接与复测动作>

## 复现元数据
- **复现来源**：`logs_only` / `db_transcript` / `yuyi_asr`
- **隔离复现标识**：`<repro-meeting-id 或 无>`
- **本地样本路径（仅本机 `.runtime/bug-repro/`，未入库）**：`<文件名或无>`
```

### 4.3 修复交付 MR 说明与 `fix:mr-ready` 评论模板（`nanhang-bug-fix`）

```markdown
## 修复摘要
- **关联 Issue**：Refs #<iid>
- **分支**：`agent/fix-issue-<iid>` → `dev`
- **根因复核**：<实测代码根因确认>
- **最小改动**：
  - `<file1>`: <变更要点>
  - `<test_file>`: <新增合成样本回归测试，修复前红灯 / 修复后绿灯>

## 自动化验证门禁
- `uv run --locked pytest -q` → `<exact summary>`
- `node tools/test_console/web_test.mjs` → `<exact summary>`

## 人工 Review 与合并后关注点
- 契约文档同步：<无需变更 / 已同步 docs/modules/<模块>/>
- 隐私与合规：零真实转写、零密钥、Git 身份 `Cao Ke <1964055097@qq.com>`（无 `Co-Authored-By`）
```

---

## 5. 测试台（`18118`）可选 `CONSOLE_ASR_BASE_URL` 接入指南

统一测试台（`tools/test_console`）已支持在 SOP 主会 / 补录拖拽区直接上传会议音频，由测试台后端作为受会话鉴权保护的 BFF 代理直连公司 `gz-yuyi-asr` 离线异步接口，转写完成后自动转换为标准 SOP 分句并填充工作台。

> [!IMPORTANT]
> **内网离线生产包零侵入承诺**：
> - 未设置 `CONSOLE_ASR_BASE_URL` 时，`GET /api/config` 返回 `default_env.has_asr = false`，测试台前端保持原有界面不变（不展示音频上传扩展提示），`POST /api/sop/asr/tasks` 返回 `503 ASR_UNCONFIGURED`。
> - 本特性完全位于 `tools/test_console/` 与 `deploy/compose.console.yaml`，**不修改 `deploy/intranet/` 内网生产离线部署包**，生产部署零新增依赖、零镜像变动。

### 5.1 配置项

在测试服 `console.env`（`${SOP_V07_RUNTIME_DIR:-../.runtime}/console.env`，参见 [`deploy/compose.console.yaml`](../../deploy/compose.console.yaml)）或本地运行环境中按需添加：

```dotenv
# 可选：启用测试台音频上传直连公司 gz-yuyi-asr 离线转写（留空则隐藏音频入口）
CONSOLE_ASR_BASE_URL=http://192.168.16.105:<asr_port>
# 可选：指定公司 ASR 热词表 ID（留空表示不传）
CONSOLE_ASR_HOTWORD_ID=
# 可选：单文件上传大小上限（字节，默认 100000000 = 100 MB，与已有上传限制复用）
CONSOLE_MAX_UPLOAD_BYTES=100000000
```

- 启动或更新配置后，重启 `test-console` 容器（或本地执行 `uv run python -m tools.test_console --host 127.0.0.1 --port 18118`）。
- 支持音频格式：`.wav`、`.mp3`、`.aac`、`.m4a`、`.opus`（大小写不敏感；非法后缀返回 `422`）。
- 内网请求统一关闭代理继承（`httpx` `trust_env=False`），不走外网 `HTTP_PROXY`。

### 5.2 接口映射与探活

| 测试台 BFF 路由（需控制台会话鉴权） | 上游 `gz-yuyi-asr` 接口 | 说明 |
|---|---|---|
| `GET /api/config` | — | `default_env.has_asr` 返回布尔值（不暴露内部 ASR URL） |
| `POST /api/env/health` | `GET /api/system/route_status` | 并行探活，新增 `asr` 状态行（未配置时提示未配置，不报错） |
| `POST /api/sop/asr/tasks` | `POST /api/asr/create_task_upload` | 接收 multipart 音频并透传原始二进制，返回 `202 {task_id, filename, bytes, status}` |
| `GET /api/sop/asr/tasks/{task_id}` | `GET /api/asr/task_status?TaskId=...` | 归一化状态 `processing` / `succeeded` / `failed` / `canceled`；成功时通过 `parse_yuyi_asr_result_detail()` 返回标准 `segments` 与 `transcript_text` |
| `POST /api/sop/asr/tasks/{task_id}/cancel` | `POST /api/asr/cancel_task` | 取消运行中的离线转写任务 |

---

## 6. 隐私脱敏与安全红线核查表

每次向内网 GitLab 建单、发评论、建 MR 或推送分支前，必须全部满足：

- [ ] **零密钥与凭证**：正文、评论、日志与提交中不含任何 Token（`GITLAB_TOKEN`、`SERVICE_TOKEN`、`Authorization` Bearer 令牌、PAT / API Key）、密码或含凭据的数据库连接串（`mysql+pymysql://<credentials>@<host>`）。
- [ ] **零真实会议原文入库/入 Issue**：真实录音与 OceanBase 导出的转写文件仅存放在 `.gitignore` 已忽略的 `.runtime/bug-repro/`；GitLab Issue / 评论只记录脱敏元数据（时间窗、`record_id`、分句数、规则 ID、覆盖差异、代码位置）。
- [ ] **模型合规边界**：禁止将真实业务录音或真实转写发送至未批准的外部大模型；离线测试与回归单测统一使用合成或严格脱敏样本。
- [ ] **69 测试服分诊只读**：`nanhang-bug-triage` 阶段严禁修改测试服 `.env`、重启容器或改写业务库表；复现回放使用隔离的测试 `meeting_id`。
- [ ] **分支与提交门禁**：Fix Agent 仅推送 `agent/fix-issue-<iid>` 并向 `dev` 提 MR，绝不直推 `dev`/`test`/`prod`/`main`，绝不自动合并或发版；提交身份严格为 `Cao Ke <1964055097@qq.com>` 且不含 `Co-Authored-By:` 尾标。

---

## 7. AGY 定时巡检参考配置（仅分诊，默认未启用）

当按需运行稳定后，可按 AGY Scheduled Automation 规范在用户配置目录创建以下 Sidecar，实现**工作日 10:00 / 14:00 / 17:00（北京时间）自动分诊巡检**：

- 目标路径：`C:\Users\15146\.gemini\config\sidecars\nanhang-bug-triage-patrol\sidecar.json`
- **安全边界**：定时任务**只执行 `nanhang-bug-triage`（只读查单 + 写分诊评论 + 贴标签）**，**绝不自动改代码、推分支或提 MR**；修复仍由人工按需触发 `nanhang-bug-fix` 并走 MR Review。
- **启用方式**：写入文件后，先在对话中手动试跑一次以核验权限，再由人工前往 AGY **Automations** 面板手动开启 `NanHang Bug Triage Patrol`（切勿修改 `user_config.json` 强制启用）。

```json
{
  "builtin": "schedule",
  "args": [
    "CRON_TZ=Asia/Shanghai 0 10,14,17 * * 1-5",
    "agentapi",
    "new-conversation",
    "--",
    "Working in c:\\Users\\15146\\Job Coding\\NanHang, read and strictly execute .agents/skills/nanhang-bug-triage/SKILL.md for the Tencent Docs bug sheet (https://docs.qq.com/sheet/DUm9IS05JY0xIUkRx?tab=BB08J2). Sync new open candidate rows to internal GitLab (caoke/nanhang-preflight-ai), run read-only 192.168.16.69 diagnostics for each triage:new issue, post sanitized structured verdict comments with label transitions, and output a concise summary table. Triage-only: NEVER modify repository source code, push git branches, open MRs, or restart server containers."
  ],
  "restart_policy": "always",
  "display_name": "NanHang Bug Triage Patrol",
  "description": "Weekdays at 10:00, 14:00, and 17:00 (Asia/Shanghai), runs read-only NanHang bug triage patrol from Tencent Docs to internal GitLab Issues with 192.168.16.69 diagnostics.",
  "agent_permissions": {
    "workspace_uris": [
      "file:///c:/Users/15146/Job%20Coding/NanHang"
    ],
    "access_grants": [
      "command(uv run python -m tools.bug_triage labels ensure)",
      "command(uv run python -m tools.bug_triage sync)",
      "command(uv run python -m tools.bug_triage diag)",
      "command(uv run python -m tools.bug_triage export-transcript)",
      "command(uv run python -m tools.bug_triage asr-transcribe)",
      "command(uv run python -m tools.bug_triage comment)",
      "command(uv run python -m tools.bug_triage list-ready)"
    ]
  }
}
```
