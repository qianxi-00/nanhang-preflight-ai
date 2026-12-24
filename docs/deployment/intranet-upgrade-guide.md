# 南航航前协作 AI 平台 — `v2.1.2` 内网升级与部署指南

> 本指南只写现场实际要做的事：**从 `v2.0.2` 或 `v2.1.0`/`v2.1.1` 升级到 `v2.1.2`**，以及**数据库旧表处理**。
> 完整参数字典、首次 DBA 建库授权、可选向量模型配置等参考资料见 `docs/intranet-production-deploy.md`。

---

## 先判断你的升级路径

| 现场当前版本 | 是否需要处理数据库 | 操作章节 |
|---|---|---|
| **`v2.0.2`**（库里是无前缀旧表 `sop_v07_*` / `qa_*`） | **必须先删旧 21 张算法表**（不碰任何业务 `icc_*` 表） | 看 **第一部分** |
| **`v2.1.0` / `v2.1.1`**（库里已是 21 张 `icc_ai_*` 表） | **不用动数据库**，直接原地升级镜像 | 看 **第二部分** |

> **`v2.1.2` 升级注意**：已彻底关闭 `/openapi.json`、`/docs`、`/redoc` 与 `Server: uvicorn` 指纹，并启用 `18118` 测试控制台强制登录密码（`.env` 中必填 `CONSOLE_ACCESS_PASSWORD`，本交付包 `.env` 已预填好）。

---

## 一、从 `v2.0.2` 升级到 `v2.1.2`（需清旧 21 张表）

### 第 1 步：停旧版 `v2.0.2` 容器（防止旧进程写入或重建旧表）

```bash
cd /opt/原v2.0.2部署目录
# 严禁加 -v，保留原配置与 console 数据
bash deploy.sh --no-mkdir down
```

### 第 2 步：在生产库（`ccpwicc`）清理 21 张不规范旧算法表

> **说明**：下方 SQL **只删 21 张无前缀旧算法表，绝不触碰 Java 业务后端任何 `icc_*` 表**；完整文件也保存在本包 `sql/drop_legacy_21_tables.sql`。
> 如某环境需要保留旧算法历史数据（不想清空），请跳过删表，改为停服状态下执行：`docker compose --env-file .env -f docker-compose.yaml run --rm --no-deps --entrypoint python app -m tools.migrate_tables_to_icc_ai` 对账通过后再加 `--verify-only --drop-old`。

**2.1 删前只读核对**（确认只命中旧算法表）：
```sql
SELECT table_schema, table_name, table_rows
FROM information_schema.tables
WHERE table_schema = DATABASE()
  AND table_name IN (
    'sop_v07_meetings','sop_v07_segments','sop_v07_batches','sop_v07_tasks',
    'sop_v07_artifacts','sop_v07_attempts','sop_v08_outbox',
    'qa_index_documents','qa_index_versions','qa_index_chunks','qa_index_postings',
    'qa_index_outbox','qa_faq_snapshots','qa_faq_head','qa_faq_current',
    'qa_sessions','qa_index_snapshots','qa_turns','qa_sync_heads',
    'qa_sync_receipts','risk_interpretation_runs'
  )
ORDER BY table_name;
```

**2.2 按子表 → 父表顺序删除 21 张旧算法表**：
```sql
-- SOP 审查与纪要（7 张）
DROP TABLE IF EXISTS `sop_v08_outbox`;
DROP TABLE IF EXISTS `sop_v07_attempts`;
DROP TABLE IF EXISTS `sop_v07_artifacts`;
DROP TABLE IF EXISTS `sop_v07_tasks`;
DROP TABLE IF EXISTS `sop_v07_batches`;
DROP TABLE IF EXISTS `sop_v07_segments`;
DROP TABLE IF EXISTS `sop_v07_meetings`;

-- 智能问答与知识库（13 张）
DROP TABLE IF EXISTS `qa_index_postings`;
DROP TABLE IF EXISTS `qa_index_chunks`;
DROP TABLE IF EXISTS `qa_index_outbox`;
DROP TABLE IF EXISTS `qa_index_versions`;
DROP TABLE IF EXISTS `qa_index_documents`;
DROP TABLE IF EXISTS `qa_turns`;
DROP TABLE IF EXISTS `qa_faq_head`;
DROP TABLE IF EXISTS `qa_sessions`;
DROP TABLE IF EXISTS `qa_faq_snapshots`;
DROP TABLE IF EXISTS `qa_faq_current`;
DROP TABLE IF EXISTS `qa_index_snapshots`;
DROP TABLE IF EXISTS `qa_sync_receipts`;
DROP TABLE IF EXISTS `qa_sync_heads`;

-- AI 风险解读（1 张）
DROP TABLE IF EXISTS `risk_interpretation_runs`;
```

**2.3 删后复核**（预期返回 **0 行**）：
```sql
SELECT table_name FROM information_schema.tables
WHERE table_schema = DATABASE()
  AND table_name IN (
    'sop_v07_meetings','sop_v07_segments','sop_v07_batches','sop_v07_tasks',
    'sop_v07_artifacts','sop_v07_attempts','sop_v08_outbox',
    'qa_index_documents','qa_index_versions','qa_index_chunks','qa_index_postings',
    'qa_index_outbox','qa_faq_snapshots','qa_faq_head','qa_faq_current',
    'qa_sessions','qa_index_snapshots','qa_turns','qa_sync_heads',
    'qa_sync_receipts','risk_interpretation_runs'
  );
```

### 第 3 步：进入新包目录，核对 `.env` 并启动 `v2.1.2`

```bash
cd /opt/南航航前协作-内网部署包-v2.1.2

# 1. 校验交付包文件完整性
sha256sum -c SHA256SUMS.txt

# 2. 编辑 .env（OceanBase/HiAgent/SERVICE_TOKEN/18118密码已预填，只需补填 7 项业务后端回调，见第三部分）
vi .env
chmod 600 .env

# 3. 准备宿主机数据与日志目录（UID 10001 可写）
mkdir -p data/console logs
chown -hR 10001:10001 data/console logs

# 4. 预检 -> 导入镜像 -> 启动（自动幂等建齐 21 张 icc_ai_* 规范表）
bash deploy.sh --no-mkdir check
bash deploy.sh --no-mkdir load ./images
bash deploy.sh --no-mkdir up
```

### 第 4 步：核验 21 张新表已建齐并重同步知识库

```sql
-- 预期返回 21
SELECT COUNT(*) AS icc_ai_table_count
FROM information_schema.tables
WHERE table_schema = DATABASE() AND table_name LIKE 'icc_ai_%';
```

> **清表升级后必做**：启动完成后，请在业务管理后台**重新触发一次生产知识文档与标准 QA（FAQ）全量同步**，再执行第四部分验活。

---

## 二、从 `v2.1.0` / `v2.1.1` 升级到 `v2.1.2`（不用删表，原地平滑升级）

数据库已是 21 张 `icc_ai_*` 表，**无需任何 SQL 操作**：

```bash
# 假设新包已拷至 /tmp/南航航前协作-内网部署包-v2.1.2
cd /opt/现有v2.1.x部署目录

# 1. 备份现有 .env 与 deploy.sh，并替换新版 deploy.sh
cp -p .env ".env.bak.$(date +%Y%m%d-%H%M%S)"
cp -p deploy.sh "deploy.sh.bak.$(date +%Y%m%d-%H%M%S)"
cp /tmp/南航航前协作-内网部署包-v2.1.2/deploy.sh deploy.sh
chmod 0755 deploy.sh

# 2. v2.1.2 开启 18118 必填 CONSOLE_ACCESS_PASSWORD（若原 .env 里为空，请先补填一行，如：CONSOLE_ACCESS_PASSWORD='你的密码'）
vi .env
chmod 600 .env

# 3. 一步无损升级（自动同步 compose/config、绝不覆盖 .env，启动失败自动回滚）
bash deploy.sh --no-mkdir upgrade --sync-config /tmp/南航航前协作-内网部署包-v2.1.2 v2.1.2
```

---

## 三、`.env` 关键配置速查

| 分类 | 变量名 | 当前状态 / 填写要求 |
|---|---|---|
| **已预填（核对即可）** | `DATABASE_URL`、`HIAGENT_BASE_URL`、`HIAGENT_API_KEY`、`HIAGENT_USER_ID`、`SERVICE_TOKEN`、`CONSOLE_ACCESS_PASSWORD` | 交付包 `.env` 已预填好；如现场需要换密码或轮换 Token 直接修改即可（含 `@`/`$` 等特殊字符时用单引号包裹） |
| **SOP/纪要回调（3 项）** | `SOP_RESULT_URL`<br>`SOP_RESULT_TOKEN`<br>`SOP_RESULT_ALLOW_HTTP_URLS` | `SOP_RESULT_URL` 填**完整路径**（如 `http://10.x.x.x:8088/api/v1/sop-provider/task-results`）；<br>`SOP_RESULT_TOKEN` **不可与 `SERVICE_TOKEN` 相同**；<br>明文 `http://` 时把同一完整 URL 原样填入 `SOP_RESULT_ALLOW_HTTP_URLS` |
| **QA 回调与下载（4 项）** | `QA_PROVIDER_BASE_URL`<br>`QA_PROVIDER_TOKEN`<br>`QA_FILE_ORIGIN`<br>`QA_FILE_TOKEN` | `QA_PROVIDER_BASE_URL` **只填 `协议://IP:端口`**（不要带路径）；<br>`QA_FILE_ORIGIN` 填允许下载源，业务后端放第 1 位（如 `http://10.x.x.x:8088,http://127.0.0.1:18118`） |

> **改完 `.env` 或 `config.prod.yaml` 必须用下面命令重启（切勿用 `docker restart`，不会重读 `.env`）**：
> ```bash
> bash deploy.sh --no-mkdir restart
> ```

---

## 四、上线 30 秒验活

```bash
# 1. 容器状态与健康检查
bash deploy.sh status

# 2. 漏扫修复核验：/openapi.json、/docs、/redoc 均应返回 404，且响应头无 Server: uvicorn
curl --noproxy '*' -i http://127.0.0.1:${API_PORT:-18117}/openapi.json | head -n 12
curl --noproxy '*' -i http://127.0.0.1:${CONSOLE_PORT:-18118}/openapi.json | head -n 12

# 3. 核对 QA 就绪度（替换 <SERVICE_TOKEN>；预期 ready=true）
curl --noproxy '*' -fsS -H "Authorization: Bearer <SERVICE_TOKEN>" \
  http://127.0.0.1:${API_PORT:-18117}/api/v1/qa/readiness && echo ""

# 4. 核对日志无报错堆栈
grep -rn "Traceback" "${LOG_DIR:-./logs}/" || echo "0 Traceback OK"
```

最后浏览器打开 `http://<服务器IP>:18118`，输入 `.env` 中设置的 `CONSOLE_ACCESS_PASSWORD` 登录，确认三模块正常即可。
