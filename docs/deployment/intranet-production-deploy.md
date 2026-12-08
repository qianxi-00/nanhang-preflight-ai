# 南航航前协作 AI 平台 — 内网生产环境部署与前台验收手册

本手册面向内网生产环境运维与联调人员，完整覆盖 **双容器离线部署架构（方案 B）**、**目录规划与权限配置**、**零数据丢失升级与回滚**、**前台测试控制台全功能实测步骤** 及 **多服务滚动日志排查方法**。

---

## 1. 部署架构与核心设计

采用 **双容器私有闭环架构（无 Nginx、纯 HTTP 直出、零外部数据库依赖）**：

```text
                       宿主机（内网服务器）
  ┌──────────────────────────────────────────────────────────┐
  │  对外暴露 HTTP 端口（均可在 .env 自由修改）：               │
  │    - API_PORT     (默认 18117) -> 算法统一 HTTP API       │
  │    - CONSOLE_PORT (默认 18118) -> 算法测试控制台 Web UI    │
  │                                                          │
  │  ┌────────────────────────────────────────────────────┐  │
  │  │ 容器 1：app（一体化应用容器，nanhang-preflight-ai）  │  │
  │  │   ├─ supervisor (preflight_ai.app.allinone)        │  │
  │  │   ├─ api        (SOP审查 / 会议纪要 / QA / 风险解读)│  │
  │  │   ├─ worker     (SOP 与纪要异步执行)                │  │
  │  │   ├─ qa-worker  (QA 纯关键词入库解析与问答执行)      │  │
  │  │   ├─ test-console (前台测试与历史回放控制台)         │  │
  │  │   └─ sender     (可选：配好回调地址后自动启用)     │  │
  │  └───────────────────────┬────────────────────────────┘  │
  │                          │ 仅 Docker 内部私有网互通        │
  │  ┌───────────────────────▼────────────────────────────┐  │
  │  │ 容器 2：postgres（私有内置 PG 16，不映射任何宿主端口）│  │
  │  └───────────────────────┬────────────────────────────┘  │
  │                          │ 宿主机持久化目录挂载            │
  │  ┌───────────────────────▼────────────────────────────┐  │
  │  │ 运维自主规划的宿主机目录：                            │  │
  │  │   ${DATA_DIR}/pgdata   <- PostgreSQL 数据文件       │  │
  │  │   ${DATA_DIR}/console  <- 测试台上传文件与归档标杆   │  │
  │  │   ${LOG_DIR}/          <- 6 个分模块滚动排查日志     │  │
  │  │   ${BACKUP_DIR}/       <- 自动/手动热备份 .sql.gz   │  │
  │  └────────────────────────────────────────────────────┘  │
  └──────────────────────────────────────────────────────────┘
```

### 为什么后续更新绝不会丢失数据库数据？
1. **容器与数据彻底解耦**：PostgreSQL 数据存放在宿主机真实目录 `${DATA_DIR}/pgdata`，不在容器内部可写层。
2. **升级不动数据库容器**：更新应用版本时仅替换 `app` 容器镜像（`docker compose up -d --no-deps --force-recreate app`），`postgres` 容器甚至无需重建。
3. **自动前置热备 + 幂等迁移**：升级脚本在重建 `app` 前强制执行 `pg_dump` 热备份并做 `gzip -t` 校验；`app` 启动时自动执行幂等 Schema 增量迁移，不破坏已有表和数据。
4. **私有数据库零外泄**：`postgres` 容器**未声明任何 `ports:`**，宿主机外部端口扫描不可见、不可直连。

---

## 2. 服务器前置条件与目录规划

### 2.1 基础环境要求
- **操作系统**：Linux x86_64（CentOS / Rocky / EulerOS / Kylin / Ubuntu 等均可）
- **容器运行时**：Docker `>= 20.10` 且 Docker Compose v2（`docker compose version` 可用）
- **硬件建议**：`>= 4 vCPU`、`>= 8 GB 内存`、`>= 30 GB 可用磁盘`
- **网络连通**：服务器需能访问内网 HiAgent 工作流网关 `https://test-agent.csair.com/api/proxy/api/v1`（若正式生产切换域名，修改 `.env` 的 `HIAGENT_BASE_URL` 即可）。

### 2.2 宿主机目录规划（由运维完全自主决定）
部署目录、数据目录、日志目录、备份目录均**不强行写死路径**，运维可按规范放在任意磁盘分区（例如 `/opt/nanhang-preflight-ai`、`/data/preflight` 等）。以下示例以：
- 程序与编排目录：`/opt/nanhang-preflight-ai`
- 数据持久化目录：`/data/nanhang-preflight/data`
- 排查日志目录：`/data/nanhang-preflight/logs`
- 备份存放目录：`/data/nanhang-preflight/backups`

运维预先手工建目录并赋权（**关键**：应用容器以非 root UID `10001` 运行，因此 `console` 与 `logs` 目录需对 `10001:10001` 可写；`pgdata` 由官方 PG 镜像自动初始化权限）：

```bash
# 示例路径，运维可替换为任意实际路径
export INSTALL_DIR=/opt/nanhang-preflight-ai
export DATA_DIR=/data/nanhang-preflight/data
export LOG_DIR=/data/nanhang-preflight/logs
export BACKUP_DIR=/data/nanhang-preflight/backups

mkdir -p "$INSTALL_DIR" "$DATA_DIR/pgdata" "$DATA_DIR/console" "$LOG_DIR" "$BACKUP_DIR"
chown -R 10001:10001 "$DATA_DIR/console" "$LOG_DIR"
```

---

## 3. 构建侧：制作离线交付包（开发/构建机执行）

在有 Docker 与代码仓库的构建机上运行：

```bash
# 1. 通过环境变量传入真实 HiAgent API Key（不写入 Git，不留命令行参数明文）
read -rsp "请输入 HiAgent API Key: " HIAGENT_API_KEY && echo
export HIAGENT_API_KEY

# 2. 首次全量交付打包（含应用镜像 + pgvector/pgvector:0.8.2-pg16 镜像 + 编排/配置/文档）
bash deploy/intranet/pack_offline.sh \
  --version v1.0.0 \
  --api-port 18117 \
  --console-port 18118 \
  --service-token NH-Preflight-AI-2026 \
  --hiagent-base-url https://test-agent.csair.com/api/proxy/api/v1 \
  --hiagent-user-id nanhang-preflight-ai \
  --out /tmp/preflight-release
```

产物位于 `/tmp/preflight-release/nanhang-preflight-ai-v1.0.0-offline.tar.gz`，将其通过内网安全通道拷贝到生产服务器即可。

> **后续版本升级打包**：无需再导出 PostgreSQL 镜像，加 `--app-only` 即可生成轻量应用升级包：
> ```bash
> bash deploy/intranet/pack_offline.sh --version v1.0.1 --app-only --out /tmp/preflight-release
> ```

---

## 4. 内网生产环境完整部署步骤

以下给出**标准手工步骤**与**参数化脚本快捷命令**两种方式，运维可自由选择（完全手工操作或用 `--no-mkdir` 配合自建目录）。

### 步骤 1：上传并解压离线交付包

```bash
tar -xzf nanhang-preflight-ai-v1.0.0-offline.tar.gz -C /opt/
cd /opt/nanhang-preflight-ai-v1.0.0-offline
# 可选：校验交付包完整性
sha256sum -c SHA256SUMS
```

### 步骤 2：导入离线 Docker 镜像

```bash
# 方式 A：手工导入
docker load -i images/pgvector-0.8.2-pg16.tar
docker load -i images/nanhang-preflight-ai-v1.0.0.tar

# 方式 B：脚本导入
./deploy.sh load ./images
```

确认镜像已就绪：
```bash
docker images | grep -E 'nanhang-preflight-ai|pgvector'
```

### 步骤 3：核对/微调精简 `.env` 配置

离线交付包已预置开箱即用的 `.env`（如是从源码模板部署，先 `cp .env.example .env`）。运维只需核对以下 **4 组关键项**（其余参数已固化在 `config.prod.yaml` 中无需修改）：

| 配置项 | 默认值 | 说明 |
|---|---|---|
| `CONSOLE_PORT` | `18118` | **测试控制台对外暴露 HTTP 端口**，按内网规范自由修改 |
| `API_PORT` | `18117` | **算法接口对外暴露 HTTP 端口**（业务后端调用 `/api/v1/*`），可自由修改 |
| `DATA_DIR` / `LOG_DIR` / `BACKUP_DIR` | `./data` / `./logs` / `./backups` | 改为运维第 2.2 节规划的宿主机绝对路径 |
| `SERVICE_TOKEN` / `AUTH_DISABLED` | `NH-Preflight-AI-2026` / `false` | **SOP、智能问答 QA、AI 风险解读三模块共用此统一 Token**；若内网要求彻底关闭接口鉴权，将 `AUTH_DISABLED=true` 即可 |
| `HIAGENT_BASE_URL` / `HIAGENT_API_KEY` | 图中地址与 Key | 全部大模型能力统一走 HiAgent 工作流；换正式网关时仅改这两行 |
| `SOP_RESULT_URL` / `SOP_RESULT_TOKEN` | 留空 | 可选：业务后端接收 SOP/纪要异步回调地址；**留空时自动跳过 sender 不报错**，填好后重启即可自动启用；若回调地址为内网 HTTP，需同步填写 `SOP_RESULT_ALLOW_HTTP_URLS` |
| `LOG_LEVEL` | `INFO` | 排查复杂问题时可临时改为 `DEBUG` 后重启 `app` |

> **QA 检索模式说明**：`config.prod.yaml` 已默认配置为**纯关键词检索**（`qa.embedding` 与 `qa.rerank` 均为空），无需部署或对接向量模型；未来内网具备 Embedding 模型后，补充 `QA_EMBEDDING_BASE_URL`、`QA_EMBEDDING_NAME`、`QA_EMBEDDING_API_KEY` 并执行 `qa_worker --backfill-embeddings` 即可无缝切换混合检索。

### 步骤 4：部署前预检（只读，不做改动）

```bash
./deploy.sh --no-mkdir check
```
检查输出中 `docker-compose.yaml 校验通过`、目录均显示 `[OK]` 且 `HIAGENT_API_KEY` 显示 `<已配置>`。

### 步骤 5：启动双容器并验证状态

```bash
# 方式 A：使用运维预建目录，不自动建目录
./deploy.sh --no-mkdir up

# 方式 B：完全手工 Docker Compose 启动
docker compose --env-file .env -f docker-compose.yaml up -d
```

等待约 15–30 秒后做 **4 项上线核验**：

```bash
# 1. 查看双容器均为 Up (healthy)，且 postgres 无任何 0.0.0.0:5432 端口映射
docker compose --env-file .env -f docker-compose.yaml ps

# 2. 再次确认宿主机未监听 5432 端口
ss -tlnp | grep -E '5432|18117|18118' || true

# 3. 探活算法 HTTP API 与测试控制台 HTTP 服务
curl -fsS http://127.0.0.1:${API_PORT:-18117}/healthz && echo " -> API OK"
curl -fsS http://127.0.0.1:${CONSOLE_PORT:-18118}/healthz && echo " -> CONSOLE OK"

# 4. 验证容器内访问内网 HiAgent 工作流连通性（使用统一工作流探活，不会落库）
docker compose --env-file .env -f docker-compose.yaml exec app \
  python -m preflight_ai.app.v07_worker --probe-model
```
预期第 4 步输出包含 `structured_model method=hiagent_workflow_json` 即代表 HiAgent 网关域名、网络策略与 API Key 100% 畅通！

---

## 5. 打开前台测试控制台进行全模块验收测试

浏览器访问：`http://<内网服务器IP>:<CONSOLE_PORT>`（默认 `http://<内网服务器IP>:18118`）。

> 若 `.env` 中 `CONSOLE_ACCESS_PASSWORD` 留空，页面直接免密打开；控制台已自动注入同容器的 `API 地址` 与统一 `SERVICE_TOKEN`，无需手工粘贴任何凭证。

### 5.1 验证模块一：SOP 实时审查 + 终审 + 会议纪要
1. 点击顶部导航 **「会议流程（SOP & 纪要）」**。
2. 点击 **「加载预设 / 样例转写」**（或导入一段实录转写文本/JSON），确认右侧静态 SOP 规则列表已自动加载（来自镜像内置 `docs/静态SOP.json`）。
3. 依次点击：
   - **「启动会议」** → 观察状态变为运行中，返回 `meeting_id`；
   - **「发送主会转写 / 实时审查」** → 观察实时分批审查结果与覆盖状态刷新；
   - **「主会封口 / 终审」** → 等待 `main_final` 完成；
   - **「生成会议纪要」** → 等待 `minutes_generate` 完成。
4. **验收通过标准**：
   - 13 条规则覆盖矩阵清晰展示（含原文证据片段与高亮定位，无报错）；
   - 生成的会议纪要结构完整、忠于转写事实；
   - 右上角 **「历史记录」** 抽屉中可查看到本次运行记录并支持一键回放。

### 5.2 验证模块二：智能问答（纯关键词模式）
1. 切换到顶部导航 **「智能问答（QA）」**。
2. **知识库文档上传与入库验证**：
   - 点击 **「知识文档管理 / 上传文档」**，上传 1 份真实运行手册（支持 `.pdf` / `.docx` / `.txt` / `.md`）；
   - 等待数秒后刷新文档列表，确认状态变为 **`completed`** 且显示有效切片数（Chunks > 0）。
3. **单轮问答 + 拒答验证**：
   - 在输入框提问一个手册内明确存在的问题（例如某章节操作要求），点击发送；
   - 确认 SSE 实时进度条依次流转（`标准问答匹配` → `知识文档检索` → `答案生成与核验` → `完成`），回答准确且下方展示可展开的 **参考来源（含完整分片原文与章节/页码定位）**；
   - 再追加提问一个手册中完全不存在的跨界问题（例如"国际航线驻外每日美元餐补标准"），确认模型在 **「资料未覆盖问题点」** 中如实拒答、不编造幻觉。
4. **多轮隐式追问验证**：
   - 在同一会话下继续追问指代性问题（如"那具体处置步骤是什么？"），确认系统能结合上文正确改写并命中相关章节。

### 5.3 验证模块三：AI 风险解读
1. 切换到顶部导航 **「AI 风险解读」**。
2. 从顶部预设下拉框任选 1 个场景（如"舱门双人协作""特殊旅客处置"或"恶劣天气备降"），点击 **「生成风险解读」**。
3. **验收通过标准**：
   - 约 1–3 秒内返回结果，**建议宣讲要点 <= 5 条**、语言简洁直接、**不出现"命中 XXX 规则"类生硬术语**，且引用的条款/规章与输入一致；
   - 保持输入不变**再次点击生成**，观察服务端耗时降至 **毫秒级（<10ms，命中内容指纹 LRU 缓存）**；
   - 打开 **「历史记录 → AI 风险解读」**，确认本次记录已落库并可点击回放。

### 5.4 验证业务后端 API 鉴权（`curl` 烟雾测试）
在服务器本机执行，验证 SOP / QA / Risk 三模块共用同一个统一 Token：

```bash
TOKEN="NH-Preflight-AI-2026"   # 替换为 .env 中实际 SERVICE_TOKEN
API="http://127.0.0.1:${API_PORT:-18117}"

# 1. 错误 Token 必须被拦截（401；若 AUTH_DISABLED=true 则跳过此条）
curl -s -o /dev/null -w "错Token拦截 HTTP=%{http_code}\n" \
  -H "Authorization: Bearer wrong-token" \
  -X POST "${API}/api/v1/qa/suggestions" -H "Content-Type: application/json" -d '{"query":"舱门"}'

# 2. 统一 Token 调用 QA 联想接口（应返回 200）
curl -s -o /dev/null -w "QA统一Token HTTP=%{http_code}\n" \
  -H "Authorization: Bearer ${TOKEN}" \
  -X POST "${API}/api/v1/qa/suggestions" -H "Content-Type: application/json" -d '{"query":"舱门"}'

# 3. 统一 Token 调用 SOP 任务查询（无效 ID 应返回 404 而非 401，证明鉴权通过）
curl -s -o /dev/null -w "SOP统一Token HTTP=%{http_code}\n" \
  -H "Authorization: Bearer ${TOKEN}" \
  "${API}/api/v1/sop/tasks/smoke-nonexistent-id"

# 4. 统一 Token 调用 Risk 接口（空体返回 422 INVALID_REQUEST 而非 401，证明鉴权通过）
curl -s -o /dev/null -w "Risk统一Token HTTP=%{http_code}\n" \
  -H "Authorization: Bearer ${TOKEN}" \
  -X POST "${API}/api/v1/risk/interpret" -H "Content-Type: application/json" -d '{}'
```
正常输出应为：`401` / `200` / `404` / `422`。

---

## 6. 日志体系与线上故障排查手册

### 6.1 宿主机持久化滚动日志清单
所有子服务日志均带**毫秒时间戳、线程名、模块名与自动密钥脱敏**（绝不打印 Bearer Token、HiAgent API Key 或数据库密码），自动按单文件 **20 MB × 10 份**滚动落盘在 `${LOG_DIR}`：

| 日志文件 | 对应模块 | 关键排查字段（grep 关键字） |
|---|---|---|
| `${LOG_DIR}/supervisor.log` | 一体化进程监管 | `allinone_boot`、`migration_start/done/failed`、`process_started/exited` |
| `${LOG_DIR}/api.log` | 统一 HTTP API（SOP/QA/Risk） | `api_access`、`qa_api_access`、`qa_sse_open/done/error`、`risk_api_access`、`risk_interpret`、`hiagent_run`、`*_auth_rejected`、`*_validation_error` |
| `${LOG_DIR}/worker.log` | SOP 审查与会议纪要 Worker | `task_start`、`task_done`、`task_failure`、`hiagent_run`（含 `capability`/`run`/`cost_token`/`elapsed_ms`） |
| `${LOG_DIR}/qa-worker.log` | QA 文档入库与问答 Worker | `qa_index_start/done/fetch_failed`、`qa_turn_start/done/failed`、`hiagent_run` |
| `${LOG_DIR}/sender.log` | SOP/纪要结果回调投递 | `delivery_confirmed`、`delivery_pending`、`delivery_quarantined`、`delivery_backlog` |
| `${LOG_DIR}/console.log` | 测试控制台 BFF | `console_boot`、代理与鉴权告警 |

### 6.2 常用排障命令
```bash
# 实时追踪指定模块日志
./deploy.sh logs api
./deploy.sh logs worker
./deploy.sh logs qa-worker

# 按一次请求的 request_id 或 meeting_id / session_id 跨全模块串联定位
grep -rn "req-xxxxxxxx" "${LOG_DIR}/"
grep -rn "meeting-001" "${LOG_DIR}/"

# 排查所有告警与异常（含 HiAgent 超时/限流/解析错误）
grep -rnE "WARNING|ERROR" "${LOG_DIR}/" | tail -n 50

# 临时开启 DEBUG 级别日志（无需换镜像）
sed -i 's/^LOG_LEVEL=.*/LOG_LEVEL=DEBUG/' .env
./deploy.sh restart
```

### 6.3 常见故障速查
1. **`app` 启动失败提示 `PermissionError: /var/log/preflight-ai/...` 或控制台无法上传文件**：
   - 原因：宿主机 `${LOG_DIR}` 或 `${DATA_DIR}/console` 未赋权给 UID `10001`。
   - 解决：`chown -R 10001:10001 "${DATA_DIR}/console" "${LOG_DIR}"` 后重启 `app`。
2. **模型调用失败 / `hiagent_run code=MODEL_UNAVAILABLE` 或 `MODEL_TIMEOUT`**：
   - 检查 `grep hiagent_run "${LOG_DIR}/"*.log | tail -n 20` 中的 `http=` 与 `status=`；
   - 执行 `docker compose --env-file .env -f docker-compose.yaml exec app python -m preflight_ai.app.v07_worker --probe-model` 验证内网到 HiAgent 网关的连通性与 API Key 有效性。
3. **接口返回 `401 UNAUTHORIZED / UNAUTHENTICATED`**：
   - 检查业务后端请求头是否为 `Authorization: Bearer <SERVICE_TOKEN>`（与 `.env` 中一致）；或排查 `${LOG_DIR}/api.log` 中的 `*_auth_rejected`。
4. **测试控制台打开正常但业务回调未推送**：
   - 核查 `${LOG_DIR}/supervisor.log` 是否记录 `sender_skipped reason=SOP_RESULT_URL_not_configured`，如需启用回调请在 `.env` 补填 `SOP_RESULT_URL`、`SOP_RESULT_TOKEN`（如为 HTTP 回调同步填 `SOP_RESULT_ALLOW_HTTP_URLS`）后执行 `./deploy.sh restart`。

---

## 7. 零数据丢失升级、日常备份与回滚

### 7.1 无损升级新版本（推荐用脚本，自动先热备再换 `app`）
```bash
# 仅替换 app 容器，postgres 保持运行、宿主机 pgdata 纹丝不动
./deploy.sh upgrade ./nanhang-preflight-ai-v1.0.1.tar v1.0.1
```

纯手工等价步骤：
```bash
# 1. 热备 PG
./deploy.sh backup
# 2. 导入新应用镜像
docker load -i ./nanhang-preflight-ai-v1.0.1.tar
# 3. 修改 .env 中 APP_VERSION=v1.0.1 后仅重建 app 容器
docker compose --env-file .env -f docker-compose.yaml up -d --no-deps --force-recreate app
```

### 7.2 定时备份建议（crontab 示例）
```bash
# 每天凌晨 03:00 自动热备份内置 PostgreSQL 并保留最近 14 天
0 3 * * * /opt/nanhang-preflight-ai-v1.0.0-offline/deploy.sh backup >> /var/log/preflight-backup.log 2>&1
30 3 * * * find /data/nanhang-preflight/backups -name 'pg-*.sql.gz' -mtime +14 -delete
```

### 7.3 版本回滚
- **仅回滚应用代码（绝大多数情况）**：把 `.env` 中的 `APP_VERSION` 改回旧版本号后执行：
  ```bash
  docker compose --env-file .env -f docker-compose.yaml up -d --no-deps --force-recreate app
  ```
- **需要连同数据库一并回滚到升级前快照**：
  ```bash
  ./deploy.sh restore /data/nanhang-preflight/backups/pg-preflight-YYYYMMDD-HHMMSS.sql.gz
  ```
