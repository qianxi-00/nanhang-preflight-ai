# Docker Compose 编排说明（v2.0.0）

本目录集中管理所有 Docker Compose 分层编排文件与 Nginx 入口配置。所有相对路径均以 `deploy/` 为基准指向仓库根目录（`..`）。

## 文件清单

| 文件 | 角色 | 适用场景 |
|---|---|---|
| `intranet/` | **内网生产双模式离线部署包（v2.0.0）**：默认 `DB_MODE=embedded`（一体化 `app` + 无宿主机端口私有 MySQL 8.0.39），支持一键切换 `DB_MODE=external` 直连 OceanBase/外部 MySQL，附参数化 `deploy.sh` 与支持 `--no-split`/`<=95 MiB` 分卷的 `pack_offline.sh` | **内网生产环境交付（详见 `docs/deployment/intranet-production-deploy.md`）** |
| `compose.mysql.yaml` | **MySQL 8.0.39 覆盖编排**（`--max-connections=300`，替换旧 PG 底座并保留历史 PG 卷供回滚） | 69 测试服与 MySQL 联调 |
| `compose.local.yaml` | **本地开发一体化编排**（单项目 `nanhang-local`，含 DB / API / Worker / Sender / QA / Ingress / HiAgent Mock / Test Console，全部 `restart: 'no'` 不自启动） | **本机日常开发（推荐）** |
| `compose.v07.yaml` | 主栈底座（`migrate`、`api`、`worker` 与旧 `postgres` 服务定义） | 69 测试服分层叠加基座 |
| `compose.pgvector.yaml` | 历史遗留 PostgreSQL + pgvector 覆盖编排（仅兼容旧环境回滚，生产已迁移至 MySQL/OceanBase） | 旧环境兼容/回滚 |
| `compose.qa.yaml` | 叠加 QA 服务（`qa-migrate --bootstrap-empty-faq`、`qa-worker`，并开启 `api` 的 `QA_ENABLED=true`） | 启用智能问答模块 |
| `compose.primary.yaml` | 叠加正式统一 API 入口（`preflight_ai.app.v07_api:create_app`）与结果投递 `sender` | 69 测试服主栈运行 |
| `compose.ingress.yaml` + `ingress.nginx.conf` | Nginx 同端口（默认 `18117`）同时承接 HTTP 与 HTTPS | 69 测试服双协议入口 |
| `compose.hiagent-mock.standalone.yaml` | 独立解耦的 HiAgent 2.6 模拟代理（端口 `18095`，创建共享网络 `nanhang-hiagent-net`） | 本地开发、69 测试服（无真实 HiAgent 时） |
| `compose.hiagent-net.yaml` | 将主栈 `worker` / `qa-worker` 接入 `nanhang-hiagent-net` | 与独立 `hiagent-mock` 联调时叠加 |
| `compose.console.yaml` | 离线统一测试控制台（端口 `18118`，覆盖 SOP/纪要、QA、AI 风险解读与 HiAgent 日志抽屉） | 本地开发与测试服可视化联调 |
| `compose.v08.yaml` | 隔离合成端到端验收专用编排（供 `evals/sop_review/v08_synthetic_e2e.py` 调用） | 自动化 E2E 验收 |

## 本地开发一键启停（单编排组，不自启动）

本地开发统一使用 `deploy/compose.local.yaml`（在 Docker Desktop 中只显示一个 `nanhang-local` 编排组，所有容器均配置 `restart: 'no'`，开机不会自动拉起，按需手动启停）：

```bash
# 手动启动（默认读取 .runtime/local-dev/，开放 18117 / 18118 / 18095）
docker compose -f deploy/compose.local.yaml up -d

# 用完停止
docker compose -f deploy/compose.local.yaml stop
```

## 测试服务器（`192.168.16.69`）分层拓扑

69 服务器保留 `restart: unless-stopped` 与独立的 `hiagent-mock` 生命周期，数据库已切换为 MySQL 8.0.39（`compose.mysql.yaml`）：
1. `/data/caoke/.nanhang-hiagent-mock/deploy.sh up -d`（使用 `deploy/compose.hiagent-mock.standalone.yaml`）
2. `/data/caoke/.nanhang-sop-v07/deploy.sh up -d`（叠加 `deploy/compose.{v07,mysql,qa,primary,ingress,hiagent-net,console}.yaml`）
