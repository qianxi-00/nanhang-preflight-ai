# Docker Compose 编排说明

本目录集中管理所有 Docker Compose 分层编排文件与 Nginx 入口配置。所有相对路径均以 `deploy/` 为基准指向仓库根目录（`..`）。

## 文件清单

| 文件 | 角色 | 适用场景 |
|---|---|---|
| `compose.v07.yaml` | 主栈底座（`postgres`、`migrate`、`api`、`worker`） | 本地开发、69 测试服、生产基座 |
| `compose.pgvector.yaml` | 将 `postgres` 切换为 `pgvector/pgvector:0.8.2-pg16` 并绑定命名卷 `nanhang-sop-v07_pgvector_data` | 69 测试服与带 pgvector 扩展的环境 |
| `compose.qa.yaml` | 叠加 QA 服务（`qa-migrate`、`qa-worker`，并开启 `api` 的 `QA_ENABLED=true`） | 启用智能问答模块 |
| `compose.primary.yaml` | 叠加正式 V0.8 镜像入口（`sop_primary`）与结果投递 `sender` | 主栈正式运行 |
| `compose.ingress.yaml` + `ingress.nginx.conf` | Nginx 同端口（默认 `18117`）同时承接 HTTP 与 HTTPS | 69 测试服与双协议入口 |
| `compose.hiagent-mock.standalone.yaml` | 独立解耦的 HiAgent 2.6 模拟代理（端口 `18095`，创建共享网络 `nanhang-hiagent-net`） | 本地开发、69 测试服（无真实 HiAgent 时） |
| `compose.hiagent-net.yaml` | 将主栈 `worker` / `qa-worker` 接入 `nanhang-hiagent-net` | 与独立 `hiagent-mock` 联调时叠加 |
| `compose.console.yaml` | 离线统一测试控制台（端口 `18118`，覆盖 SOP/纪要、QA 与 HiAgent 日志抽屉） | 本地开发与测试服可视化联调 |
| `compose.v08.yaml` | 隔离合成端到端验收专用编排（供 `evals/sop_review/v08_synthetic_e2e.py` 调用） | 自动化 E2E 验收 |

## 本地推荐启动顺序（三容器解耦拓扑）

1. **启动独立 HiAgent 模拟代理**（只需启动一次，与主栈生命周期解耦）：
   ```bash
   docker compose -f deploy/compose.hiagent-mock.standalone.yaml up -d
   ```
2. **启动主栈 + 统一测试控制台**（按需指定 `SOP_V07_RUNTIME_DIR` 等环境变量）：
   ```bash
   docker compose \
     -f deploy/compose.v07.yaml \
     -f deploy/compose.qa.yaml \
     -f deploy/compose.primary.yaml \
     -f deploy/compose.hiagent-net.yaml \
     -f deploy/compose.console.yaml up -d
   ```

## 测试服务器（`192.168.16.69`）升级提醒

编排文件已从仓库根目录统一迁入 `deploy/`。69 服务器下次更新代码检出前，请同步把 `/data/caoke/.nanhang-sop-v07/deploy.sh` 中的 `-f compose.*.yaml` 改为 `-f deploy/compose.*.yaml`。
