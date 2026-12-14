# AionsHome 领域词汇

> 本仓库是多 context；完整地图见 `GLOSSARY-MAP.md`。本文件只覆盖 AionsHome core。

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
模型键到 provider、模型 ID、vision/audio/video/tools 能力与 reasoning 选项的映射。运行时的有效目录由配置快照按需组合（内置模型 + ACP 目录 + 自定义线路 + `models.defaults`），只读访问器为 `model_config` / `model_catalog_entries` / `visible_models` / `default_model_key` / `resolve_model_key`。
_Avoid_: 模型列表、MODELS、`config.MODELS`

**UsageSink（用量出口）**:
Registry 边界每次尝试记录一条 `UsageRecord` 的出口；业务侧 `SystemLogUsageSink` 把它写入 system log，显式 fallback 的每次尝试各记一条。
_Avoid_: 用量表、token 日志

**Chat runtime（聊天业务运行时）**:
`aion-chat/chat_runtime/`，聊天能力的业务层包：兼容入口、请求与附件归一化、流过滤（think-tag/状态行/错误文案）、Codex 业务装配、设备上下文、哨兵看图、原始响应留存与运行时 Registry 工厂。调用方向固定为 `callers -> chat_runtime -> providers`，外部调用只在 `providers/`。`providers/` 不得 import 已删除的旧业务模块、`ai_runtime` 或 `chat_runtime`；P3 在 `providers/cli.py`、`providers/image/codex.py`、`providers/image/flowai_session.py` 中惰性 import `codex_image_gen` / `codex_app_server` 是 P6 范围外的明确例外。`chat_runtime` 对 `memory` 哨兵看图的惰性调用是已记录的反向缝隙，见 `docs/architecture/p6-chat-runtime.md`。
_Avoid_: AI provider 模块、旧 `ai_providers.py`

**Compatibility entry point（兼容入口）**:
调用方继续使用的旧函数名（如 `chat_runtime` 中的 `stream_ai`、`simple_ai_call`，以及 `generate_image`、`get_embedding`），实现上只是 Registry 的薄委托，不直接发外部请求。
_Avoid_: 旧接口、遗留 API

**Route（线路）**:
用户在设置页选择的模型条目；一个 route 指向 Model Catalog 中的一个模型键。
_Avoid_: 渠道、provider

**Connor（第二 AI）**:
小家里的第二位 AI 伴侣，独立于 Aion 的 actor；有自己的模型、人设、音色和记忆，可参与聊天室 1v1/群聊、自主行动、朋友圈、阅读批注和微信/QQ 接入。模型由 `connor_model` 配置，未配置时跟随操作者的聊天默认模型。
_Avoid_: 第二模型、Codex 代理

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

## 安装与依赖

**Dependency group（依赖组）**:
一个可独立安装、可独立缺失的可选依赖集合。每组对应一个 `requirements-optional/<组>.txt` 文件；运行时只用 `find_spec` 探测是否就绪，并在设置页的 `dependencies` 中报告缺失模块、清单文件与安装命令。`core` 不是可选组，`requirements-full.txt` 是 core 与全部可选组的并集。
_Avoid_: 可选功能、插件、扩展包

## Provider 文档

架构、六个 Capability 的 Adapter 清单、外部调用审计与兼容入口见 `docs/providers.md`；决策记录见 `docs/adr/0001-capability-provider-layer.md`。
