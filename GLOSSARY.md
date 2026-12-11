# AionsHome 领域词汇

本仓库是本地优先的 AI 陪伴小家：`aion-chat` 后端、静态前端、Android 壳与若干独立服务。以下术语用于重构后的 provider / config 边界。

## Provider 与模型

**Capability（能力）**:
一类可替换的外部能力，固定为 chat / tts / asr / image / embedding / search。
_Avoid_: 功能、服务类型

**Provider（提供方）**:
某个能力下对一家外部服务或本地 CLI 的具体实现入口。
_Avoid_: 供应商、渠道、线路

**Adapter（适配器）**:
Provider 在代码中的实现类，负责把统一请求映射到具体 API/子进程，并把响应映射回统一类型。
_Avoid_: 客户端、封装

**Provider Registry（提供方注册表）**:
运行时保存“哪些 provider 已启用且 ready”的注册表，按 capability 查找。
_Avoid_: 模型表、路由表

**Model Catalog（模型目录）**:
模型键到 provider、模型 ID、vision/audio/video/tools 能力与 reasoning 选项的映射。
_Avoid_: 模型列表、MODELS

**Route（线路）**:
用户在设置页选择的模型条目；一个 route 指向 Model Catalog 中的一个模型键。
_Avoid_: 渠道、provider

## 配置与集成

**Integration（集成）**:
一个面向用户的功能级外部服务（如 Tavily、高德、小红书、QQ），有独立配置块和开关。
_Avoid_: provider、插件

**Core integration（核心集成）**:
默认开启、属于产品主链路的集成。
_Avoid_: 内置功能

**Optional adapter（可选适配器）**:
默认关闭、配置有效时由用户显式开启的集成。
_Avoid_: 可选功能、实验功能

**Config（配置）**:
非密钥的设置，存于 `data/config.json`，可按域覆盖代码默认值。
_Avoid_: 设置、settings

**Secret（密钥）**:
只写不读回的敏感值，存于 `data/secrets.json`，API 只返回是否已配置与 masked 提示。
_Avoid_: Key、Token

**Ready / Enabled**:
`enabled` 表示用户是否开启；`ready` 表示开启且必需配置/密钥完整、可以实际调用。
_Avoid_: 可用、激活
