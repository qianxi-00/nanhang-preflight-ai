# 迁移到公司 GitLab

## 计划（2026-11-25）

1. 把日报移入本地 `docs/daily-reports/` 并加入忽略规则。逐提交检查准备迁移的四个分支，去掉已提交的日报。
2. 在公司 GitLab 的 `caoke` 命名空间创建同名项目，按确认结果设为公开，默认分支用 `main`。
3. 分别提交 SOP、智能问答、业务原型和迁移约定。推送四条分支，核对双方提交号，再切换 `origin`。

## 提交前核验（2026-11-25）

- `git check-ignore -v` 确认两份日报都匹配 [忽略规则](../../../.gitignore#L17)。四条待迁移分支的历史中，仅 GitHub 原 `dev` 顶端提交包含日报。原顶端提交由本地 `agent/github-dev-before-migration` 保存，迁移版重建该提交的文件树以移除日报。
- 对 `main`、`dev`、`test`、`prod` 运行 `git rev-list`、`git ls-tree` 和 `git rev-list --objects`，逐提交确认日报路径和原日报对象均已排除。对 11 月 23 日的本地日报计算 Git blob 哈希，与原提交内容一致。
- `uv run --locked pytest -q tests/test_sessions.py tests/test_rounds.py tests/test_sop_v07_api_contract.py tests/test_qa_api_contract.py` 通过 15 项，带一条 Starlette/httpx 弃用警告。全量 `pytest` 收集仍因旧评测校验要求 1 条 `any`，当前规则集有 13 条，涉及 3 个测试模块。见 [规则校验](../../../tools/sop_coverage/rules.py#L92)。
