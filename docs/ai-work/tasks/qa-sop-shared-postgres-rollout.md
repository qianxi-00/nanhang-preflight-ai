# QA、SOP 与纪要集成部署

目标是以 `agent/sop-v07-demo` 交付包含最新问答、SOP 和纪要的工作区，并在 Windows 与服务器各用一个 PostgreSQL 16 实例承载三个模块。pgvector 的验收是扩展已启用，且 `vector` 类型能够存储和查询。本轮沿用首版问答的索引与检索实现。

- [ ] 核对三个分支的祖先关系，在当前工作区把 `agent/sop-v07-demo` 快进至包含三者的提交，保留其他分支指针。
- [ ] Windows 使用项目专用 pgvector 容器，以同一个开发数据库初始化 SOP、纪要与 QA。运行真实 PostgreSQL 联合回归。
- [ ] 服务器盘点现有数据库及挂载，先准备用于逻辑恢复的 PostgreSQL 16 pgvector 镜像和新卷。暂停相关应用写入，保留旧卷，备份并恢复数据库。用扩展语句验证新库后，启动集成 API 和已配置的 Worker。
- [ ] 将集成提交发布至服务器的 `agent/sop-v07-demo`。验证 HTTPS、提交一致性、数据库向量写入和现有 SOP 链路，记录真实 QA 配置项及联调范围。
