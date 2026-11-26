# V0.8 运行时改造与双环境验收

依据[实施计划](../plans/sop-v08-runtime-alignment.md)和[接口契约](../../modules/sop_review/openapi.json)实施。工作分支 `agent/sop-v08-runtime` 从 `664ca25` 建立。锁定安装成功，原始基线 `uv run --locked --offline pytest -q --basetemp=.venv/pytest-v08-base` 得到 199 passed、1 项 PostgreSQL 专项跳过。

进度按入站、阶段识别、事务投递、两环境回放及 Apifox 逐项登记。回放的输入指纹、提交和汇总可记录在此，原文和详细结果保存在受限目录。
