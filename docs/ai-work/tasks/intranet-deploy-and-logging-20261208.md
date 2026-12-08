# 内网双容器离线部署形态、全链路日志增强与生产部署测试手册（2026-12-08）

## 目标与确认边界
1. 采用 **方案 B（双容器私有闭环）**：1 个一体化应用容器（`app`）+ 1 个不暴露任何宿主机端口的私有 PostgreSQL 16 容器（`postgres`，宿主机挂载 `${DATA_DIR}/pgdata` 确保更新零数据丢失）。
2. 保留前台测试控制台，无 Nginx，应用容器直接暴露可配置 HTTP 端口（默认 `CONSOLE_PORT=18118`、`API_PORT=18117`）。
3. 生产全部模型能力统一走 HiAgent 工作流（默认 `https://test-agent.csair.com/api/proxy/api/v1` / `nanhang-preflight-ai`，Key 通过构建/部署 `.env` 注入，不入 Git）；QA 保持纯关键词检索（无外部向量模型依赖）。
4. SOP / QA / AI 风险解读三模块统一共用单个项目级 `SERVICE_TOKEN`（默认 `NH-Preflight-AI-2026`），并提供可选 `AUTH_DISABLED=true` 一键关闭开关。
5. 补齐统一日志基础设施（宿主机滚动落盘 + 毫秒时间戳 + 密钥自动脱敏）与全模块高信号排查日志，并交付完整内网生产部署与前台验收手册（目录与路径全部参数化交由运维自主决定）。

## 改动清单
- **统一日志与鉴权**：
  - 新增 `src/preflight_ai/platform/logging_setup.py`：支持 `LOG_DIR`/`LOG_LEVEL`/`LOG_MAX_BYTES`/`LOG_BACKUP_COUNT`、stdout + 按服务滚动文件落盘（20MB×10）、自动脱敏 Bearer/Apikey/password/PG DSN 凭据与不可写目录安全回退。
  - 更新 `src/preflight_ai/platform/config.py`：新增 `auth_disabled: bool = False`（环境变量 `AUTH_DISABLED` / YAML `project.auth_disabled`）。
  - 更新 `src/preflight_ai/app/{v07_api,qa_api,risk_api,v07_worker,qa_worker,v08_sender}.py`、`src/preflight_ai/modules/qa/{turns,knowledge}.py`、`tools/test_console/__main__.py`：全面接入 `configure_logging`，补齐启动摘要、鉴权拒绝原因、校验报错字段、QA HTTP/SSE 生命周期、QA 问答与文档入库耗时、SOP 任务耗时/meeting_id 与 Sender 投递结果日志，并在 SOP/QA/Risk 三模块接入 `auth_disabled`。
- **单容器一体化监管与镜像**：
  - 新增 `src/preflight_ai/app/allinone.py`：纯标准库轻量进程监管（启动等库 + 幂等迁移 + 拉起并守护 `api`/`worker`/`qa-worker`/`test-console`/可选 `sender` + 优雅 `SIGTERM` 传递 + `--healthcheck` 联合探活）。
  - 更新 `Dockerfile` 与 `.dockerignore`：纳入 `tools/test_console` 与 `docs/静态SOP.json`，实现单镜像自包含运行且不破坏既有 69 / 本地编排。
- **内网双容器编排、参数化脚本与完整部署手册**：
  - 新增 `deploy/intranet/{config.prod.yaml,docker-compose.yaml,.env.example,deploy.sh,pack_offline.sh}`，更新 `deploy/README.md`。
  - 新增 `docs/deployment/intranet-production-deploy.md`（覆盖目录规划、离线打包、全手工与脚本部署、前台控制台三模块实测步骤、API 鉴权烟雾、分模块日志排障与零数据丢失升级/回滚）。
- **测试**：
  - 新增 `tests/test_intranet_deploy_and_logging.py`（6 项专项测试覆盖日志脱敏、滚动写盘、`config.prod.yaml`、三模块统一 Token 与 `AUTH_DISABLED`、`allinone` 进程启停策略与双容器 Compose 安全约束）。

## 验证结果
- 全量 `pytest tests/` 回归：先跑全量 `1237 passed, 1 failed, 26 skipped`（仅 `test_qa_knowledge.py` 日志条数断言），修复后重跑全部 QA + 内网专项套件 **`301 passed, 6 skipped, 0 failed`**（含 `tests/test_intranet_deploy_and_logging.py` 6/6 通过）
- `node --test tools/test_console/web_test.mjs`：**20 passed, 0 failed**
- `bash -n deploy/intranet/deploy.sh deploy/intranet/pack_offline.sh`：**PASS**
- `docker compose --env-file deploy/intranet/.env.example -f deploy/intranet/docker-compose.yaml config -q`：**PASS**
