# v2.1.1 全量基线统一、69 双环境对齐、Issue 闭环与内网生产交付包记录（2026-12-23）

## 目标与变更总览

将 `v2.0.2` 以来跨会话累积的 4 批核心成果（`v2.1.0` 21 张 `icc_ai_*` 表规范整改、`e38f6f1` 北京时间全链路固化、`78f814a` 统一测试控制台离线 ASR 与原型对齐 SOP 规则编辑器、`300b4fd`/`4533909` 智能问答无向量方案 B FAQ 路由与跨会话稳定修复）统一收口为 **`v2.1.1`** 正式基线，完成：

1. **内网 GitLab Issue 闭环**：同步关闭 `#1`（`20261211_03`）、`#2`（`20261211_04`）、`#3`（`20261215_13`，`fix:verified`）、`#4`（`20261216_14`，`fix:verified`）、`#5`（`20261218_38`，`fix:verified`）；`#6`（`20261218_44`，`triage:non-algo` 业务后端同步延迟）保持打开跟进。
2. **内网生产编排与 `.env` 回调补齐（`b548866`）**：
   - 更新 `deploy/intranet/docker-compose.yaml`、`deploy/intranet/.env.example`、`deploy/intranet/pack_offline.sh`、`deploy/intranet/deploy.sh` 默认版本至 `v2.1.1`。
   - 展开并补全全部 7 项业务后端回调变量（`SOP_RESULT_URL` / `SOP_RESULT_TOKEN` / `SOP_RESULT_ALLOW_HTTP_URLS` / `QA_PROVIDER_BASE_URL` / `QA_PROVIDER_TOKEN` / `QA_FILE_ORIGIN` / `QA_FILE_TOKEN`），新增可选非必填透传（`SOP_RESULT_CA_FILE`、`SOP_RESULT_SUCCESS_CODES`、`QA_PROVIDER_CA_FILE`、`CONSOLE_ASR_BASE_URL`、`CONSOLE_ASR_HOTWORD_ID`），并将 `CONSOLE_FILE_TOKEN` 与 `QA_FILE_TOKEN` 解耦，避免多源白名单下本机测试台回源 401。
   - 扩写 `docs/deployment/intranet-production-deploy.md`（同步输出为包内 `DEPLOY_README.md`）：新增第 0 节 `v2.0.2 → v2.1.1` 变更总览与升级路线图、第 3.3 节双向鉴权与回调详解、第 5.3.2 节正文直接嵌入的 21 张旧表删前核对 / 子表到父表 `DROP TABLE IF EXISTS` / 删后 0 行复核 / 新版 21 张 `icc_ai_*` 表与 0 外键核验完整 SQL，以及第 4.2 节上线验收清单。
3. **69 开发与测试环境拉齐至同一基线（`nanhang-sop-primary:v2.1.1`）**：
   - 将 69 开发环境（`nanhang-sop-dev`，`28117`/`28118`）与测试环境（`nanhang-sop-v07`，`18117`/`18118`）统一滚动切换至同一镜像 `nanhang-sop-primary:v2.1.1`（`sha256:ae2a5ba7be89`），并同步双侧 `tools/test_console` 与 `docs/静态SOP.json` 挂载（保留回滚备份 `deploy.env.bak-before-v211`、`releases/4533909`、`deploy.sh.bak-4533909` 与 `test_console.bak-before-v211`）。
4. **`v2.1.1` 生产离线交付包构建与 Share 交付（未分片开箱目录）**：
   - 目标路径：`\\192.168.16.99\Share\南航航前协作-内网部署包-v2.1.1\`（对应 69 归档 `/data/caoke/offline-releases/nanhang-preflight-ai-v2.1.1-offline`，总大小 `314 MiB`，镜像 tar `328,301,568 B`）。
   - `.env` 已静默沿用 `v2.1.0` 生产包中验证通过的生产 OceanBase（`10.79.125.19:2883/ccpwicc`）、生产 HiAgent 调用信息与统一 `SERVICE_TOKEN`，并展开 7 项业务后端回调变量留空供现场手动填写（零明文密钥入 Git 或日志）。

---

## 验证命令与结果

| 检查项 | 命令 | 结果 |
|---|---|---|
| 脚本语法与可执行权限 | `bash -n deploy/intranet/deploy.sh deploy/intranet/pack_offline.sh` + `git ls-files --stage` | **PASS**（`100755`，纯 LF） |
| 离线部署契约 + 数据库合规 + QA 核心回归 | `.venv\Scripts\python.exe -m pytest tests/test_intranet_deploy_and_logging.py tests/test_db_spec_compliance.py tests/test_qa_bugfix_issues_3_4.py -q` | **`35 passed, 0 failed`** |
| 控制台前端单测 | `node tools/test_console/web_test.mjs` | **`38 passed, 0 failed`** |
| 69 双环境容器健康与代码一致性 | `docker ps` + `/healthz` + `/api/v1/qa/readiness` + 容器内核心文件 SHA-256 对比 | **PASS**：双环境均 `nanhang-sop-primary:v2.1.1`（`ae2a5ba7be89`），`18117`/`18118`/`28117`/`28118` 均 `200`，`TEST ready=true (43 FAQ, 8 doc)`、`DEV ready=true (26 FAQ, 2 doc)`，`turns.py`/`knowledge.py`/`text_utils.py`/`server.py`/`meeting.mjs`/`asr_client.py` 哈希 100% 一致 |
| 离线包 Compose 渲染预检 | `bash deploy.sh --no-mkdir check`（69 实机） | **PASS**（`docker-compose.yaml 校验通过`） |
| Share 交付包完整性与换行校验 | `Get-FileHash -Algorithm SHA256` 逐文件比对 `SHA256SUMS.txt` + LF 检查 | **PASS**（`11/11 OK`，`deploy.sh` 与 `.env` 纯 LF，`.env` 脱敏核对无占位符） |

---

## 未验证项与下一步

1. **内网生产现场上线（待运维执行）**：
   - 现场在 `\\192.168.16.99\Share\南航航前协作-内网部署包-v2.1.1\.env` 补填生产业务后端回调地址与 Token（`SOP_RESULT_*`、`QA_PROVIDER_*`、`QA_FILE_*`）；
   - 按 `DEPLOY_README.md` 第 5.3.2 节停旧 `v2.0.2` 容器 → 在生产库执行 `sql/drop_legacy_21_tables.sql` 清理 21 张无前缀旧表 → `bash deploy.sh --no-mkdir load ./images && bash deploy.sh --no-mkdir up` 自动建齐 21 张 `icc_ai_*` 表 → 核验 `COUNT(*)=21` 并重新同步生产知识手册与 FAQ。
2. **外部跟踪项**：跟进 GitLab `#6`（腾讯文档第 45 行 `20261218_44`）业务后端删除同步延迟与 `sync_status` 回写修复，以及腾讯文档 2026-12-23 新增未分派单据是否涉及算法模块。
