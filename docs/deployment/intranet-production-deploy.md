# 南航航前协作 AI 平台 — 内网生产部署手册（v1.1.0 MySQL / OceanBase 双模式）

## 1. 部署架构与双模式说明

本版本（`v1.1.0`）采用 **MySQL 8.0 / OceanBase（MySQL 兼容模式）双模式离线部署**（无 Nginx，直接暴露 HTTP），一套编排与运维脚本通过 `.env` 中的 `DB_MODE` 一键切换：

| 部署模式 | `DB_MODE` | 运行容器 | 所需离线包 | 适用场景 |
|---|---|---|---|---|
| **模式一：外接内网 OceanBase / MySQL（推荐）** | `external`（默认） | 单 `app` 容器 | 仅 **核心包**（~445 MB / 5 卷） | 内网已由 DBA 提供 OceanBase（MySQL 模式）或 MySQL 8.0 实例 |
| **模式二：内置私有 MySQL 8.0.39** | `embedded` | `mysql` + `app` 双容器 | **核心包**（5 卷）+ **可选 MySQL 镜像包**（~210 MB / 3 卷） | 演示、隔离环境或暂未分配外部数据库的服务器 |

核心特性：
- **`app`（一体化应用容器）**：内置全部算法服务（SOP 审查、会议纪要、智能问答、AI 风险解读）及测试控制台；启动前自动等待数据库就绪并执行幂等建表与 FAQ 初始化。
- **`mysql`（可选私有内置库，`mysql:8.0.39`）**：仅 `DB_MODE=embedded` 时通过 `--profile embedded-mysql` 拉起，**不向宿主机暴露任何端口**，数据持久挂载在 `${DATA_DIR}/mysql`。
- **无损升级**：后续版本升级只替换 `app` 容器，永不触碰数据库实例与 `${DATA_DIR}/mysql`，零数据丢失。

---

## 2. 环境要求与前置准备

### 2.1 服务器要求
- Linux x86_64，已安装 Docker（`>= 20.10`）与 Docker Compose v2（`docker compose version` 可用）。
- 建议配置：`>= 4 vCPU`、`>= 8 GB 内存`、`>= 30 GB` 可用磁盘。
- 网络要求：服务器可访问内网 HiAgent 工作流网关；模式一下需可访问目标 OceanBase / MySQL 端口（如 `2881` 或 `3306`）。

### 2.2 模式一前置：外接 OceanBase / MySQL 建库与授权 SQL

由 DBA 在目标 OceanBase（MySQL 兼容租户）或 MySQL 8.0 实例上预先建库并授予最小权限（字符集须为 `utf8mb4` / `utf8mb4_unicode_ci`，无需 `SUPER` 权限，应用启动时自动幂等建表）：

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

> **数据库参数建议**：`max_allowed_packet >= 64M`（`67108864`），以支持大型手册切片与会议转写入库。

#### OceanBase 连接串特殊字符转义（必读）
OceanBase 用户名通常包含租户与集群标识（格式 `user@tenant#cluster`），写入 SQLAlchemy `DATABASE_URL` 时**必须进行 URL 编码**：
- 用户名中的 `@` → **`%40`**
- 用户名中的 `#` → **`%23`**
- 密码中若含 `@`、`#`、`:`、`/`、`%`、`$` 等特殊字符，同样必须先做 URL 编码（如 `$` → `%24`），并在 `.env` 中用单引号包裹该值（如 `DATABASE_URL='...'`），防止 `deploy.sh` 加载 `.env` 时误触发 Shell 变量展开。

连接串对照示例：
```ini
# OceanBase（MySQL 兼容模式，常见端口 2881 / 2883）：
DATABASE_URL=mysql+pymysql://user%40tenant%23cluster:YOUR_PASSWORD@10.x.x.x:2881/preflight?charset=utf8mb4

# 标准外接 MySQL 8.0（常见端口 3306）：
DATABASE_URL=mysql+pymysql://preflight:YOUR_PASSWORD@10.x.x.x:3306/preflight?charset=utf8mb4
```

### 2.3 宿主机目录规划（由运维自行决定路径）
所有数据、日志、备份路径均在 `.env` 中配置，不强制要求固定目录。以下路径仅为示例，请替换为实际规划路径：

```bash
# 模式一（external 外接数据库）：只需创建 console / logs / backups
mkdir -p /data/nanhang-preflight/data/console \
         /data/nanhang-preflight/logs \
         /data/nanhang-preflight/backups

# 模式二（embedded 内置 MySQL）：额外创建 mysql 数据目录
mkdir -p /data/nanhang-preflight/data/mysql

# app 容器以非 root 用户（UID 10001）运行，需给 console 和 logs 赋权
# 注意：切勿对 data/mysql 执行 chown 10001（mysql 容器自行管理其属主）
chown -R 10001:10001 /data/nanhang-preflight/data/console /data/nanhang-preflight/logs
```

---

## 3. `.env` 配置参数说明

核心离线包内已附带开箱即用的 `.env`（若从模板初始化，执行 `cp .env.example .env && chmod 600 .env`）。**正常情况下只需核对数据库模式/连接串、宿主机目录与对外端口**，其余项均已预置默认值：

| 参数名 | 默认值 | 是否需修改 | 说明 |
|---|---|---|---|
| `DB_MODE` | `external` | **必选** | `external`（外接 OceanBase/MySQL，单 `app` 容器）或 `embedded`（内置私有 MySQL 8.0 双容器） |
| `DATABASE_URL` | 见模板 | **模式一必填** | MySQL / OceanBase 连接串（`mysql+pymysql://...?charset=utf8mb4`）；OceanBase 用户名须转义 `@`→`%40`、`#`→`%23`；`embedded` 模式保留默认即可 |
| `CONSOLE_PORT` | `18118` | 按需修改 | **测试控制台**对外 HTTP 端口 |
| `API_PORT` | `18117` | 按需修改 | **算法接口**对外 HTTP 端口（供业务后端调用 `/api/v1/*`） |
| `CONSOLE_ENABLED` | `true` | 按需修改 | 是否启用测试控制台；上线验收完成后如需关闭可改 `false` 重启 |
| `CONSOLE_ACCESS_PASSWORD` | 留空 | 可选 | 测试控制台登录密码；留空则内网直接打开免密 |
| `DATA_DIR` | `./data` | 建议修改 | 宿主机数据根目录（`external` 仅用 `console`；`embedded` 同时用 `mysql` 与 `console`），建议填绝对路径 |
| `LOG_DIR` | `./logs` | 建议修改 | 宿主机滚动日志目录（UID 10001 可写），建议填绝对路径 |
| `BACKUP_DIR` | `./backups` | 建议修改 | 宿主机本地备份目录（仅 `embedded` 模式产出 `.sql.gz`），建议填绝对路径 |
| `AUTH_DISABLED` | `false` | 一般不改 | 是否关闭接口鉴权；设为 `true` 时三模块均无需传 Token |
| `SERVICE_TOKEN` | `NH-Preflight-AI-2026` | 一般不改 | **统一接口 Token**（SOP、智能问答、AI 风险解读三模块共用同一个，请求头传 `Authorization: Bearer <值>`） |
| `HIAGENT_BASE_URL` | 默认已配置 | 一般不改 | HiAgent 工作流网关地址，仅切换网关环境时修改 |
| `HIAGENT_API_KEY` | 默认已配置 | 一般不改 | HiAgent 工作流访问密钥，仅更换密钥时修改 |
| `HIAGENT_USER_ID` | `nanhang-preflight-ai` | 一般不改 | HiAgent 调用方标识 |
| `LOG_LEVEL` | `INFO` | 排障时改 | 日志级别；排查复杂问题时可临时改 `DEBUG` 并重启 `app` |
| `APP_IMAGE` / `APP_VERSION` | `nanhang-preflight-ai` / `v1.1.0` | 升级时改 | 应用镜像名与版本号，升级新版时将 `APP_VERSION` 改为新版本号 |
| `MYSQL_IMAGE` | `mysql:8.0.39` | 一般不改 | 私有内置 MySQL 镜像（仅 `DB_MODE=embedded` 生效） |
| `MYSQL_DATABASE` / `MYSQL_USER` / `MYSQL_PASSWORD` / `MYSQL_ROOT_PASSWORD` | 默认已配置 | 一般不改 | 内置 MySQL 凭据（仅 `DB_MODE=embedded` 生效），**首次初始化库后切勿修改**；如修改须同步更新 `DATABASE_URL` |
| `SOP_RESULT_URL` | 留空 | 对接回调时填 | 业务后端接收 SOP/纪要异步推送的回调地址；**留空不影响启动与前台测试** |
| `SOP_RESULT_TOKEN` | 留空 | 对接回调时填 | 回调鉴权 Token（不可与 `SERVICE_TOKEN` 相同） |
| `SOP_RESULT_ALLOW_HTTP_URLS` | 留空 | HTTP 回调时填 | 若 `SOP_RESULT_URL` 为内网 HTTP 地址，需将同一地址填入此项放行 |

---

## 4. 部署与启动步骤

### 4.1 模式一：外接内网 OceanBase / MySQL（推荐，仅需核心包）

```bash
# 1. 解压核心交付包到运维指定目录（如使用 95MB 分卷，请先 cat *.part* > 包名.tar.gz 并核对 SHA-256）
tar -xzf nanhang-preflight-ai-v1.1.0-core-offline.tar.gz -C /opt/
cd /opt/nanhang-preflight-ai-v1.1.0-core-offline

# 2. 校验并导入应用镜像
sha256sum -c SHA256SUMS
docker load -i images/nanhang-preflight-ai-v1.1.0.tar

# 3. 编辑 .env（至少修改 DATABASE_URL、DATA_DIR、LOG_DIR、BACKUP_DIR；确保 DB_MODE=external）
vi .env

# 4. 只读预检（自动脱敏展示 DATABASE_URL 与配置，并校验 compose 渲染）
bash deploy.sh --no-mkdir check

# 5. 启动单 app 容器并等待健康检查（支持两种方式，任选其一）
bash deploy.sh --no-mkdir up
# 或原生 docker compose：
# docker compose --env-file .env -f docker-compose.yaml up -d
```

### 4.2 模式二：内置私有 MySQL 8.0.39（核心包 + 可选 MySQL 镜像包）

```bash
# 1. 解压核心交付包与可选 MySQL 镜像包
tar -xzf nanhang-preflight-ai-v1.1.0-core-offline.tar.gz -C /opt/
tar -xzf nanhang-preflight-ai-mysql-addon-8.0.39.tar.gz -C /tmp/

# 2. 导入 MySQL 8.0.39 离线镜像与应用镜像
docker load -i /tmp/nanhang-preflight-ai-mysql-addon-8.0.39/images/mysql-8.0.39.tar
cd /opt/nanhang-preflight-ai-v1.1.0-core-offline
docker load -i images/nanhang-preflight-ai-v1.1.0.tar

# 3. 编辑 .env：
#    - 设置 DB_MODE=embedded
#    - DATABASE_URL 保持默认：mysql+pymysql://preflight:NH_Mysql_Internal_2026@mysql:3306/preflight?charset=utf8mb4
#    - 修改 DATA_DIR、LOG_DIR、BACKUP_DIR 为第 2.3 节建好的目录（确保已建 ${DATA_DIR}/mysql）
vi .env

# 4. 预检并启动双容器（deploy.sh 会自动附带 --profile embedded-mysql；首次冷启动初始化 MySQL 约需 20–40 秒）
bash deploy.sh --no-mkdir check
bash deploy.sh --no-mkdir up
# 若使用原生 docker compose，务必带上 --profile embedded-mysql：
# docker compose --env-file .env -f docker-compose.yaml --profile embedded-mysql up -d
```

### 4.3 启动验收探活

```bash
# 1. 查看容器状态与探活（embedded 模式下 mysql 绝无宿主机端口映射）
bash deploy.sh status

# 2. 验证算法接口与测试控制台探活
curl -fsS http://127.0.0.1:${API_PORT:-18117}/healthz && echo " -> API OK"
curl -fsS http://127.0.0.1:${CONSOLE_PORT:-18118}/healthz && echo " -> CONSOLE OK"

# 3. 验证容器内可连通 HiAgent 网关（预期输出 hiagent_workflow_json）
docker compose --env-file .env -f docker-compose.yaml exec app \
  python -m preflight_ai.app.v07_worker --probe-model
```

---

## 5. 打开前台测试控制台验证

浏览器访问：`http://<服务器IP>:<CONSOLE_PORT>`（默认端口 **`18118`**）。控制台已自动关联同容器算法接口、统一 Token 与只读数据库连接，直接按以下三项点测即可：

1. **SOP 审查与会议纪要**：
   - 进入 **「会议流程」** → 加载内置样例转写 → 依次点击 **启动会议 → 发送转写 → 主会封口/终审 → 生成会议纪要**。
   - 核对：规则覆盖结果正常展示、纪要正文完整无报错、右上角「历史记录」可回放。
2. **智能问答（纯关键词 BM25 检索）**：
   - 进入 **「智能问答」** → 上传 1 份手册（`.pdf`/`.docx`/`.txt`）等待状态变为 **`completed`** → 输入手册内问题发送。
   - 核对：返回答案并带原文引用来源；提问手册外问题能如实提示未覆盖、不编造。
3. **AI 风险解读**：
   - 进入 **「AI 风险解读」** → 任选 1 个预设场景 → 点击 **生成风险解读**。
   - 核对：1–3 秒返回结果、宣讲要点 `<= 5` 条、再次点击同一场景毫秒级返回（命中缓存）。

---

## 6. 日志排查、无损升级与备份回滚

### 6.1 日志文件位置与查看
所有日志自动脱敏密钥与数据库密码，按 20 MB × 10 份滚动保存在宿主机 `${LOG_DIR}`：

| 日志文件 | 对应模块 |
|---|---|
| `supervisor.log` | 容器启动、数据库连通等待、幂等建表与子进程守护状态 |
| `api.log` | 三模块 HTTP 请求耗时、鉴权拦截、QA SSE 推流、风险解读与 HiAgent 调用 |
| `worker.log` | SOP 审查、终审、会议纪要任务耗时与 HiAgent 调用 |
| `qa-worker.log` | QA 文档解析入库、问答执行与 HiAgent 调用 |
| `sender.log` | SOP/纪要结果回调推送与重试记录 |
| `console.log` | 测试控制台运行、只读库巡检与代理日志 |

常用排查命令：
```bash
bash deploy.sh logs api                      # 实时看 api.log（可选 supervisor|worker|qa-worker|sender|console|mysql|docker）
grep -rn "ERROR\|WARNING" /你的日志目录/      # 查全部告警与报错
grep -rn "req-xxx" /你的日志目录/             # 按 request_id / meeting_id / session_id 串联追踪
```

### 6.2 无损升级（零数据丢失）
> 提示：增量升级包（`--app-only`）不含 `.env`，请先解压到临时目录（切勿覆盖线上已有 `.env`），然后在**原部署目录**执行升级命令：

```bash
# 1. 解压增量升级包到临时目录（如 /tmp）
tar -xzf nanhang-preflight-ai-v1.1.1-offline.tar.gz -C /tmp/

# 2. 回到原部署目录，执行一步无损升级：
#    - embedded 模式：自动热备内置 MySQL -> 导入新镜像 -> 更新 APP_VERSION -> 仅重建 app -> 健康检查
#    - external 模式：跳过本地备份（请先确认 DBA 侧已完成快照）-> 导入新镜像 -> 更新 APP_VERSION -> 重建 app -> 健康检查
cd /opt/nanhang-preflight-ai-v1.1.0-core-offline
bash deploy.sh --no-mkdir upgrade /tmp/nanhang-preflight-ai-v1.1.1-offline v1.1.1
# 也支持直接传入镜像 .tar 文件：
# bash deploy.sh --no-mkdir upgrade /tmp/nanhang-preflight-ai-v1.1.1-offline/images/nanhang-preflight-ai-v1.1.1.tar v1.1.1
```

### 6.3 备份、恢复与启停
```bash
# 内置 MySQL 模式（DB_MODE=embedded）：热备与恢复（采用 mysqldump --single-transaction --no-tablespaces --set-gtid-purged=OFF --default-character-set=utf8mb4 --routines --triggers --hex-blob）
bash deploy.sh --no-mkdir backup
bash deploy.sh --no-mkdir restore /你的备份目录/mysql-preflight-20261208-120000.sql.gz

# 通用启停（不触碰数据库与宿主机数据目录）
bash deploy.sh --no-mkdir restart
bash deploy.sh --no-mkdir down
```
> **重要**：
> 1. 外接数据库模式（`DB_MODE=external`）下 `backup` 会跳过本地备份、`restore` 会拒绝执行，统一由内网 OceanBase / MySQL DBA 侧执行快照备份与恢复。
> 2. 日常启停严禁执行 `docker compose down -v`，以免误删容器卷；`embedded` 模式下请将 `${DATA_DIR}/mysql` 纳入宿主机常规备份计划。

### 6.4 常见故障速查

| 现象 | 常见原因 | 排查与解决 |
|---|---|---|
| `bash deploy.sh up` 提示 `DB_MODE=external 但 DATABASE_URL 仍指向 mysql:3306` | 未修改默认连接串，或本意要启用内置 MySQL | 外接模式请填真实 OceanBase/MySQL `DATABASE_URL`；内置模式请改 `DB_MODE=embedded` 并先导入可选 MySQL 镜像包 |
| `supervisor.log` 报 `Access denied` 或解析主机名错误 | OceanBase 用户名中的 `@` / `#` 未转义 | 核对用户名中 `@` 已写 `%40`、`#` 已写 `%23`，密码特殊字符已 URL 编码 |
| `supervisor.log` 报 `database_wait_timeout` | 防火墙拦截目标端口，或内置 MySQL 首次初始化较慢 | 外接模式验证宿主机到 OB/MySQL 端口连通性；内置模式执行 `bash deploy.sh logs mysql` 观察初始化进度，必要时在 `.env` 调大 `DB_WAIT_SECONDS=120` |
| `app` 容器日志报权限拒绝（`Permission denied`） | `${DATA_DIR}/console` 或 `${LOG_DIR}` 非 UID 10001 可写 | 执行 `chown -R 10001:10001 <DATA_DIR>/console <LOG_DIR>`（切勿对 `mysql` 目录执行） |

---

## 7. 可选进阶配置（零代码热启用）

以下参数在 `.env` 中均默认注释关闭或已设生产推荐默认值，**不影响首次标准部署**；需要进阶调优或后续接入内网向量/重排模型时，直接修改 `.env` 并执行 `bash deploy.sh --no-mkdir restart` 即可生效。

### 7.1 零代码热接入内网 Embedding 与 Rerank 模型

- **默认状态**：未配置 `QA_EMBEDDING_*` / `QA_RERANK_*` 时，智能问答直接使用 MySQL / OceanBase 原生持久化倒排索引表（`qa_index_postings`）执行 BM25 纯关键词检索，无外部向量库依赖。
- **零外部向量库即插即用**：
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
  - 在 MySQL / OceanBase 中，向量以 IEEE-754 float32 二进制紧凑存入 `qa_index_chunks.embedding_blob`（`MEDIUMBLOB`，较 JSON 省约 5 倍存储空间），由内置 `numpy` 矩阵快速计算余弦相似度。
  - 配置向量模型重启后，新入库手册即时生成向量；同时 `qa-worker` 会在空闲时段自动在后台逐本为历史存量手册补算向量（无需手工重导入），可通过 `grep qa_embedding_backfill_done ${LOG_DIR}/qa-worker.log` 观察进度。
- **内网自签 HTTPS CA 证书**：若模型网关使用自签证书，可将 CA 证书文件放到宿主机 `${DATA_DIR}/console/certs/ca.pem`（容器内映射路径 `/var/lib/test-console/certs/ca.pem`，确保 UID `10001` 可读），并在 `.env` 中设置 `QA_EMBEDDING_CA_FILE=/var/lib/test-console/certs/ca.pem` 与/或 `QA_RERANK_CA_FILE=/var/lib/test-console/certs/ca.pem`（未配置时自动回退系统 CA）。
- **故障优雅降级**：Embedding 与 Rerank 均内置默认 3 次指数退避重试；若模型服务短暂异常，系统会自动降级回纯关键词检索或跳过重排，不阻塞前台问答。

### 7.2 模型 32K 上下文预算与全链路重试说明

- **32K 输出与上下文窗口护栏**：
  - `V07_MODEL_OUTPUT_TOKENS` 默认 `32768`，与生产 HiAgent 工作流（`docs/生产HiAgentDSL/南航航前协作.yaml`）中大模型节点的 `MaxTokens: 32768` 保持一致。
  - `V07_MODEL_CONTEXT_TOKENS` 默认 `112000`（UTF-8 输入字节保守预算，约合 28K–35K tokens）。如内网实际模型总上下文窗口为 32K tokens，可在 `.env` 中调小 `V07_MODEL_CONTEXT_TOKENS`（如 `60000`–`80000`）并重启 `app`，系统内置的滑窗切分与分组拆批会自动无损适配，防止长会议溢出上下文。
- **全链路分层重试（默认 3 次指数退避，防乘法放大）**：
  - **HiAgent 平台工作流层**：`docs/生产HiAgentDSL/南航航前协作.yaml` 大模型节点已配置 `Retries: 1`（保持 `OutputFormat: json`、`MaxTokens: 32768`），仅兜底平台推理引擎瞬时异常并避免与算法侧退避重试过度叠加；若内网已导入的工作流仍为旧版 `Retries: 0`，建议在 HiAgent 平台同步改为 `1`。
  - **算法侧统一退避重试**：默认全模块开启 3 次指数退避重试，并严格受任务总超时预算与取消信号约束，传输层与业务语义修复层按错因分工、不叠加相乘：
    - `V07_MODEL_RETRIES=3`：SOP 审查、终审复核、会议纪要路由/起草及模型 `probe` 传输重试。
    - `QA_MODEL_RETRIES=3`：智能问答模型传输与输出格式纠偏重试。
    - `RISK_INTERPRETATION_MODEL_RETRIES=3` / `RISK_INTERPRETATION_VALIDATION_RETRIES=3`：AI 风险解读传输抖动重试与反幻觉核验修复重试。

### 7.3 Test Console 外置与置顶长会议标杆预设

测试控制台「会议流程」的 SOP 预设按以下优先级动态热加载（无需改代码或重新构建镜像）：

1. **外置预设文件（`CONSOLE_SOP_PRESETS_FILE`）**：将符合预设格式的 JSON 文件（支持 `{"presets": [...]}` 或数组格式）放到宿主机挂载目录（如 `${DATA_DIR}/console/sop-presets.json`），并在 `.env` 中配置容器内路径 `CONSOLE_SOP_PRESETS_FILE=/var/lib/test-console/sop-presets.json` 后重启 `app`，控制台即优先加载该文件。
2. **数据目录置顶 SOP 标杆（免配置热生效）**：未设置 `CONSOLE_SOP_PRESETS_FILE` 时，控制台会自动扫描 `${DATA_DIR}/console/history` 中已置顶（`pinned`）的 SOP 历史归档记录（按记录 ID 稳定排序，最多 3 场含完整主会与补录），无需重启即可在下拉预设中一键加载。
3. **内置长文脱敏合成预设兜底**：上述两项均不存在时，自动回退至代码内置的 3 场脱敏长会议合成预设，便于开箱压测长上下文与 32K 输出。

> **合规提示**：包含真实业务录音转写的外置标杆文件仅保存在服务器数据目录，严禁提交到 Git 代码仓库。
