# v2.1.2 全仓安全加固、69 双环境对齐与内网生产交付包记录（2026-12-24）

## 目标与变更总览

面向生产上线前安全扫描与纵深防御要求，在 `v2.1.1`（`c56a152`）基线上完成全仓安全加固收口（4 笔提交 `12c857d`、`d0fd859`、`dc23b47`、`33c9798`，覆盖 53 个文件），经独立安全与集成复审（0 P0 / 0 P1 放行）后发布 **`v2.1.2`** 正式基线：

1. **核心算法 API、解析器、SSRF、日志与一体化进程加固（`12c857d`）**：
   - 关闭 `v07_api` OpenAPI/Swagger/ReDoc（`/openapi.json`、`/docs`、`/redoc` 统一返回 `404`）；通过 `SecurityHeadersMiddleware` 在 `v07_api`、`qa_api`、`risk_api` 全链路响应（含异常处理器）统一注入 `X-Content-Type-Options: nosniff`、`X-Frame-Options: DENY`、`Content-Security-Policy: default-src 'none'; frame-ancestors 'none'`、`Referrer-Policy: no-referrer` 与 `Cache-Control: no-store`。
   - `allinone.py` 增加 `--no-server-header`、端口合法性校验、健康检查禁重定向，并在单机回环模式下自动生成临时 32 字节高熵 `QA_PROVIDER_TOKEN`/`QA_FILE_TOKEN`（不污染 `CONSOLE_FILE_TOKEN`）。
   - 消除 `hiagent_model.py` / `qa_docreader.py` ReDoS 风险；为 DOCX 解析引入 stdlib expat 安全 XML 解析（阻断 `DOCTYPE`/实体扩展及 >128 层嵌套）与逻辑解压炸弹配额（`16M` 字符 / `20k` 表行 / `100k` 单元格），并隔离 `jieba` 私有 `0700` 缓存目录。
   - 加固 `qa_provider.py` SSRF 校验（解包 IPv4-mapped IPv6、封禁云元数据/链路本地/多播/非规范数值 IPv4 与多层百分号编码路径穿越）；增加 `RedactingFormatter` 覆盖 traceback/URL userinfo 与 CRLF 日志注入清洗；补充入站/出站 Token 复用 `503` 隔离校验、`TurnStreamHub`（`256` 总 / `8` 单轮 `429`）与批量同步 `<=500` 上限、Embedding/Rerank 流式限长读取、`config.yaml` 禁止 `project.auth_disabled: true` 与 DDL 标识符白名单校验。
2. **统一测试控制台 BFF、前端与模拟代理加固（`d0fd859`）**：
   - `tools/test_console` 与 `tools/hiagent_mock_proxy.py` 全面关闭 `/openapi.json`、`/docs`、`/redoc` 并设置 `server_header=False`；测试台全响应统一附加安全响应头与严格 CSP。
   - 非回环监听默认强制开启密码鉴权（fail-closed，`CONSOLE_ALLOW_ANONYMOUS` 默认 `false`），统一 UTF-8 字节 `hmac.compare_digest`、`X-Console-Passcode` 防爆破 `429` 限流与登录会话轮换。
   - 默认拒绝自定义目标覆盖（`X-Target-Url` / `X-Target-Asr-Url` 返回 `403 TARGET_NOT_ALLOWED`，需显式配置白名单）、禁止 TLS 降级、强化目标主机的非规范 IPv4/IPv6 与 DNS 解析校验。
   - 回调接口加固：配置密钥时强制 `±300s` 时间戳签名校验，未配置密钥时仅允许回环或已认证请求（非回环返回 `401 CALLBACK_AUTH_REQUIRED`），限制单条回调正文 `<=64 KiB`（`413 CALLBACK_TOO_LARGE`）与内存存储上限 `8 MiB`；`/files/{key}` 强制鉴权与 `attachment`/`sandbox`/`no-store`；前端 `web/api.mjs` 改为纯内存持有 Token 并在登出/`401` 时清空。
3. **内网生产编排、容器、运维脚本、手册与 CLI 工具加固（`dc23b47`、`33c9798`）**：
   - `deploy/intranet/docker-compose.yaml` 升级默认版本至 `v2.1.2`，增加 `cap_drop: ['ALL']`，彻底移除硬编码默认令牌（`SERVICE_TOKEN`/`CONSOLE_SOP_TOKEN` 必填、`QA_PROVIDER_TOKEN`/`QA_FILE_TOKEN` 留空由 `allinone.py` 运行时生成回环临时令牌），透传 `CONSOLE_ALLOW_ANONYMOUS`、`CONSOLE_ALLOWED_TARGET_ORIGINS`、`CONSOLE_CALLBACK_SECRET`。
   - `deploy/intranet/deploy.sh` 与 `pack_offline.sh`（纯 LF、`100755`）：`umask 077` 隔离、`VERSION`/`APP_IMAGE` 字符校验、CR/LF 拒绝、`SERVICE_TOKEN` 与 `CONSOLE_ACCESS_PASSWORD` 占位符阻断（`check` 告警、`up`/`upgrade` fail-closed）、`set_env_app_version()` 原子 `mktemp` 替换、`chown -hR`/`setfacl -R -P` 防符号链接穿越。
   - `Dockerfile` 与 `deploy/compose.{v07,primary,local,v08,ingress}.yaml` 全量追加 `--no-server-header`，`.dockerignore` 剔除 `tools/test_console/web_test.mjs`；加固 `tools/bug_triage/server_diag.py` SSH 选项注入与 `tools/prune_test_history.py` 脱敏异常输出；同步更新 `docs/deployment/intranet-production-deploy.md` 与遗留部署/容器测试。
4. **69 开发与测试环境滚动对齐 + 隔离生产模式实机冒烟**：
   - 69 开发环境（`nanhang-sop-dev`，`28117`/`28118`）与测试环境（`nanhang-sop-v07`，`18117`/`18118`）统一升级至 `nanhang-sop-primary:v2.1.2`（`sha256:92897e781092`），按用户确认在双侧 `console.env` 中配置 `CONSOLE_ALLOW_ANONYMOUS=true` 保持研发测试免密，同步 `tools/test_console`、`docs/静态SOP.json` 与 4 份 `--no-server-header` 编排文件并重载双侧 `ingress` Nginx（完整保留 `.bak-before-v212` 与 `releases/v2.1.1` 回滚备份）。
   - 在 69 上基于 `nanhang-preflight-ai:v2.1.2` 以 `--cap-drop ALL --security-opt no-new-privileges:true`、`CONSOLE_ALLOW_ANONYMOUS=false` 独立拉起临时 `allinone` 容器（`127.0.0.1:29117`/`29118`）完成生产模式安全实机冒烟，全部通过后彻底清理临时容器与目录。
5. **`v2.1.2` 内网生产离线交付包构建与 Share 交付（未分片开箱目录）**：
   - 目标路径：`\\192.168.16.99\Share\南航航前协作-内网部署包-v2.1.2\`（对应 69 归档 `/data/caoke/offline-releases/nanhang-preflight-ai-v2.1.2-offline`，总大小 `314M`，镜像 tar `328,281,088 B`）。
   - `.env` 静默沿用 `v2.1.1` 已验证的生产 OceanBase（`10.79.125.19:2883/ccpwicc`）、生产 HiAgent 调用信息与统一 `SERVICE_TOKEN`，按交付要求预置生产测试台访问密码（单引号包裹、纯 LF、UTF-8 无 BOM），并保持全部 7 项业务后端回调变量展开留空供现场填写（零明文密钥进入 Git、日志或文档）。

---

## 验证命令与结果

| 检查项 | 命令 | 结果 |
|---|---|---|
| 脚本语法、换行与可执行权限 | `bash -n deploy/intranet/deploy.sh deploy/intranet/pack_offline.sh` + `git ls-files --stage` | **PASS**（`deploy.sh` `29,411 B`、`pack_offline.sh` `25,326 B`，均 0 CR、纯 LF、`100755`） |
| 全仓 Python 单测门禁 | `.venv\Scripts\python.exe -m pytest -q --tb=short`（Git Bash 优先 PATH） | **`1504 passed, 36 skipped, 2 failed`**（仅 2 条 `v2.1.0` 既有未触及 `tests/test_qa_mysql_dialect.py` 断言；其余全部测试文件 **0 failed**） |
| 独立安全与部署定向复验 | `.venv\Scripts\python.exe -m pytest tests/test_security_{core,console}_v212.py tests/test_intranet_deploy_and_logging.py tests/test_v200_{fix2_opt,foundation}.py tests/test_v202_platform_and_deploy.py tests/test_bug_triage.py tests/test_prune_test_history.py tests/test_hiagent_mock_proxy.py -q` | **`246 passed, 0 failed`** |
| 控制台前端单测 | `node tools/test_console/web_test.mjs` | **`39 passed, 0 failed`** |
| 69 离线包构建、校验与 Compose 预检 | `bash deploy/intranet/pack_offline.sh --no-split --version v2.1.2 --out /data/caoke/offline-releases` + `sha256sum -c SHA256SUMS.txt` + `bash deploy.sh --env-file <tmp> --no-mkdir check` | **PASS**：镜像 `sha256:92897e781092`，`11/11 OK`（`314M`），`docker-compose.yaml` 渲染确认含 `cap_drop: [ALL]` 与 `no-new-privileges:true` |
| 69 双环境滚升与 4 端口扫描自检 | `/data/caoke/.nanhang-sop-{dev,v07}/deploy.sh up -d` + `nginx -s reload` + 4 端口 (`18117`/`18118`/`28117`/`28118`) 探活、头校验与容器文件哈希对比 | **PASS**：12 容器全部 `running/healthy`、`restarts=0`、`0` Traceback；4 端口 `/healthz=200`、`/openapi.json`/`/docs`/`/redoc=404`、无 `Server: uvicorn`、`X-Content-Type-Options`/`X-Frame-Options`/`CSP`/`Referrer-Policy` 齐全；`18117` (`43 FAQ, 8 doc`) 与 `28117` (`26 FAQ, 2 doc`) `ready=true`；`18118`/`28118` 保持免密可用；`turns.py` / `logging_setup.py` / `asgi_auth.py` / `server.py` / `api.mjs` 在 `v07` 与 `dev` 容器间 SHA-256 100% 字节一致 |
| 69 隔离生产模式 `allinone` 实机冒烟 | `docker run --cap-drop ALL --security-opt no-new-privileges:true ... nanhang-preflight-ai:v2.1.2 python -m preflight_ai.app.allinone` (`127.0.0.1:29117`/`29118`) | **PASS**：`16s` healthy，UID `10001`、`CapEff=0000000000000000`、`0` Traceback；两端口无 `Server` 头、OpenAPI/docs/redoc `404`、安全头齐全；`29117` 未鉴权 `401` / Bearer `200`；`29118` 未登录 `401`、错密 `401`、正密登录 `200` 且 Cookie 生效、`X-Target-Url: http://169.254.169.254` `403 TARGET_NOT_ALLOWED`、非回环回调 `401 CALLBACK_AUTH_REQUIRED`、>64KB 回调 `413 CALLBACK_TOO_LARGE`；临时容器与目录已彻底清除 |
| Share 生产包完整性与脱敏 `.env` 审计 | PowerShell `Get-FileHash -Algorithm SHA256` 比对 `SHA256SUMS.txt` + `.env` / `deploy.sh` 字节与脱敏核验 | **PASS**：`11/11 OK`，`.env`（`9,618 B`）与 `deploy.sh`（`29,411 B`）均 0 CR、无 BOM；`APP_VERSION=v2.1.2`、`DATABASE_URL` 指向 `10.79.125.19:2883/ccpwicc`、0 活跃占位符、`SERVICE_TOKEN` / `HIAGENT_API_KEY` / `CONSOLE_ACCESS_PASSWORD` 均已就绪、7 项业务回调展开留空 |

---

## 未验证项与下一步

1. **内网生产现场上线（待运维执行）**：
   - 将 Share 上 `\\192.168.16.99\Share\南航航前协作-内网部署包-v2.1.2\` 拷入生产宿主机，在 `.env` 中补填生产业务后端回调地址与 Token（`SOP_RESULT_*`、`QA_PROVIDER_*`、`QA_FILE_*`）；
   - 若从 `v2.0.2` 升级：按 `DEPLOY_README.md` 第 5.3.2 节先停旧容器（严禁加 `-v`）→ 在生产库执行 `sql/drop_legacy_21_tables.sql` 清理 21 张旧表 → `bash deploy.sh --no-mkdir load ./images && bash deploy.sh --no-mkdir up` 自动建齐 21 张 `icc_ai_*` 规范表并重新同步知识手册与 FAQ；
   - 若从 `v2.1.1` 升级：可直接执行 `bash deploy.sh --no-mkdir upgrade --sync-config <新包目录> v2.1.2`（需提前在既有 `.env` 中补充 `CONSOLE_ACCESS_PASSWORD`）；
   - 建议上线后按内网合规要求定期轮换生产 `SERVICE_TOKEN` 与 `CONSOLE_ACCESS_PASSWORD`，并评估是否关闭生产环境测试控制台（`CONSOLE_ENABLED=false`）。
2. **外部跟踪项**：持续跟进 GitLab `#6`（业务后端删除同步延迟与 `sync_status` 回写修复），以及 2 条历史遗留 `tests/test_qa_mysql_dialect.py` 断言清理与 `pymupdf`（AGPL-3.0）正式商业授权确认。
