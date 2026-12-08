# 航前协作算法仓库工作约定

开发在 `dev` 分支。首次接手先读 [docs/ai-work/README.md](docs/ai-work/README.md) 了解当前状态与计划，再读 [docs/architecture/README.md](docs/architecture/README.md) 与 `docs/modules/<模块>/` 的正式契约。

- **边界**：算法只消费业务后端提供的规则、知识推送、已确认转写与风险事实数据。录音、ASR、用户权限、原件预览鉴权和正式业务入库不在本仓库范围。
- **权威依据**：涉及 SOP、纪要、问答或风险解读需求时，核对 `docs/需求文档/航前协作需求规格说明书V0.7.docx`、`docs/静态SOP.json`、设计文档中的已确认变更以及 `docs/生产HiAgentDSL/`。`docs/原型/` 仅用于 UI 交互定位，不作为覆盖语义判定依据。
- **代码与配置分层**：模块接口、判断和提示词放 `src/preflight_ai/modules/`；配置、模型调用（主推 HiAgent 2.6 Workflow，兼容 OpenAI 直连）及 MySQL 8.0 / OceanBase 存储放 `src/preflight_ai/platform/`；Docker 编排、Nginx 与内网离线生产交付包放 `deploy/`（`deploy/intranet/`）；本地统一测试台与独立模拟代理放 `tools/test_console/` 与 `tools/hiagent_mock_proxy.py`。非敏感运行参数集中放 `config.yaml`（模板 `config.example.yaml`、内网生产 `deploy/intranet/config.prod.yaml`），密钥与环境路径放 `.env`。正式接口变更须同步更新 `docs/modules/<模块>/` 文档与契约测试。
- **测试与合规**：使用 `uv sync --locked`、`uv run --locked pytest`。用合成或获准的脱敏样本；明确区分单测/回放、真实模型评测与生产验收。禁止向未批准模型发送真实业务原文，禁止提交密钥、真实录音转写或本地知识源手册。
- **交接纪律**：新任务先记计划；收尾在同一任务记录中写命令、结果、未验证项和下一步，并更新 `docs/ai-work/README.md`。仅将已确认的长期决定写入 `docs/ai-work/memory/sop-boundaries.md`，不复制整段聊天。
