# 领域词汇地图

本仓库包含多个 bounded context。每个 context 维护自己的 `GLOSSARY.md`；
只影响某个服务的决策放在该服务的 `docs/adr/`，系统级决策放在根 `docs/adr/`。

| Context | 范围 | 词汇表 | 决策记录 |
| --- | --- | --- | --- |
| AionsHome core | `aion-chat`、静态前端、Android 壳、provider/config 边界 | `GLOSSARY.md` | `docs/adr/` |
| Visitor Lounge | `AionsHome-Visitor-Lounge` 独立会客室服务 | `AionsHome-Visitor-Lounge/GLOSSARY.md` | `AionsHome-Visitor-Lounge/docs/adr/` |

跨 context 的通用规则（测试门禁、依赖组、安装）仍以仓库根文档为准。
