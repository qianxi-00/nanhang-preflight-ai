# 南航航前协作算法

本仓库只负责算法。业务后端提供每场会议的规则和已确认转写，接收审查结果并负责业务入库；本服务不实现录音、ASR、前端或会议管理。

日常开发及联调请切换到 `dev` 分支。`main` 是项目首页，`test` 和 `prod` 仅通过验收晋级，不代表目前已有生产版本。

## 开发分支导航

- [仓库架构](https://github.com/qianxi-00/nanhang-preflight-ai/blob/dev/docs/architecture/README.md)
- [静态 SOP 审查方案](https://github.com/qianxi-00/nanhang-preflight-ai/blob/dev/docs/modules/sop_review/design.md)
- [后端联调与启动方法](https://github.com/qianxi-00/nanhang-preflight-ai/blob/dev/docs/modules/sop_review/api.md)
- [回放与验收表](https://github.com/qianxi-00/nanhang-preflight-ai/blob/dev/docs/modules/sop_review/acceptance.md)
- [AI 接手入口](https://github.com/qianxi-00/nanhang-preflight-ai/blob/dev/AGENTS.md)
