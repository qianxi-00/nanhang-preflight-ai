# 南航航前协作 AI 平台 — 内网生产部署手册（运维版）

## 1. 部署结构说明

本系统采用 **双容器离线部署**（无 Nginx，直接暴露 HTTP）：

- **`app`（一体化应用容器）**：内置全部算法服务（SOP 审查、会议纪要、智能问答、AI 风险解读）及测试控制台。
- **`postgres`（私有内置数据库）**：仅在容器内部私有网络通信，**不向宿主机暴露任何端口**；数据挂载在宿主机目录 `${DATA_DIR}/pgdata`，**后续升级应用只替换 `app` 容器，不会丢失数据库数据**。

---

## 2. 环境要求与目录准备

### 2.1 服务器要求
- Linux x86_64，已安装 Docker（`>= 20.10`）与 Docker Compose v2（`docker compose version` 可用）。
- 建议配置：`>= 4 vCPU`、`>= 8 GB 内存`、`>= 30 GB` 可用磁盘。
- 网络要求：服务器可访问内网 HiAgent 工作流网关。

### 2.2 宿主机目录规划（由运维自行决定路径）
所有数据、日志、备份路径均在 `.env` 中配置，不强制要求固定目录。以下路径仅为示例，请替换为实际规划路径：

```bash
# 示例目录（可替换为任意实际磁盘路径）
mkdir -p /data/nanhang-preflight/data/pgdata \
         /data/nanhang-preflight/data/console \
         /data/nanhang-preflight/logs \
         /data/nanhang-preflight/backups

# app 容器以非 root 用户（UID 10001）运行，需给 console 和 logs 目录赋权（pgdata 无需手动 chown）
chown -R 10001:10001 /data/nanhang-preflight/data/console /data/nanhang-preflight/logs
```

---

## 3. `.env` 配置参数说明

离线包内已附带开箱即用的 `.env`（若从模板初始化，执行 `cp .env.example .env`）。**正常情况下只需按需修改目录路径与对外端口**，其他项均已预置默认值：

| 参数名 | 默认值 | 是否需修改 | 说明 |
|---|---|---|---|
| `CONSOLE_PORT` | `18118` | 按需修改 | **测试控制台**对外 HTTP 端口 |
| `API_PORT` | `18117` | 按需修改 | **算法接口**对外 HTTP 端口（供业务后端调用 `/api/v1/*`） |
| `CONSOLE_ENABLED` | `true` | 按需修改 | 是否启用测试控制台；上线测试完成后如需关闭可改 `false` 重启 |
| `CONSOLE_ACCESS_PASSWORD` | 留空 | 可选 | 测试控制台登录密码；留空则内网直接打开免密 |
| `DATA_DIR` | `./data` | 建议修改 | 宿主机数据根目录（PG 数据存 `${DATA_DIR}/pgdata`，测试台数据存 `${DATA_DIR}/console`），建议填绝对路径 |
| `LOG_DIR` | `./logs` | 建议修改 | 宿主机滚动日志目录，存放各模块日志文件，建议填绝对路径 |
| `BACKUP_DIR` | `./backups` | 建议修改 | 宿主机数据库备份目录，建议填绝对路径 |
| `AUTH_DISABLED` | `false` | 一般不改 | 是否关闭接口鉴权；设为 `true` 时三模块均无需传 Token |
| `SERVICE_TOKEN` | `NH-Preflight-AI-2026` | 一般不改 | **统一接口 Token**（SOP、智能问答、AI 风险解读三模块共用同一个，业务后端请求头传 `Authorization: Bearer <值>`） |
| `HIAGENT_BASE_URL` | 默认已配置 | 一般不改 | HiAgent 工作流网关地址，仅在切换网关环境时修改 |
| `HIAGENT_API_KEY` | 默认已配置 | 一般不改 | HiAgent 工作流访问密钥，仅在更换密钥时修改 |
| `HIAGENT_USER_ID` | `nanhang-preflight-ai` | 一般不改 | HiAgent 调用方标识 |
| `LOG_LEVEL` | `INFO` | 排障时改 | 日志级别；排查复杂问题时可临时改 `DEBUG` 并重启 `app` |
| `APP_IMAGE` / `APP_VERSION` | 默认已配置 | 升级时改 | 应用镜像名与版本号，升级新版时将 `APP_VERSION` 改为新版本号 |
| `POSTGRES_IMAGE` | `pgvector/pgvector:0.8.2-pg16` | 一般不改 | 私有内置数据库镜像 |
| `POSTGRES_DB` / `POSTGRES_USER` / `POSTGRES_PASSWORD` | 默认已配置 | 一般不改 | 容器内网数据库凭据，**首次启动初始化库后切勿随意修改** |
| `SOP_RESULT_URL` | 留空 | 对接回调时填 | 业务后端接收 SOP/纪要异步推送的回调地址；**留空不影响启动和前台测试** |
| `SOP_RESULT_TOKEN` | 留空 | 对接回调时填 | 回调鉴权 Token（不可与 `SERVICE_TOKEN` 相同） |
| `SOP_RESULT_ALLOW_HTTP_URLS` | 留空 | HTTP 回调时填 | 若 `SOP_RESULT_URL` 为内网 HTTP 地址，需将同一地址填入此项放行 |

---

## 4. 部署与启动步骤

### 步骤 1：解压离线交付包到运维指定目录
```bash
tar -xzf nanhang-preflight-ai-v1.0.0-offline.tar.gz -C /opt/
cd /opt/nanhang-preflight-ai-v1.0.0-offline
```

### 步骤 2：导入离线镜像
```bash
docker load -i images/pgvector-0.8.2-pg16.tar
docker load -i images/nanhang-preflight-ai-v1.0.0.tar
```

### 步骤 3：编辑 `.env`
修改 `DATA_DIR`、`LOG_DIR`、`BACKUP_DIR` 为第 2.2 节建好的路径；如端口冲突，按需修改 `CONSOLE_PORT` 与 `API_PORT`。

### 步骤 4：启动服务
支持两种方式（任选其一）：

```bash
# 方式 A：直接使用 docker compose（完全由运维控制目录）
docker compose --env-file .env -f docker-compose.yaml up -d

# 方式 B：使用附带脚本（--no-mkdir 表示不自动建目录，仅校验运维建好的目录并等待健康；推荐用 bash 执行避免拷贝丢执行权限）
bash deploy.sh --no-mkdir up
```

### 步骤 5：确认启动正常
等待约 20 秒后执行检查：

```bash
# 1. 查看两个容器均为 Up (healthy)，且 postgres 无宿主机端口映射
docker compose --env-file .env -f docker-compose.yaml ps

# 2. 验证算法接口与测试控制台探活
curl -fsS http://127.0.0.1:${API_PORT:-18117}/healthz && echo " -> API OK"
curl -fsS http://127.0.0.1:${CONSOLE_PORT:-18118}/healthz && echo " -> CONSOLE OK"

# 3. 验证容器内可连通 HiAgent 网关（预期输出 hiagent_workflow_json）
docker compose --env-file .env -f docker-compose.yaml exec app \
  python -m preflight_ai.app.v07_worker --probe-model
```

---

## 5. 打开前台测试控制台验证

浏览器访问：`http://<服务器IP>:<CONSOLE_PORT>`（默认端口 **`18118`**）。控制台已自动关联同容器算法接口与统一 Token，直接按以下三项点测即可：

1. **SOP 审查与会议纪要**：
   - 进入 **「会议流程」** → 加载内置样例转写 → 依次点击 **启动会议 → 发送转写 → 主会封口/终审 → 生成会议纪要**。
   - 核对：规则覆盖结果正常展示、纪要正文完整无报错、右上角「历史记录」可回放。
2. **智能问答（纯关键词检索）**：
   - 进入 **「智能问答」** → 上传 1 份手册（`.pdf`/`.docx`/`.txt`）等待状态变为 **`completed`** → 输入手册内问题发送。
   - 核对：返回答案并带原文引用来源；提问手册外问题能如实提示未覆盖、不编造。
3. **AI 风险解读**：
   - 进入 **「AI 风险解读」** → 任选 1 个预设场景 → 点击 **生成风险解读**。
   - 核对：1–3 秒返回结果、宣讲要点 `<= 5` 条、再次点击同一场景毫秒级返回（命中缓存）。

---

## 6. 日志排查、无损升级与备份回滚

### 6.1 日志文件位置与查看
所有日志自动脱敏密钥并按 20 MB × 10 份滚动保存在宿主机 `${LOG_DIR}`：

| 日志文件 | 对应模块 |
|---|---|
| `supervisor.log` | 容器启动、数据库迁移与子进程守护状态 |
| `api.log` | 三模块 HTTP 请求耗时、鉴权拦截、QA SSE 推流、风险解读与 HiAgent 调用 |
| `worker.log` | SOP 审查、终审、会议纪要任务耗时与 HiAgent 调用 |
| `qa-worker.log` | QA 文档解析入库、问答执行与 HiAgent 调用 |
| `sender.log` | SOP/纪要结果回调推送与重试记录 |
| `console.log` | 测试控制台运行与代理日志 |

常用排查命令：
```bash
bash deploy.sh logs api                      # 实时看 api.log（可选 worker / qa-worker / sender / console / supervisor）
grep -rn "ERROR\|WARNING" /你的日志目录/      # 查全部告警与报错
grep -rn "req-xxx" /你的日志目录/             # 按 request_id / meeting_id / session_id 串联追踪
```

### 6.2 无损升级（零数据丢失）
> 提示：增量升级包（`--app-only`）不含 `.env`，请先解压到临时目录（切勿覆盖线上已有 `.env`），然后在**原部署目录**执行升级命令：
```bash
# 1. 解压增量升级包到临时目录（如 /tmp）
tar -xzf nanhang-preflight-ai-v1.0.1-offline.tar.gz -C /tmp/

# 2. 回到原部署目录，执行一步无损升级（自动热备 PG -> 导入新镜像 -> 更新 APP_VERSION -> 仅重建 app -> 健康检查）
cd /opt/nanhang-preflight-ai-v1.0.0-offline
bash deploy.sh --no-mkdir upgrade /tmp/nanhang-preflight-ai-v1.0.1-offline/images/nanhang-preflight-ai-v1.0.1.tar v1.0.1
# 也支持直接传入解压目录：bash deploy.sh --no-mkdir upgrade /tmp/nanhang-preflight-ai-v1.0.1-offline v1.0.1
```
或手工执行：
```bash
bash deploy.sh --no-mkdir backup                                   # 1. 热备数据库
docker load -i /tmp/nanhang-preflight-ai-v1.0.1-offline/images/nanhang-preflight-ai-v1.0.1.tar  # 2. 导入新应用镜像
# 3. 修改 .env 中的 APP_VERSION=v1.0.1 后仅重建 app 容器：
docker compose --env-file .env -f docker-compose.yaml up -d --no-deps --force-recreate app
```

### 6.3 备份、回滚与启停
```bash
bash deploy.sh --no-mkdir backup                                      # 手动热备 PG 到 BACKUP_DIR
bash deploy.sh --no-mkdir restore /你的备份目录/pg-preflight-xxx.sql.gz # 按备份恢复数据库
bash deploy.sh --no-mkdir restart                                     # 仅重启 app（不动数据库）
bash deploy.sh --no-mkdir down                                        # 停止容器（绝不删除数据目录）
```
> **重要**：日常启停请勿使用 `docker compose down -v`，以免误删容器卷；宿主机 `${DATA_DIR}/pgdata` 请纳入常规备份计划。
