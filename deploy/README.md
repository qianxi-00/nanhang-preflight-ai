# Docker Compose 编排说明

本目录集中管理所有 Docker Compose 分层编排文件与 Nginx 入口配置。所有相对路径均以 `deploy/` 为基准指向仓库根目录（`..`）。

## 文件清单

| 文件 | 角色 | 适用场景 |
|---|---|---|
| `compose.local.yaml` | **本地开发一体化编排**（单项目 `nanhang-local`，含 PG / API / Worker / Sender / QA / Ingress / HiAgent Mock / Test Console，全部 `restart: 'no'` 不自启动） | **本机日常开发（推荐）** |
| `compose.v07.yaml` | 主栈底座（`postgres`、`migrate`、`api`、`worker`） | 69 测试服、生产基座 |
| `compose.pgvector.yaml` | 将 `postgres` 切换为 `pgvector/pgvector:0.8.2-pg16` 并绑定命名卷 `nanhang-sop-v07_pgvector_data` | 69 测试服与带 pgvector 扩展的环境 |
| `compose.qa.yaml` | 叠加 QA 服务（`qa-migrate`、`qa-worker`，并开启 `api` 的 `QA_ENABLED=true`） | 启用智能问答模块 |
| `compose.primary.yaml` | 叠加正式 V0.8 镜像入口（`sop_primary`）与结果投递 `sender` | 主栈正式运行 |
| `compose.ingress.yaml` + `ingress.nginx.conf` | Nginx 同端口（默认 `18117`）同时承接 HTTP 与 HTTPS | 69 测试服与双协议入口 |
| `compose.hiagent-mock.standalone.yaml` | 独立解耦的 HiAgent 2.6 模拟代理（端口 `18095`，创建共享网络 `nanhang-hiagent-net`） | 本地开发、69 测试服（无真实 HiAgent 时） |
| `compose.hiagent-net.yaml` | 将主栈 `worker` / `qa-worker` 接入 `nanhang-hiagent-net` | 与独立 `hiagent-mock` 联调时叠加 |
| `compose.console.yaml` | 离线统一测试控制台（端口 `18118`，覆盖 SOP/纪要、QA 与 HiAgent 日志抽屉） | 本地开发与测试服可视化联调 |
| `compose.v08.yaml` | 隔离合成端到端验收专用编排（供 `evals/sop_review/v08_synthetic_e2e.py` 调用） | 自动化 E2E 验收 |
| `intranet/` | **内网生产双容器离线部署包**（一体化 `app` 容器 + 无对外端口私有 `postgres` + 参数化运维/打包脚本） | **内网生产环境交付（详见 `docs/deployment/intranet-production-deploy.md`）** |

## 本地开发一键启停（单编排组，不自启动）

本地开发统一使用 `deploy/compose.local.yaml`（在 Docker Desktop 中只显示一个 `nanhang-local` 编排组，所有容器均配置 `restart: 'no'`，开机不会自动拉起，按需手动启停）：

```bash
# 手动启动（默认读取 .runtime/local-dev/，开放 18117 / 18118 / 18095）
docker compose -f deploy/compose.local.yaml up -d

# 用完停止
docker compose -f deploy/compose.local.yaml stop
```

## 测试服务器（`192.168.16.69`）分层拓扑

69 服务器保留 `restart: unless-stopped` 与独立的 `hiagent-mock` 生命周期：
1. `/data/caoke/.nanhang-hiagent-mock/deploy.sh up -d`（使用 `deploy/compose.hiagent-mock.standalone.yaml`）
2. `/data/caoke/.nanhang-sop-v07/deploy.sh up -d`（叠加 `deploy/compose.{v07,pgvector,qa,primary,ingress,hiagent-net,console}.yaml`）
