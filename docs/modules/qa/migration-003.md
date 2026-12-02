# QA 0.8.0 编号迁移 003

`tools.qa_migrate` 把一份 0.7.3 QA 库与同一业务时点的全量清单对齐。请从**仓库根目录**运行。现有运行镜像未打包 `tools/` 和 `migrations/`。首次从空库接收 0.8.0 推送使用 `tools.qa_confirm_faq`，已有 0.7.3 数据使用下述 003 入口。

## 准备清单

双方约定业务时点，将后续增量留在业务 outbox，分别备份并验证可恢复性。以下示例假设已有 `.runtime/qa-073-copy.db` 临时副本。`inventory` 只读盘点快照、文件版本、检索指针、轮次、作业和回调。输出含业务内容，按备份的访问范围保存。

```powershell
uv run --locked python -m tools.qa_migrate inventory --sqlite-copy .runtime/qa-073-copy.db
```

将双方核准的 JSON 清单放在 `.runtime/qa-cutoff.json`。下例展示一个非数字历史 FAQ 版本和一份此前未入库的文件。

```json
{
  "cutoff": "demo-export-17",
  "file_origin": "https://files.example",
  "history": {
    "faq": {"f": {"spring": {"faq_id": "f", "version": "spring", "question": "在哪里？", "answer": "原答案"}}},
    "document": {}
  },
  "faqs": [{"faq_id": "f", "create_version": "v1", "question": "在哪里？", "answer": "新答案", "enabled": true}],
  "documents": [{"document_id": "d", "create_version": "v1", "file_name": "演示.pdf", "file_url": "https://files.example/d/1", "category": "手册", "enabled": false}],
  "retired": {"faq": [], "document": []}
}
```

- `history` 与 `inventory` 的同名字段逐项匹配。保留旧 FAQ 的完整内容和版本原值，保留各文件版本原件的名称、固定 URL 和摘要。启用、停用项都要列在现行清单中。业务确认已删除的旧 ID 才能列入 `retired`。漏列旧 ID 会阻止迁移。
- `create_version` 等于该 ID 历史数字版本、最新版本和旧停用水位的最大值加一。新 ID 从 `v1` 开始。`enabled` 必须是布尔值。为启用项再预留紧邻的 `enable` 版本。后续增量从最终操作版本的下一号起送。
- 复用旧索引时在文件条目增加 `reuse_version` 和 `sha256`，摘要为 64 位小写十六进制。工具核对固定 URL、原件摘要和后缀。成功索引还须有切片。匹配的在途作业可按原内容版本恢复。新原件按新内容版本入队，旧未结作业被替换后清除租约。旧 outbox 的载荷、送达状态、重试次数和租约逐项保留。
- `plan`、`apply` 和 `reconcile` 均要求当前进程的 `QA_FILE_ORIGIN` 与清单 `file_origin` 指向同一 HTTP 或 HTTPS 源，避免对账通过后 Worker 因运行配置不符而无法下载。以下合成示例运行前可设置 `$env:QA_FILE_ORIGIN = 'https://files.example'`；真实目标使用部署维护者确认的配置。`inventory` 不需要该变量。

## 计划、应用和对账

1. 停止旧 FAQ 写入、旧文档接口及 worker，暂停新推送出队。用 `plan` 查看每个 ID 的水位、创建版本、最终操作版本、内容版本、可见版本和拟执行动作。与业务核对后保存 `confirmation`。它绑定具体目标、基线和整份清单。

```powershell
uv run --locked python -m tools.qa_migrate plan --sqlite-copy .runtime/qa-073-copy.db --manifest .runtime/qa-cutoff.json
```

2. 确认停写后，执行下列单行命令，在提示中粘贴审核过的摘要。两类现行清单均为空时，命令末尾还需添加 `--confirm-empty`。目标、基线或清单变化时重新盘点和确认。

```powershell
uv run --locked python -m tools.qa_migrate apply --sqlite-copy .runtime/qa-073-copy.db --manifest .runtime/qa-cutoff.json --confirm (Read-Host '输入 plan 的 confirmation') --writers-stopped
```

3. 在 worker 和增量推送恢复前，对同一时点执行独立对账。核对业务清单、操作回执、FAQ 发布快照、文档可见版本、旧引用与回调状态。用一条原请求重放历史轮次，在新业务请求中验证已启用内容，再按 ID 顺序补送增量。

```powershell
uv run --locked python -m tools.qa_migrate reconcile --sqlite-copy .runtime/qa-073-copy.db --manifest .runtime/qa-cutoff.json
```

PostgreSQL 使用同样四个动作，把 `--sqlite-copy` 参数替换为 `--postgres-schema` 和准确的 schema 名。先将 0.7.3 副本恢复到专用测试 schema，由凭证管理器向当前进程注入 `QA_MIGRATION_DATABASE_URL`，其中包含经授权的数据库主机、库名和连接凭证。工具将 `search_path` 固定到显式选择的 schema，解析主机后固定数值 `hostaddr`，未写端口固定为 5432，不继承 `PGHOSTADDR` 或 `PGPORT` 重定向。仅接受明确的 TCP 目标，确认摘要绑定数据库实际返回的服务器地址、端口、库名及 schema；目标变化需重新运行 `plan`。

```powershell
uv run --locked python -m tools.qa_migrate plan --postgres-schema qa_migration_tmp --manifest .runtime/qa-cutoff.json
```

## 回执、差异与恢复

003 在一个事务中执行结构变更、登记历史水位、受理清单操作、发布 FAQ、写入审计并对账。`qa_migration_003` 保存业务时点、清单、旧映射、未结状态和每个 ID 的水位。初始化 `create` 和按需 `enable` 均有真实的 `qa_sync_receipts` 载荷。业务推送同一载荷可读回 `ok`。仅在迁移登记的历史版本上重放操作会得到 `error`。已删除 ID 的删除水位阻止旧 ID 再次创建。

事务内检查失败会整体回滚。已提交后的 `reconcile` 只读，它检查割接时点，worker 或增量运行后状态可能已合法变化。对账同时检查现行和退役文档的版本集合、不可变原件、索引参数、作业状态与租约，并核对退役文档的最新版本及停用水位，新增、缺失或被篡改的退役版本也会报差异。发生差异时暂停双方出队，保留基线、回执和未送增量，按资源版本核对。SQL 文件只是编号迁移的一部分，单独运行会绕过确认与对账。同一库重复 `apply` 会被拒绝。

本地自动测试使用合成 0.7.3 SQLite 副本和既有 PostgreSQL 实例中的随机临时 schema。生产备份恢复、业务导出的完整性、固定 URL 可预览性和生产规模耗时需要在获准环境实测。
