# SOP 审查与协作纪要源码梳理

2026-11-30。文档位置为 `agent/sop-primary-18117` 工作树，源码基线为本地 `dev` 与 `origin/dev` 指向的 `1f9ca2c00aacd0bc1b6b62bca0c49570f4f80372`。

计划覆盖 API 收稿、任务认领、阶段审查、终审核验、纪要生成和结果投递，并核查各环节的源码入口、证据归属和事务时点。[模块设计](../../modules/sop_review/design.md) · [验收表](../../modules/sop_review/acceptance.md)

2026-11-30 完成。七张 Mermaid 图分别展示组件、业务分支、端到端时序、阶段工作流、终审裁决、纪要修复及运行表关系。采用本机缓存的 Mermaid 11.17.2 和独立无头 Chromium 离线渲染，七张图均生成有效 SVG。已逐项检查新增 GitLab 固定链接指向的本地 Git 对象、相对文件链接及行号。`git diff --check` 通过。

在 `dev@1f9ca2c` 运行以下定向回归，结果为 `171 passed in 11.09s`。本次验证范围为已列出的自动化用例、图表和源码引用。环境发布状态与业务方接收记录沿用各次联调记录。

```bash
uv run --no-env-file --locked pytest -q tests/test_sop_v07_api_contract.py tests/test_sop_v08_runtime.py tests/test_sop_v08_final_worker.py tests/test_sop_v08_final_evidence.py tests/test_sop_v08_minutes_alignment.py tests/test_sop_v08_sender.py --tb=short
```
