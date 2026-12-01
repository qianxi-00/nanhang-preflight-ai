# SOP、协作纪要与问答新会话交接

## 计划

核对本机、GitLab 与服务器的提交、运行镜像和联调状态。按模块整理需求、原型、接口、验证记录、受限测试资料位置和首轮开发提示词，供两个独立会话使用。

## 交付

- [SOP 审查与协作纪要交接](../handoffs/sop-and-minutes.md) · [启动提示词](../handoffs/sop-and-minutes-prompt.md)
- [AI 智能问答交接](../handoffs/qa.md) · [启动提示词](../handoffs/qa-prompt.md)

## 核对范围

- `git rev-parse HEAD dev test` 及 `git ls-remote origin refs/heads/dev refs/heads/test` 得到 `57045f95eada23659eb1738b0fb410b202388af0`。服务器工作副本及运行镜像分别读回，见各交接的环境表。
- `apifox endpoint list --project 9082858 --branch 8909508` 返回 11 个操作，逐项与两份交接核对。用例及场景证据见[联调分支记录](apifox-unified-branch.md)。
- 使用 Python `zipfile` 只读取两个私有归档的文件目录，确认 SOP 两份回放、QA 本机验证脚本及 SiliconFlow 原型的位置。
- `python .runtime/verify-parallel-handoffs.py` 验证 6 份 Markdown、117 个本地链接、2 条提示词路径和 11 个 Apifox 操作 ID。工作索引通过 `git -c core.whitespace=cr-at-eol diff --check -- docs/ai-work/README.md`。
- 实际业务 SOP 回调待 HTTPS 和有效测试记录。服务器 QA 完整链路待业务配置与有页码的解析器，QA 场景待 Runner 执行。开发起点与验收分别列在两份交接中。
