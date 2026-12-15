# 南航航前协作 AI 平台 — 内网生产部署与运维手册

## 1. 部署架构说明（纯外接 OceanBase / MySQL 8.0 单应用容器）

内网生产离线交付包采用 **纯外接数据库 + 单一体化应用容器（`nanhang-preflight-ai`）** 的轻量化离线部署架构（无 Nginx，直接暴露 HTTP；不再内嵌数据库容器或第三方数据库镜像）：

| 组件 | 部署位置 | 说明 |
|---|---|---|
| **应用容器（`app`）** | 本交付包唯一容器镜像 `nanhang-preflight-ai` | 内置 API（`8443`）、SOP/纪要 Worker、QA Worker、Sender 与测试控制台（`18118`），启动前自动探测外接数据库连通性并幂等建表 |
| **关系数据库** | 内网既有 **OceanBase（OBProxy 2881 MySQL 兼容协议）** 或 **外部 MySQL 8.0（3306）** | 由内网 DBA 统一建库、高可用与快照备份；平台以 `DATABASE_URL` 连接，零外部向量库依赖 |

### 1.1 核心特性与兼容性承诺

- **轻量化单镜像交付**：离线交付包（`pack_offline.sh`）仅包含应用镜像 `images/nanhang-preflight-ai-<version>.tar` 与编排/脚本/手册，不携带任何数据库镜像，体积更小、交付更安全。
- **开箱目录与分卷双形态**：打包脚本支持 `--no-split`（或 `--dir-only`）直接输出未压缩、未分片的开箱即用部署目录；默认输出 `<=95 MiB` 分卷压缩包以适配单文件 `100 MiB` 传输限制。
- **原有 HiAgent 与统一凭证零改动**：严格保留既有默认 `HIAGENT_BASE_URL=https://test-agent.csair.com/api/proxy/api/v1`、`HIAGENT_USER_ID=nanhang-preflight-ai` 与三模块统一令牌 `SERVICE_TOKEN=NH-Preflight-AI-2026`；升级命令绝不覆盖现网 `.env`。
- **知识库切片为 600 字**：默认单切片上限 `QA_CHUNK_MAX_CHARS=600`、滑窗重叠 `QA_CHUNK_OVERLAP_CHARS=80`（测试控制台动态读取并展示该阈值）。
- **默认关闭 Embedding 与 Rerank**：内网包模板中所有 `QA_EMBEDDING_*` / `QA_RERANK_*` 默认保持注释关闭，零外部向量库依赖，走 OceanBase / MySQL 原生倒排索引（BM25），后续可零代码热启用。
- **无损升级**：后续版本升级只替换 `app` 容器，永不触碰外部数据库与宿主机 `${DATA_DIR}/console`，零数据丢失。

---

## 2. 环境要求与前置准备

### 2.1 服务器要求
- Linux x86_64，已安装 Docker（`>= 20.10`）与 Docker Compose v2（`docker compose version` 可用）。
- 建议配置：`>= 4 vCPU`、`>= 8 GB 内存`、`>= 20 GB` 可用磁盘。
- 网络要求：服务器可访问内网 HiAgent 工作流网关，以及目标 **OceanBase OBProxy（默认 `2881`）** 或 **外部 MySQL 8.0（默认 `3306`）** 端口。

### 2.2 宿主机目录规划（由运维自行决定路径）
所有数据与日志路径均在 `.env` 中配置，不强制写死系统目录。以下以 `/data/nanhang-preflight` 为例，请替换为实际规划路径：

```bash
# 仅需创建应用数据（console）与滚动日志（logs）目录，无需本地数据库目录
mkdir -p /data/nanhang-preflight/data/console \
         /data/nanhang-preflight/logs

# app 容器以非 root 用户（UID 10001）运行，需给 console 和 logs 赋权
chown -R 10001:10001 /data/nanhang-preflight/data/console /data/nanhang-preflight/logs
```

### 2.3 前置：外接 OceanBase / MySQL 8.0 建库与授权 SQL

首次部署前，需由 DBA 在目标 **OceanBase（MySQL 兼容租户）** 或 **外部 MySQL 8.0** 上预先建库并授予最小权限（字符集须为 `utf8mb4`，无需 `SUPER` 权限，应用启动时自动幂等建表）：

```sql
-- 1. 建库（utf8mb4）
CREATE DATABASE IF NOT EXISTS preflight
  DEFAULT CHARACTER SET utf8mb4
  DEFAULT COLLATE utf8mb4_unicode_ci;

-- 2. 创建业务账号并授予单库权限（请将网段 '%' 与强密码替换为实际内网规范）
CREATE USER IF NOT EXISTS 'preflight'@'%' IDENTIFIED BY 'YOUR_STRONG_PASSWORD';
GRANT SELECT, INSERT, UPDATE, DELETE, CREATE, ALTER, INDEX, DROP, REFERENCES
  ON preflight.* TO 'preflight'@'%';
FLUSH PRIVILEGES;
```

> **数据库参数建议**：`max_allowed_packet >= 64M`（`67108864`），`max_connections >= 300`，以支持大型手册切片与高并发会议转写入库（若 OceanBase 租户默认 `max_allowed_packet` 为 `16M`，建议在入库超长文档前由 DBA 适当调大）。

#### OceanBase 连接串特殊字符转义（必读）
OceanBase 经 OBProxy（默认端口 `2881`）接入时，用户名可能包含租户与集群标识（格式 `user@tenant#cluster`），写入 SQLAlchemy `DATABASE_URL` 时**必须进行 URL 编码**：
- 用户名中的 `@` → **`%40`**
- 用户名中的 `#` → **`%23`**
- 密码中若含 `@`、`#`、`:`、`/`、`%`、`$` 等特殊字符，同样必须先做 URL 编码（如 `$` → **`%24`**），并在 `.env` 中用**单引号**包裹该值（如 `DATABASE_URL='...'`），防止 `deploy.sh` 加载 `.env` 时误触发 Shell 变量展开；注意密钥或密码本身请避免包含单引号 `'`（Docker Compose `.env` 解析器不支持单引号内拼接转义）。

连接串对照示例：
```ini
# OceanBase（OBProxy 2881，带租户与集群标识）：
DATABASE_URL='mysql+pymysql://user%40tenant%23cluster:YOUR_PASSWORD@10.x.x.x:2881/preflight?charset=utf8mb4'

# OceanBase（OBProxy 2881，默认租户直连用户名）：
DATABASE_URL='mysql+pymysql://preflight:YOUR_PASSWORD@10.x.x.x:2881/preflight?charset=utf8mb4'

# 标准外接 MySQL 8.0（常见端口 3306）：
DATABASE_URL='mysql+pymysql://preflight:YOUR_PASSWORD@10.x.x.x:3306/preflight?charset=utf8mb4'
```

---

## 3. `.env` 与 `config.prod.yaml` 参数说明与优先级

### 3.1 配置优先级（从高到低）

| 优先级 | 来源 | 职责范围 | 变更生效方式 |
|---|---|---|---|
| **1（最高）** | `.env`（经 `docker-compose.yaml` 透传到容器环境变量） | 密钥、外接数据库连接串、端口、宿主机目录、按需覆写参数 | `bash deploy.sh --no-mkdir restart` |
| **2** | `config.prod.yaml`（只读挂载到 `/run/config/config.yaml`） | 非敏感算法参数（并发度、分组大小、思考开关、切片策略、超时等） | `bash deploy.sh --no-mkdir restart` |
| **3（兜底）** | 代码内置默认值 | 上述两层均未设置或环境变量留空（`${VAR:-}`）时的安全默认值 | — |

### 3.2 `.env` 核心参数速查

交付包内已附带带完整注释的 `.env`（若从模板初始化，执行 `cp .env.example .env && chmod 600 .env`）。**全新部署重点填写 `DATABASE_URL`、`HIAGENT_API_KEY`、端口与宿主机目录**，其余项均已配好默认值：

| 参数名 | 默认值 | 是否需修改 | 说明 |
|---|---|---|---|
| `DATABASE_URL` | 示例占位 | **首次必填** | 外接 OceanBase（OBProxy `2881`）或 MySQL 8.0（`3306`）连接串（`mysql+pymysql://...?charset=utf8mb4`）；须转义 `@`→`%40`、`#`→`%23`、`$`→`%24` 并用单引号包裹 |
| `CONSOLE_PORT` | `18118` | 按需修改 | **测试控制台**对外 HTTP 端口 |
| `API_PORT` | `18117` | 按需修改 | **算法接口**对外 HTTP 端口（供业务后端调用 `/api/v1/*`） |
| `CONSOLE_ENABLED` | `true` | 按需修改 | 是否启用测试控制台；上线验收完成后如需关闭可改 `false` 并 `restart` |
| `CONSOLE_ACCESS_PASSWORD` | 留空 | 可选 | 测试控制台登录密码；留空则内网直接打开免密 |
| `DATA_DIR` | `./data` | 建议改绝对路径 | 宿主机应用数据根目录（仅含 `console`，不含本地数据库目录） |
| `LOG_DIR` | `./logs` | 建议改绝对路径 | 宿主机滚动日志目录（UID 10001 可写） |
| `AUTH_DISABLED` | `false` | 一般不改 | 是否关闭接口鉴权；设为 `true` 时三模块均无需传 Token |
| `SERVICE_TOKEN` | `NH-Preflight-AI-2026` | 一般不改 | **统一接口 Token**（SOP、智能问答、AI 风险解读三模块共用同一个，`Authorization: Bearer <值>`） |
| `HIAGENT_BASE_URL` | `https://test-agent.csair.com/api/proxy/api/v1` | 一般不改 | HiAgent 工作流网关地址（保持既有默认不变） |
| `HIAGENT_API_KEY` | 见交付包 | 首次核对 | HiAgent 工作流访问密钥；也支持按能力单独设 `HIAGENT_{SOP_REVIEW,SOP_FINAL_REVIEW,MINUTES_ROUTE,MINUTES_COMPOSE,QA,RISK_INTERPRETATION}_API_KEY` |
| `HIAGENT_USER_ID` | `nanhang-preflight-ai` | 一般不改 | HiAgent 调用方标识（保持既有默认不变） |
| `HIAGENT_CA_FILE` | 留空 | 自签 HTTPS 填 | HiAgent 自签证书 CA 容器内路径（如 `/var/lib/test-console/certs/ca.pem`） |
| `HIAGENT_TRANSPORT_MODE` / `HIAGENT_PREFER_SYNC_CAPABILITIES` | `async` / 3 项同步优先 | 一般不改 | 传输模式与同步优先能力（`docker-compose.yaml` 已带默认值，如需调整请在 `.env` 中覆盖而非仅改 `config.prod.yaml`；默认 `risk_interpretation`/`minutes_route`/`qa`，覆写列表须使用 JSON 数组格式如 `'["risk_interpretation","qa"]'`，切勿写空串） |
| `QA_CHUNK_MAX_CHARS` / `QA_CHUNK_OVERLAP_CHARS` | `600` / `80` | 一般不改 | 知识库文档单切片最大字符数与重叠字符数（测试控制台动态同步该阈值） |
| `APP_IMAGE` / `APP_VERSION` | `nanhang-preflight-ai` / `v2.0.0` | 升级时改 | 应用镜像名与版本号 |
| `APP_MEM_LIMIT` / `APP_PIDS_LIMIT` | `4g` / `512` | 可选 | 应用容器内存与进程数上限（容器默认同时启用 `no-new-privileges:true`） |
| `LOG_LEVEL` | `INFO` | 排障时改 | 日志级别；排查问题可临时改 `DEBUG` 并 `restart` |
| `SOP_RESULT_URL` / `SOP_RESULT_TOKEN` / `SOP_RESULT_ALLOW_HTTP_URLS` | 留空 | 对接回调时填 | 业务后端接收 SOP/纪要异步推送回调地址、独立 Token 与 HTTP 放行白名单 |
| `QA_EMBEDDING_*` / `QA_RERANK_*` | **默认注释关闭** | 进阶按需启用 | 详见第 9.1 节，内网交付默认关闭，严禁向模板写入真实 API Key |

---

## 4. 全新一键部署与启动验收

### 4.1 准备交付包并启动单应用容器

> **交付包形态说明**：
> - 若收到的是 **未压缩开箱目录**（`pack_offline.sh --no-split` 产物，如 `nanhang-preflight-ai-v2.0.0-offline/`），直接拷贝到目标目录（如 `/opt/nanhang-preflight-ai`）进入执行即可；
> - 若收到的是 **`<=95 MiB` 分卷压缩包**（`*.tar.gz.part*`），先合并并解压：
>   ```bash
>   cat nanhang-preflight-ai-v2.0.0-offline.tar.gz.part* > nanhang-preflight-ai-v2.0.0-offline.tar.gz
>   sha256sum -c nanhang-preflight-ai-v2.0.0-offline.tar.gz.parts.SHA256SUMS
>   tar -xzf nanhang-preflight-ai-v2.0.0-offline.tar.gz -C /opt/
>   ```

确认 DBA 已执行第 2.3 节建库授权 SQL 后，进入部署目录执行：

```bash
cd /opt/nanhang-preflight-ai-v2.0.0-offline

# 1. 校验离线交付文件完整性
sha256sum -c SHA256SUMS.txt

# 2. 编辑 .env（必填外接 OceanBase/MySQL 的 DATABASE_URL 与 HIAGENT_API_KEY，核对端口与目录）
vi .env
chmod 600 .env

# 3. 按 .env 规划创建宿主机目录并赋权（仅需 console 与 logs）
#    若直接使用默认相对路径 ./data ./logs：
mkdir -p data/console logs
chown -R 10001:10001 data/console logs

# 4. 只读环境与编排预检（自动脱敏展示 DATABASE_URL 与密钥长度）
bash deploy.sh --no-mkdir check

# 5. 导入离线应用镜像（仅含 nanhang-preflight-ai-<version>.tar）
bash deploy.sh --no-mkdir load ./images

# 6. 启动应用容器（自动连通外接 OceanBase/MySQL、幂等建表并等待健康检查）
bash deploy.sh --no-mkdir up
```

### 4.2 启动验收探活与测试台验证

```bash
# 1. 查看容器状态、资源占用与 /healthz
bash deploy.sh status

# 2. 核对算法接口与测试控制台 HTTP 探活
curl -fsS http://127.0.0.1:${API_PORT:-18117}/healthz && echo " -> API OK"
curl -fsS http://127.0.0.1:${CONSOLE_PORT:-18118}/healthz && echo " -> CONSOLE OK"

# 3. 验证容器内可连通 HiAgent 网关（预期输出 hiagent_workflow_json）
docker compose --env-file .env -f docker-compose.yaml exec app \
  python -m preflight_ai.app.v07_worker --probe-model
```

随后在浏览器打开 `http://<服务器IP>:<CONSOLE_PORT>`（默认 `18118`），快速点测三模块：
1. **会议流程（SOP & 纪要）**：加载内置预设 → 启动会议 → 主会推流 → 主会末检 → 生成会议纪要，核对覆盖率、耗时与历史回放。
2. **智能问答（溯源 & 知识库）**：上传 1 份测试手册等待状态变为 `completed`，核对「知识文档库 / 切片浏览器」最大字数阈值显示为 **`≤600` / `超600`**，再提问验证 SSE 流式回答与原文引用。
3. **AI 风险解读**：任选预设点击发送，核对 1–3 秒同步返回摘要、宣讲要点与手册依据。

---

## 5. 旧版本平滑升级与迁移指南

### 5.1 既有外接库部署无损平滑升级

> **铁律**：升级包（无论 `--app-only` 还是首次交付包）绝不可覆盖线上原有 `.env`！请始终保留现网 `.env` 中已验证通过的 `DATABASE_URL`、`HIAGENT_BASE_URL`、`HIAGENT_API_KEY`、`HIAGENT_USER_ID`、`SERVICE_TOKEN`、`DATA_DIR` 等配置。

```bash
# 1. 升级前先确认内网 OceanBase / MySQL DBA 已完成目标库快照备份

# 2. 将新版本交付包放至临时目录（例如 /tmp/nanhang-preflight-ai-v2.0.0-upgrade-offline；如为分卷包先合并解压）
ls -lh /tmp/nanhang-preflight-ai-v2.0.0-upgrade-offline

# 3. 进入既有线上部署目录，先手动拷贝一份现网 .env 备份留底
cd /opt/nanhang-preflight-ai-现有部署目录
cp -p .env ".env.bak.$(date +%Y%m%d-%H%M%S)"

# 4. 同步新版 deploy.sh 到当前目录
cp -p deploy.sh "deploy.sh.bak.$(date +%Y%m%d-%H%M%S)"
cp /tmp/nanhang-preflight-ai-v2.0.0-upgrade-offline/deploy.sh deploy.sh
chmod 0755 deploy.sh

# 5. 执行一步无损升级（加 --sync-config 自动备份并同步新版 docker-compose.yaml 与 config.prod.yaml，严格不碰 .env）：
bash deploy.sh --no-mkdir upgrade --sync-config /tmp/nanhang-preflight-ai-v2.0.0-upgrade-offline v2.0.0
```

> **升级失败自动回滚**：`deploy.sh upgrade` 在写入新 `APP_VERSION` 前会自动记录当前版本（`PREV_VERSION`）。若新版本容器启动失败或在健康检查超时内未能达到 `healthy`，脚本会自动将 `.env` 恢复为 `PREV_VERSION` 并重新拉起旧版本 `app` 容器，同时输出明确的回滚成功/失败状态（并返回非零退出码以便运维感知升级未生效）。
>
> **配置解析安全与目录保护**：`deploy.sh` 通过只读 `awk` 解析器读取 `.env` 中所需键（与 Docker Compose `--env-file` 语义一致，不以 Shell 执行 `.env`）；执行 `mkdir` / `chown -R` 前会拒绝 `/`、`/var`、`/var/log`、`/etc`、`/usr`、`/root`、空路径与含 `..` 的非法路径。

> **从旧版内嵌数据库环境升级提示**：若既有环境此前在 `.env` 中指向旧版内置容器 `@mysql:3306`，请先在 `.env` 中将 `DATABASE_URL` 切换为外接 OceanBase / MySQL 8.0 连接串，再执行上述升级；如需清理旧版孤立容器，执行 `bash deploy.sh --no-mkdir up`（附带 `--remove-orphans`，绝不删除任何宿主机数据目录）。

升级完成后必做核对：
1. **知识库 600 字切片重切建议**：若从早期 `1000` 字切片版本升级，存量历史切片仍可正常检索问答，无需停机；为获得更精准的条款定位与召回质量，建议在业务低峰将存量重要手册通过业务端或测试台重新推送新版本（`update`）触发按 600 字重切。
2. **验证 `.env` 原有 HiAgent 与数据库配置完好**：执行 `bash deploy.sh --no-mkdir check` 与 `bash deploy.sh status`。

### 5.2 `v1.0.x (PostgreSQL)` → 外接 OceanBase / MySQL 8.0 迁移与回滚

`v1.0.x` 使用旧版 PostgreSQL + pgvector，现已全面切换为外接 OceanBase / MySQL 8.0（零外部向量库依赖）。迁移步骤如下：

```bash
# 步骤 1：对旧版 PostgreSQL 做最终备份留档（请替换容器名、库名、用户名）
OLD_PG_CID="$(docker ps -q --filter 'name=postgres' | head -n 1)"
mkdir -p /data/nanhang-preflight/backups
docker exec "$OLD_PG_CID" pg_dump -U preflight -Fc preflight > "/data/nanhang-preflight/backups/legacy-pg-$(date +%Y%m%d-%H%M%S).dump"
ls -lh /data/nanhang-preflight/backups/legacy-pg-*.dump

# 步骤 2：停止旧版 v1.0.x 栈（严禁加 -v，完整保留旧 PG 数据卷与 console 历史标杆目录）
cd /opt/旧v1.0.x部署目录
docker compose down

# 步骤 3：部署新版到新目录，并迁移原 .env 中的业务/HiAgent 参数
#         - 保留原有 HIAGENT_BASE_URL / HIAGENT_API_KEY / HIAGENT_USER_ID / SERVICE_TOKEN / API_PORT / CONSOLE_PORT
#         - DATA_DIR 指向原数据根目录（直接复用原 ${DATA_DIR}/console 中的标杆历史 JSON 与上传文件！）
#         - DATABASE_URL 填写 DBA 已准备好的外接 OceanBase（2881）或 MySQL 8.0（3306）连接串
cd /opt/nanhang-preflight-ai-v2.0.0-offline
vi .env
chmod 600 .env

# 步骤 4：校验权限并启动应用容器（自动执行幂等建表与空 FAQ 引导）
chown -R 10001:10001 /data/nanhang-preflight/data/console /data/nanhang-preflight/logs
bash deploy.sh --no-mkdir check
bash deploy.sh --no-mkdir load ./images
bash deploy.sh --no-mkdir up

# 步骤 5：重新推送业务知识文档与 FAQ（按 600 字切片建立 OceanBase / MySQL 原生倒排索引）
#         通过业务系统或测试台 http://<IP>:18118 重新同步手册与 FAQ，并执行第 4.2 节验收点测。
```

**应急回滚方案（未清理旧 PG 数据前随时可回滚）**：
```bash
cd /opt/nanhang-preflight-ai-v2.0.0-offline && bash deploy.sh down
cd /opt/旧v1.0.x部署目录 && docker compose up -d
```

### 5.3 从 `v2.0.2` 旧表升级至 `v2.1.0` 规范表（`icc_ai_*`）与 21 张标准表清单

自 `v2.1.0` 起，算法侧全部 **21 张数据库表**已完成数据库规范全面整改，满足与 Java 业务后端共享同一 OceanBase / MySQL 8.0 库时的 DBA 纳管要求（对外 REST / SSE / Webhook 接口契约保持 100% 兼容）：

- **统一表前缀**：全部采用 `icc_ai_<模块>_<实体>`（全小写下划线），与业务后端现有 `icc_*` 表零冲突且按字母序完整聚拢。
- **单列 `BIGINT` 代理主键**：全部 21 张表均新增单列 `BIGINT AUTO_INCREMENT PRIMARY KEY`（命名 `<业务名>_id`，无裸 `id` 主键，无 `VARCHAR` 类型的 `id` 列）。
- **7 个通用审计字段**：全部 21 张表统一包含 `creator_staff_num`、`creator_staff_name`、`create_time`、`update_staff_num`、`update_staff_name`、`update_time`、`deleted`（时间字段统一为 `DATETIME`，**0 个 `TIMESTAMP` 列**；算法服务操作人默认 `'system'` / `'算法服务'`）。
- **完整中文注释与标准索引**：全部 21 张表及全部列均含中文 `COMMENT`；唯一约束统一命名为 `UK_AI_*`，普通索引统一命名为 `IDX_AI_*`；**物理外键数 = `0`**。

#### 5.3.1 21 张标准化算法表清单（`icc_ai_*`）

| # | 模块 | 旧表名（v2.0.2） | 新表名（v2.1.0） | 中文表注释 | `BIGINT` 主键 | 唯一约束（`UK_AI_*`）与普通索引（`IDX_AI_*`） |
|---|---|---|---|---|---|---|
| 1 | SOP/纪要 | `sop_v07_meetings` | `icc_ai_sop_meeting` | 算法SOP协作会议主表 | `sop_meeting_id` | `UK_AI_SOP_MTG_CODE` |
| 2 | SOP/纪要 | `sop_v07_segments` | `icc_ai_sop_segment` | 算法SOP会议转写分句表 | `sop_segment_id` | `UK_AI_SOP_SEG_ADDR`、`UK_AI_SOP_SEG_UID` |
| 3 | SOP/纪要 | `sop_v07_batches` | `icc_ai_sop_batch` | 算法SOP转写批次幂等表 | `sop_batch_id` | `UK_AI_SOP_BATCH_KEY` |
| 4 | SOP/纪要 | `sop_v07_tasks` | `icc_ai_sop_task` | 算法SOP审查与纪要任务表 | `sop_task_id` | `UK_AI_SOP_TASK_CODE`、`UK_AI_SOP_TASK_POS`、`IDX_AI_SOP_TASK_READY`、`IDX_AI_SOP_TASK_LEASE`、`IDX_AI_SOP_TASK_HEAD` |
| 5 | SOP/纪要 | `sop_v07_artifacts` | `icc_ai_sop_artifact` | 算法SOP任务中间产物缓存表 | `sop_artifact_id` | `UK_AI_SOP_ART_KEY` |
| 6 | SOP/纪要 | `sop_v07_attempts` | `icc_ai_sop_attempt` | 算法SOP任务执行租约尝试表 | `sop_attempt_id` | `UK_AI_SOP_ATT_LEASE`、`IDX_AI_SOP_ATT_TASK` |
| 7 | SOP/纪要 | `sop_v08_outbox` | `icc_ai_sop_outbox` | 算法SOP与纪要结果回调发件箱表 | `sop_outbox_id` | `UK_AI_SOP_OB_CODE`、`UK_AI_SOP_OB_TASK`、`UK_AI_SOP_OB_SEQ`、`IDX_AI_SOP_OB_READY`、`IDX_AI_SOP_OB_UNCONF` |
| 8 | 智能问答 | `qa_index_documents` | `icc_ai_qa_document` | 算法问答知识文档主表 | `qa_doc_id` | `UK_AI_QA_DOC_UID` |
| 9 | 智能问答 | `qa_index_versions` | `icc_ai_qa_version` | 算法问答知识文档版本表 | `qa_version_id` | `UK_AI_QA_VER_KEY`、`IDX_AI_QA_VER_QUEUE` |
| 10 | 智能问答 | `qa_index_chunks` | `icc_ai_qa_chunk` | 算法问答知识文档切片表 | `qa_chunk_id` | `UK_AI_QA_CHK_KEY` |
| 11 | 智能问答 | `qa_index_postings` | `icc_ai_qa_posting` | 算法问答关键词倒排索引表 | `qa_posting_id` | `UK_AI_QA_POST_KEY`、`IDX_AI_QA_POST_DOC_VER` |
| 12 | 智能问答 | `qa_index_outbox` | `icc_ai_qa_outbox` | 算法问答文档状态回调发件箱表 | `qa_outbox_id` | `UK_AI_QA_OB_KEY`、`IDX_AI_QA_OB_PEND` |
| 13 | 智能问答 | `qa_faq_snapshots` | `icc_ai_qa_faq_snapshot` | 算法问答标准问答快照表 | `qa_faq_snap_id` | `UK_AI_QA_FAQ_ETAG` |
| 14 | 智能问答 | `qa_faq_head` | `icc_ai_qa_faq_head` | 算法问答标准问答生效头指针表 | `qa_faq_head_id` | `UK_AI_QA_FAQ_SLOT` |
| 15 | 智能问答 | `qa_faq_current` | `icc_ai_qa_faq_current` | 算法问答标准问答当前生效表 | `qa_faq_item_id` | `UK_AI_QA_FAQ_UID` |
| 16 | 智能问答 | `qa_sessions` | `icc_ai_qa_session` | 算法智能问答会话主表 | `qa_session_id` | `UK_AI_QA_SES_CODE` |
| 17 | 智能问答 | `qa_index_snapshots` | `icc_ai_qa_index_snapshot` | 算法问答轮次冻结文档范围快照表 | `qa_idx_snap_id` | `UK_AI_QA_ISNAP_UID` |
| 18 | 智能问答 | `qa_turns` | `icc_ai_qa_turn` | 算法智能问答轮次记录表 | `qa_turn_id` | `UK_AI_QA_TURN_KEY`、`IDX_AI_QA_TURN_POS`、`IDX_AI_QA_TURN_QUEUE`、`IDX_AI_QA_TURN_TIME` |
| 19 | 智能问答 | `qa_sync_heads` | `icc_ai_qa_sync_head` | 算法问答知识同步版本头表 | `qa_sync_head_id` | `UK_AI_QA_SHEAD_KEY` |
| 20 | 智能问答 | `qa_sync_receipts` | `icc_ai_qa_sync_receipt` | 算法问答知识同步幂等回执表 | `qa_sync_receipt_id` | `UK_AI_QA_SRCPT_KEY` |
| 21 | 风险解读 | `risk_interpretation_runs` | `icc_ai_risk_run` | 算法AI风险解读留痕表 | `risk_run_id` | `UK_AI_RISK_RUN_UID`、`IDX_AI_RISK_REQ`、`IDX_AI_RISK_RULE_TIME`、`IDX_AI_RISK_TIME` |

> **7 个通用审计字段标准定义（全 21 张表统一包含）**：`creator_staff_num VARCHAR(50) NOT NULL DEFAULT 'system'`、`creator_staff_name VARCHAR(50) NOT NULL DEFAULT '算法服务'`、`create_time DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP`、`update_staff_num VARCHAR(50) NOT NULL DEFAULT 'system'`、`update_staff_name VARCHAR(50) NOT NULL DEFAULT '算法服务'`、`update_time DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP`、`deleted TINYINT(1) NOT NULL DEFAULT 0`（`0未删除/1已删除`）。

#### 5.3.2 内网生产库（`ccpwicc`，无需迁移旧数据）清表重建流程

内网生产库如无需保留 `v2.0.2` 联调期旧数据，可直接按以下 4 步清理旧表并由 `v2.1.0` 全自动建齐 21 张 `icc_ai_*` 规范表（全程绝不触碰 Java 业务后端任何 `icc_*` 表）：

```bash
# 步骤 1：停止旧版 v2.0.2 算法容器（绝不加 -v，保留宿主机 .env 与 ${DATA_DIR}/console）
cd /opt/nanhang-preflight-ai-现有部署目录
bash deploy.sh --no-mkdir down

# 步骤 2：在目标 OceanBase / MySQL 库（如 ccpwicc）执行旧表清理脚本
#         脚本位置：离线交付包内 sql/drop_legacy_21_tables.sql（源码仓库 deploy/intranet/sql/drop_legacy_21_tables.sql）
#         1) 先执行第 1 步只读 SELECT，确认仅命中 21 张无前缀旧算法表（不涉及任何 icc_* 业务表）；
#         2) 执行第 2 步按外键子表->父表严格排序的 21 条 DROP TABLE IF EXISTS；
#         3) 执行第 3.1 步复核 SELECT，确认旧表残留为 0 行。

# 步骤 3：按第 5.1 节同步并启动 v2.1.0 应用容器（保留原 .env，容器启动自动幂等建齐 21 张 icc_ai_* 表）
bash deploy.sh --no-mkdir upgrade --sync-config /tmp/nanhang-preflight-ai-v2.1.0-offline v2.1.0

# 步骤 4：执行 drop_legacy_21_tables.sql 第 3.2 步核验 SQL（预期 COUNT(*) = 21），并按第 4.2 节探活验收
bash deploy.sh status
```

核验新版 21 张规范表的参考 SQL（亦已包含在离线包 `sql/drop_legacy_21_tables.sql` / 源码仓库 `deploy/intranet/sql/drop_legacy_21_tables.sql` 第 3.2 步）：
```sql
SELECT COUNT(*) AS icc_ai_table_count
FROM information_schema.tables
WHERE table_schema = DATABASE()
  AND table_name LIKE 'icc_ai_%';
-- 预期返回：21
```

> **提示**：清理重建完成后，请通过业务后端或测试控制台重新同步知识手册与 FAQ，使知识库按 600 字切片重新入库。

#### 5.3.3 开发 / 测试环境（需保留既有数据）无损迁移流程

若目标库（如开发库或测试库）已录入大量知识手册、FAQ、历史会话或标杆数据需要保留，**切勿先删旧表**，请严格按“停服 -> 迁移与对账 -> 二选一清理旧表”顺序执行（内置工具 `tools.migrate_tables_to_icc_ai` 已打包进 `v2.1.0` 应用镜像）：

```bash
# 步骤 1：先由 DBA 完成目标库快照备份，并停止旧版算法容器防止迁移期间写入
bash deploy.sh --no-mkdir down

# 步骤 2：保持停服状态，在 v2.1.0 环境中预演、执行幂等迁移并核对 21/21 行数完全一致（默认不删旧表）
# （容器部署目录可直接执行：
#   docker compose --env-file .env -f docker-compose.yaml run --rm --no-deps --entrypoint python app -m tools.migrate_tables_to_icc_ai ...）
python -m tools.migrate_tables_to_icc_ai --dry-run
python -m tools.migrate_tables_to_icc_ai
python -m tools.migrate_tables_to_icc_ai --verify-only

# 步骤 3（方式 A — 停服状态下删旧表后再启服，推荐）：
#   确认上方 --verify-only 返回 all_matched=true 后，趁库无新写入立即清理旧 21 张表，再启动 v2.1.0：
python -m tools.migrate_tables_to_icc_ai --verify-only --drop-old
bash deploy.sh --no-mkdir up
bash deploy.sh status

# 步骤 3（方式 B — 若需先启服验收、待 v2.1.0 写入新数据后再删旧表）：
#   1) 先启动 v2.1.0 并核对 /healthz、API 与测试控制台读写正常：
bash deploy.sh --no-mkdir up
bash deploy.sh status
#   2) 业务验收通过后，由 DBA 执行离线交付包内 sql/drop_legacy_21_tables.sql
#      （源码仓库路径 deploy/intranet/sql/drop_legacy_21_tables.sql）清理旧 21 张表并复核 COUNT(*)=21。
```

> **⚠️ 严禁在 v2.1.0 启服写入新数据后重跑 `--drop-old`**：一旦 `v2.1.0` 容器启动并产生新数据（含自动初始化 FAQ 快照），**严禁再执行 `python -m tools.migrate_tables_to_icc_ai --drop-old`**；此时新表行数已合法高于冻结的旧表，对账将拒绝删表且不应再对线上库重放迁移，请改用离线包内 `sql/drop_legacy_21_tables.sql`（源码仓库 `deploy/intranet/sql/drop_legacy_21_tables.sql`）清理旧表。

---

## 6. 彻底清理旧 PostgreSQL / 旧版内置 MySQL 容器、镜像、数据目录与残留配置

> **⚠️ 安全前提（务必确认）**：
> 1. 必须先完成外接 OceanBase / MySQL 上线验收，且确认业务运行稳定、不再需要回滚至 `v1.0.x` PostgreSQL 或旧版内置 MySQL 容器；
> 2. 清理前请确认已按第 5.2 节步骤 1 完成 `pg_dump` 离线归档（如曾使用旧版内置 MySQL 容器，亦请完成逻辑导出留档），并妥善保存至少 30 天；
> 3. **严禁误删 `${DATA_DIR}/console`**！

按以下 6 步逐条核对并执行：

```bash
# 第 1 步：如旧 PG / 旧版内置 MySQL 容器仍在运行且尚未留档，先做一次最终逻辑备份
docker ps -a --format 'table {{.Names}}\t{{.Image}}\t{{.Status}}' | grep -iE 'postgres|pgvector|mysql'
# 若旧 PG 容器仍在运行，先备份：
# docker exec <旧PG容器名> pg_dump -U preflight -Fc preflight > /data/nanhang-preflight/backups/final-legacy-pg.dump

# 第 2 步：停止并删除所有旧版 PostgreSQL / 旧版内置 MySQL 容器（逐个核对容器名后再删，避免误删同机其他业务库！）
docker rm -f <旧PG或旧内置MySQL容器名或ID>
# 验证已无残留旧库容器：
docker ps -a | grep -iE 'postgres|pgvector|preflight.*mysql' || echo "无残留旧数据库容器"

# 第 3 步：检查并删除不再使用的旧 PostgreSQL / pgvector / 旧版内置 MySQL 镜像（释放磁盘空间）
docker images | grep -iE 'postgres|pgvector|mysql'
docker rmi pgvector/pgvector:0.8.2-pg16
# 如有旧测试镜像 postgres:16-alpine 或已废弃的旧版内置 MySQL 镜像且确认同机无其他服务使用，核对 TAG 后清理：
# docker rmi postgres:16-alpine
# docker rmi <旧版内置MySQL镜像名:TAG>

# 第 4 步：清理旧版宿主机数据库数据目录（仅删旧 pgdata / 旧 mysqldata，绝不动 console！）
ls -ld /data/nanhang-preflight/data/*
# 确认路径仅为旧数据库目录后再删除：
rm -rf /data/nanhang-preflight/data/pgdata
# 若曾使用旧版内置 MySQL 数据目录且已确认迁移完毕：
# rm -rf /data/nanhang-preflight/data/mysql

# 第 5 步：检查并清理旧版 Docker 命名卷（如早年使用 Compose 命名卷存放 PG/MySQL 数据）
docker volume ls | grep -iE 'pg|postgres|mysql'
# 逐条核对卷名确属本平台旧库卷后再执行删除：
# docker volume rm <旧数据库卷名>

# 第 6 步：清理现网 .env 中已废弃的 POSTGRES_* / MYSQL_* 残留项（核对无误后手工删行）
grep -nE 'POSTGRES_|MYSQL_' /opt/nanhang-preflight-ai-v2.0.0-offline/.env || echo ".env 已无旧数据库残留项"
# 如输出了旧的 POSTGRES_IMAGE / POSTGRES_DB / POSTGRES_USER / POSTGRES_PASSWORD 或旧内置 MySQL 项，使用 vi .env 删除这些行，
# 确认 DATABASE_URL 为外接 mysql+pymysql://... 后执行预检确认干净：
bash deploy.sh --no-mkdir check
```

---

## 7. 修改配置文件（`.env` / `config.prod.yaml`）后的正确重启与生效方式

### 7.1 为什么不能直接用 `docker restart`？（运维避坑必读）

许多运维习惯改完配置后执行 `docker restart <app容器>`，但**该命令在以下两种场景均不会生效**：
1. **修改 `.env` 无效**：Docker 容器的环境变量仅在容器 **创建（create）** 时由 Compose 注入并固化。`docker restart` 只是重启同一个旧容器实例，**不会重新读取 `.env`**，新端口、新 Token、新 HiAgent Key、新日志级别、新数据库连接串或新开启的 Embedding/Rerank 均不会生效。
2. **修改 `config.prod.yaml` 可能无效（inode 替换陷阱）**：`docker-compose.yaml` 采用单文件只读挂载 `./config.prod.yaml:/run/config/config.yaml:ro`。使用 `vi`/`vim`/`sed -i` 保存文件时，编辑器会写入新临时文件并 `rename` 覆盖原路径，导致宿主机文件换了新 inode，而已运行容器内的单文件挂载点仍绑定旧 inode，因此 `docker restart` 后容器读到的仍是**修改前的旧配置**。

### 7.2 正确生效命令对照表

| 修改内容 | 正确生效命令 | 是否影响外部数据库 |
|---|---|---|
| 修改 `.env` 中任意应用参数（`DATABASE_URL`、Token、HiAgent Key、端口、日志级别、切片阈值、控制台密码、Embedding/Rerank、回调地址等） | `bash deploy.sh --no-mkdir restart` | **否**（仅 `--no-deps --force-recreate` 重建 `app`） |
| 修改 `config.prod.yaml` 中任意非敏感算法参数（并发度、分组点数、超时、思考开关等） | `bash deploy.sh --no-mkdir restart` | **否**（重建 `app` 绑定最新文件 inode） |

### 7.3 配置修改后的验证命令

```bash
# 1. 重建 app 并自动等待 /healthz 通过
bash deploy.sh --no-mkdir restart

# 2. 确认容器内读到的是最新 config.prod.yaml 内容
docker compose --env-file .env -f docker-compose.yaml exec app head -n 20 /run/config/config.yaml

# 3. 查看 supervisor 启动日志确认无配置校验报错（CONFIG_FILE 含未知键或类型错误会立即报错退出）
bash deploy.sh logs supervisor

# 4. 核对接口与测试台探活正常
bash deploy.sh status
```

---

## 8. 日志排查、备份策略与常见故障速查

### 8.1 日志文件位置与查看
所有日志自动脱敏密钥与数据库密码，按 20 MB × 10 份滚动保存在宿主机 `${LOG_DIR}`：

| 日志文件 | 对应模块 |
|---|---|
| `supervisor.log` | 容器启动、外接数据库连通等待、幂等建表与子进程守护状态 |
| `api.log` | 三模块 HTTP 请求耗时、鉴权拦截、QA SSE 推流、风险解读与 HiAgent 调用 |
| `worker.log` | SOP 审查、终审、会议纪要任务耗时与 HiAgent 调用 |
| `qa-worker.log` | QA 文档解析入库、问答执行、后台向量补算与 HiAgent 调用 |
| `sender.log` | SOP/纪要结果回调推送与重试记录 |
| `console.log` | 测试控制台运行、只读库巡检与代理日志 |

常用排查命令：
```bash
bash deploy.sh logs api                      # 实时看 api.log（可选 supervisor|api|worker|qa-worker|sender|console|docker）
grep -rn "ERROR\|WARNING" /你的日志目录/      # 查全部告警与报错
grep -rn "req-xxx" /你的日志目录/             # 按 request_id / meeting_id / session_id 串联追踪
```

### 8.2 数据库备份与日常启停
```bash
# 日常启停（绝不触碰外部数据库与宿主机数据目录）
bash deploy.sh --no-mkdir restart
bash deploy.sh --no-mkdir down
```
> **重要**：
> 1. 数据库备份、快照与恢复统一由内网 **OceanBase / MySQL DBA 侧**执行（`deploy.sh backup` 会跳过本地备份、`restore` 会拒绝本地恢复）。
> 2. 宿主机 `${DATA_DIR}/console` 存放上传手册与标杆历史，建议纳入宿主机常规文件备份计划。

### 8.3 常见故障速查

| 现象 | 常见原因 | 排查与解决 |
|---|---|---|
| `bash deploy.sh up` 报 `DATABASE_URL 为空 / 仍指向已移除的旧版内置容器 mysql:3306 / 仍包含占位密码` | 未在 `.env` 填写真实外接连接串，或沿用了旧版内置库 `.env` | 在 `.env` 填写真实外接 OceanBase（`2881`）或 MySQL 8.0（`3306`）的 `DATABASE_URL` |
| `supervisor.log` 报 `Access denied` 或解析主机名错误 | OceanBase 用户名中的 `@` / `#` 或密码 `$` 未转义 | 核对 `@`→`%40`、`#`→`%23`、`$`→`%24`，并在 `.env` 用单引号包裹 `DATABASE_URL` |
| `supervisor.log` 报 `database_wait_timeout` | 防火墙/安全组未放行 OBProxy `2881` 或 MySQL `3306` 端口 | 验证宿主机到目标数据库端口的 TCP 连通性，必要时在 `.env` 调大 `DB_WAIT_SECONDS=120` |
| `app` 容器日志报权限拒绝（`Permission denied`） | `${DATA_DIR}/console` 或 `${LOG_DIR}` 非 UID 10001 可写 | 执行 `chown -R 10001:10001 <DATA_DIR>/console <LOG_DIR>` |
| 改完 `.env` 或 `config.prod.yaml` 未生效 | 误用了 `docker restart` | 改用 `bash deploy.sh --no-mkdir restart` 重建 `app` 容器 |
| 启动提示 `检测到宿主机存在旧版 PostgreSQL 容器` | 历史 `v1.0.x` PG 容器尚未清理 | 确认外接新库验收通过后，按第 6 节分步安全清理 |

---

## 9. 可选进阶配置（零代码热启用）与 HiAgent 工作流说明

以下参数在 `.env` 中均默认注释关闭或已设生产推荐默认值，**不影响首次标准部署**；按需取消注释后执行 `bash deploy.sh --no-mkdir restart` 即可生效。

### 9.1 零代码热接入内网 Embedding 与 Rerank 模型（默认关闭）

- **默认状态**：内网交付包模板中 `QA_EMBEDDING_*` 与 `QA_RERANK_*` **默认全部注释关闭**，智能问答直接使用 OceanBase / MySQL 原生持久化倒排索引表（`icc_ai_qa_posting`，v2.0.2 原 `qa_index_postings`）执行 BM25 纯关键词检索，无外部向量库依赖。
- **按需零外部向量库即插即用**：
  1. 在 `.env` 中取消注释并配置内网 OpenAI 兼容 `/v1/embeddings` 与/或 `/v1/rerank` 接口：
     ```ini
     QA_EMBEDDING_BASE_URL=http://10.x.x.x:8000/v1
     QA_EMBEDDING_NAME=bge-m3
     QA_EMBEDDING_API_KEY=YOUR_EMBEDDING_KEY
     # 多数模型按原生维度自动工作，保持注释即可（切勿取消注释后留空值）；仅需显式截断维度时填正整数：
     # QA_EMBEDDING_DIMENSIONS=1024
     QA_EMBEDDING_TIMEOUT_SECONDS=15
     QA_EMBEDDING_RETRIES=3

     QA_RERANK_BASE_URL=http://10.x.x.x:8001/v1
     QA_RERANK_NAME=bge-reranker-v2-m3
     QA_RERANK_API_KEY=YOUR_RERANK_KEY
     QA_RERANK_TIMEOUT_SECONDS=10
     QA_RERANK_RETRIES=3
     ```
  2. 执行 `bash deploy.sh --no-mkdir restart` 重启 `app` 容器即自动开启「BM25 + 向量」混合检索（配 Rerank 则精排，未配则自动走 RRF 融合）。
- **紧凑 `MEDIUMBLOB` 存储与自动后台补算**：
  - 在 OceanBase / MySQL 中，向量以 IEEE-754 float32 二进制紧凑存入 `icc_ai_qa_chunk.embedding_blob`（v2.0.2 原 `qa_index_chunks.embedding_blob`，`MEDIUMBLOB`，较 JSON 省约 5 倍存储空间），由内置 `numpy` 矩阵快速计算余弦相似度。
  - 开启向量模型后，新入库手册即时生成向量；同时 `qa-worker` 会在空闲时段自动在后台逐本为历史存量手册补算向量（无需手工重导入），可通过 `grep qa_embedding_backfill_done ${LOG_DIR}/qa-worker.log` 观察进度。
- **内网自签 HTTPS CA 证书**：若模型网关使用自签证书，可将 CA 证书文件放到宿主机 `${DATA_DIR}/console/certs/ca.pem`（容器内映射路径 `/var/lib/test-console/certs/ca.pem`，确保 UID `10001` 可读），并在 `.env` 中设置 `QA_EMBEDDING_CA_FILE=/var/lib/test-console/certs/ca.pem` 与/或 `QA_RERANK_CA_FILE=/var/lib/test-console/certs/ca.pem`。
- **故障优雅降级**：Embedding 与 Rerank 均内置默认 3 次指数退避重试；若模型服务短暂异常，系统会自动降级回纯关键词检索或跳过重排，不阻塞前台问答。

### 9.2 HiAgent 工作流 YAML 更新说明与模型预算调优

- **HiAgent 工作流仅做单节点性能调优，调用信息零改动**：
  - `docs/生产HiAgentDSL/南航航前协作.yaml` 中大模型（LLM）节点已更新为 **`Retries: 0`** + **`MaxTokens: 16384`**（`OutputFormat: json` 保持不变）：
    - `Retries: 0`：将重试权完全收敛至算法侧统一管理，避免平台层与算法层双重重试导致尾部超时放大；
    - `MaxTokens: 16384`：满足结构化 SOP 审查、纪要起草与问答输出的合理上限，避免过大输出预算拖慢推理分配。
  - **原有 `HIAGENT_BASE_URL`、应用 `HIAGENT_API_KEY`、`HIAGENT_USER_ID` 均无需任何变更**；在 HiAgent 平台直接修改该工作流 LLM 节点的 `Retries` 为 `0`、`MaxTokens` 为 `16384` 并重新发布即可生效（或重新导入最新版 YAML）。
- **算法侧两层重试架构与模型预算调优**：
  - **传输层重试（`platform/retry.py` + `TaskRuntime` / `RiskInterpretationService`）**：对瞬时网络异常、超时、`5xx` 与 `408`/`425`/`429` 执行带抖动的指数退避重试（默认 `V07_MODEL_RETRIES=3`、`QA_MODEL_RETRIES=3`、`RISK_INTERPRETATION_MODEL_RETRIES=3`，严格受任务截止时间与上游提交总次数上限约束）；非 `408`/`425`/`429` 的 `4xx` 确定性错误及同步调用读超时不重试，防止重复执行上游工作流。
  - **模块级修复循环（各业务模块自有修复逻辑）**：对于非法 JSON、引文核验失败、截断输出或反幻觉校验失败，不依赖底层传输层盲目重试，而是由 SOP 审查（拆组与定点复判）、会议纪要（带错误反馈重试与锚点兜底）、智能问答与风险解读（`REPAIR_PROMPT` 带违规明细定向修复，默认 `RISK_INTERPRETATION_VALIDATION_RETRIES=3`）各自的修复循环处理。
  - `V07_MODEL_CONTEXT_TOKENS` 默认 `112000`（UTF-8 输入字节保守预算，约合 28K–35K tokens）；如内网实际模型总上下文窗口为 32K tokens，可在 `.env` 中调小为 `60000`–`80000` 并 `restart`，系统自动滑窗拆批不溢出。
  - `V07_MODEL_OUTPUT_TOKENS` 默认 `16384`（算法侧输出预算上限）。

### 9.3 Test Console 外置与置顶长会议标杆预设

测试控制台「会议流程」的 SOP 预设按以下优先级动态热加载（无需改代码或重新构建镜像）：

1. **外置预设文件（`CONSOLE_SOP_PRESETS_FILE`）**：将符合预设格式的 JSON 文件（支持 `{"presets": [...]}` 或数组格式）放到宿主机挂载目录（如 `${DATA_DIR}/console/sop-presets.json`），并在 `.env` 中配置容器内路径 `CONSOLE_SOP_PRESETS_FILE=/var/lib/test-console/sop-presets.json` 后执行 `bash deploy.sh --no-mkdir restart`。
2. **数据目录置顶 SOP 标杆（免配置热生效）**：未设置 `CONSOLE_SOP_PRESETS_FILE` 时，控制台会自动扫描 `${DATA_DIR}/console/history` 中已置顶（`pinned`）的 SOP 历史归档记录（最多 3 场），无需重启即可一键加载。
3. **内置长文脱敏合成预设兜底**：上述两项均不存在时，自动回退至代码内置的 3 场脱敏长会议合成预设。

> **合规提示**：包含真实业务录音转写的外置标杆文件仅保存在服务器数据目录，严禁提交到 Git 代码仓库。

---

## 10. 安全说明（内网已接受的默认行为与可选加固项）

### 10.1 已评估并接受的内网默认配置（为兼容现有联调验收保持不变）

为保障南航内网隔离环境开箱联调与零改造接入，本交付包保持以下默认行为不变，运维在对外开放端口前须充分知晓对应风险边界：

1. **测试控制台默认免密监听 `0.0.0.0:18118`**：默认 `CONSOLE_ENABLED=true`、`CONSOLE_BIND=0.0.0.0`、`CONSOLE_ACCESS_PASSWORD` 留空，且控制台后端自动注入同容器 `SERVICE_TOKEN` 代理调用算法接口，局域网内可直达该端口的主机均能操作测试台。
2. **统一默认 Token 与明文 HTTP 传输**：三模块默认共用 `SERVICE_TOKEN=NH-Preflight-AI-2026`，交付包不含 Nginx/TLS 终止层，对外通过明文 HTTP（默认 `18117` / `18118`）提供服务，须依赖内网安全域隔离或前置公司统一网关保护传输安全。
3. **测试台 SSRF 与异常鉴权头边界**：测试控制台对外部目标地址仅做字面 IP/网段校验（若内网 DNS 存在指向敏感内网地址的自定义域名解析，存在绕过面）；`Authorization` 鉴权头传入非 ASCII 字符时可能触发 `500` 响应而非 `401`。上述边界在纯受控内网验收场景下已评估接受。

### 10.2 生产环境可选加固建议（无需改代码，调整 `.env` 后 `restart` 即生效）

若后续需满足更严格的安全合规或等保基线，可在 `.env` 中按需启用以下加固项后执行 `bash deploy.sh --no-mkdir restart`：

- **为测试台加密码或上线后关闭**：设置强口令 `CONSOLE_ACCESS_PASSWORD=<强密码>`；验收完成后可将 `CONSOLE_ENABLED=false` 关闭测试台，或设 `CONSOLE_BIND=127.0.0.1` 仅允许本机/SSH 隧道访问。
- **收敛 API 绑定与轮换强 Token**：将 `SERVICE_TOKEN` 替换为高熵随机字符串（与业务后端同步更新）；按需设置 `API_BIND=<内网业务网卡IP>` 并配合宿主机防火墙/安全组仅放行业务后端网段。
- **TLS/HTTPS 接入**：如需加密传输，请在前端接入公司既有内网 Nginx / F5 / API 网关终结 HTTPS，后端转发至本容器 `127.0.0.1:${API_PORT}`。
- **容器运行时最小权限与资源隔离（已默认启用）**：`docker-compose.yaml` 已默认配置非 root 运行（UID `10001`）、`security_opt: ["no-new-privileges:true"]`、`mem_limit: ${APP_MEM_LIMIT:-4g}` 与 `pids_limit: ${APP_PIDS_LIMIT:-512}`，可按宿主机规格在 `.env` 中调整上限。
