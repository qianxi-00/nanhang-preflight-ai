# 18117 联调复用 SOP 与问答入站凭证

**目标**：仅在测试机 18117，业务后端调用 SOP 和问答使用同一现有 SOP Bearer。出站回调、文件下载、入站 TLS 与数据库不变。

## 计划

- [x] 在统一 HTTP API 测试共享模式和默认关闭行为，验证旧 QA、无凭证和出站凭证不允许入站。先复现红灯。
- [x] 使用默认关闭的 `QA_SHARE_SOP_INGRESS_TOKEN` 明确复用现有 `SERVICE_TOKEN`。更新 QA 接口、运行说明、OpenAPI 描述和工作索引；不写入任何真实凭证。
- [x] 锁定依赖下 QA HTTP 测试 2 项通过，独立 PostgreSQL + 真实 DocReader 全量 586 项通过、0 跳过。离线 API 镜像部署和 18117 复测尚待完成；Compose 只重建 API，保留旧镜像和配置回滚。
- [x] 实测 18117 健康检查、SOP 查询、QA 联想、提问及同步鉴权；验证数据库和 Worker 无重建，不写入业务数据。2026-12-01 在 ingress 切换前后，用 HTTP 和 HTTPS 各测一遍：联想 无令牌/`SERVICE_TOKEN`/`QA_SERVICE_TOKEN`/`QA_PROVIDER_TOKEN` 为 `401/200/401/403`，SOP 查询 `200`（无令牌 `401`），两个同步入口的空操作项返回 `200` 和逐项 `error`（无令牌 `401`），已完成轮次的 SSE 重放逐帧一致。数据库总行数前后都是 11189，worker、sender、qa-worker 未重建。[发布记录](18117-release-20261201.md)

QA 分支当时未复测服务器，保留其[只读基线核验](qa-embedding-rerank.md#基线)作为历史记录；不能用旧检出和镜像替代上面的后续发布证据，也不代表当前生产状态。

## 本地验证

- TDD RED：共享开关打开、带现有 SOP 凭证访问 `POST /api/v1/qa/suggestions`，得到 `401`（期望 `200`）。
- GREEN：`uv run --no-env-file --locked pytest -q tests/test_qa_http.py` → `2 passed`。
- 完整：`bash .runtime/full-pg-regression.sh` → `586 passed in 86.86s`，输出包含隔离 pgvector 和 `127.0.0.1:15122` DocReader。
- 现有 SOP token 与部署前 `SERVICE_TOKEN` 的哈希比较匹配；本次只计划打开 QA 入站共享选项，不设置新 token。
