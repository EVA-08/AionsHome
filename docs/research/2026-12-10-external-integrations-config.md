# 外部集成与配置入口盘点（aion-chat 后端）

- 关联 issue：#2「盘点：外部集成与配置现状」
- 日期：2026-12-10
- 范围：`aion-chat/` 后端及其直接读取的配置/凭据文件；不含 Android/桌宠实现细节
- 方法：代码与配置模板静态阅读（ripgrep + 文件读取）；未调用任何外部服务
- 说明：本报告只记录**键名、文件位置、端点、模型 ID**，不包含任何真实密钥、Cookie 或个人数据

---

## 0. 摘要

- 后端至少接入 **25 条外部线路**：9 类对话模型线路、5 类语音线路、6 类图像/歌曲线路、10 类信息/平台线路、3 类消息通道，另有若干本地 CLI/MCP 桥接。
- 对话模型统一由 `config.MODELS` + `stream_ai()` 分发（`aion-chat/config.py:444-464`、`aion-chat/ai_providers.py:2081-2145`）；语音、图像、信息类则各自独立成模块，没有统一注册表。
- 密钥几乎全部以**明文 JSON** 存在 `aion-chat/data/settings.json`（`aion-chat/config.py:63`）。`GET /api/settings` 会返回多组密钥原文（`aion-chat/routes/settings.py:160-208`），而 HTTP 服务绑定 `0.0.0.0:8080`（`aion-chat/main.py:759-761`），访问审计中间件是 fail-open、不负责鉴权（`aion-chat/security_access.py:1`、`aion-chat/main.py:340`）。
- 存在多条**已停用但代码仍保留**的线路：Grok 对话/生图（未注册进 `MODELS`/图像分发）、`gemini_cli`、`antigravity_cli`（后者被 ACP 取代），详见第 8 节。
- AiPro 中转站有**两个不同的硬编码主机**：主聊天走 `shufulei.net`（`aion-chat/ai_providers.py:767`），娱乐室走 `vip.aipro.love`（`aion-chat/routes/playground.py:175`），属于可疑的复制/漂移。
- 淘宝桥接硬编码 Windows 绝对路径（`C:/Program Files/nodejs/node.exe`、`H:/taobao/bin/cli-rpc.js`，`aion-chat/taobao_native_mcp.py:22-29`），不具备可移植性。

---

## 1. 配置与凭据入口

### 1.1 配置文件/目录

| 入口 | 读取/写入位置 | 内容 | 是否含凭据 | 默认/启用条件 |
| --- | --- | --- | --- | --- |
| `aion-chat/data/settings.json` | `config.py:63`；`load_settings/save_settings` `config.py:84-107` | 模型、语音、图像、搜索、音乐、瑞幸、微信桥接等全部设置 | 是（多处明文 Key/Cookie） | 缺失时自动创建；会尝试从仓库根 `所需要的API.txt` 引导 Gemini/硅基 Key（`config.py:93-103`，该文件当前不在仓库中） |
| `aion-chat/data/location_config.json` | `location.py:18`，`load/save` `location.py:46-60` | 高德 Key、家坐标、阈值、POI、安静时段 | 是（`amap_key`） | `enabled:false`（`location.py:42`） |
| `aion-chat/data/xhs_lite_config.json` | `xhs_lite.py:20`，`load/save` `xhs_lite.py:120-163` | 小红书 Cookie、目标账号、自动巡游、写入开关、节奏参数 | 是（`cookie`） | `enabled:false`、`auto_enabled:false`、`allow_write_comments:false`（`xhs_lite.py:58-98`） |
| `aion-chat/data/xhs_lite_{roam_state,note_cache,mentions_state}.json` / `.jsonl` | `xhs_lite.py:240-269` 等 | 巡游状态、笔记缓存、冷却/风控状态 | 否 | 运行时生成 |
| `aion-chat/data/home_assistant_mcp.json` | `mcp_servers/home_assistant_server.py:21`、`home_assistant_events.py:21` | `ha_url`、`ha_token`、`dry_run`、`allowed_domains` | 是（`ha_token`） | 首次运行自动写入；默认 `http://homeassistant.local:8123`、`dry_run:true`（`mcp_servers/home_assistant_server.py:24-36`） |
| `aion-chat/data/home_assistant_events.json` | `home_assistant_events.py:22`，读取 `455-463` | `enabled`、`entities[]`、`cooldown_seconds`、触发规则 | 否 | 文件缺失或 `enabled:false` 时监听器不启动（`home_assistant_events.py:40-50`） |
| `aion-chat/data/home_assistant_events.jsonl` | `home_assistant_events.py:23`、`434-438` | 传感器事件日志 | 否 | 运行时追加 |
| `aion-chat/data/home_assistant_aliases.json` | `mcp_servers/home_assistant_server.py:22`、`71-99` | 实体别名、分组、黑名单 | 否 | 首次使用自动生成空模板 |
| `aion-chat/data/mcp_servers.json` | `mcp_client.py:26`、`90-106` | MCP Server 列表（名称/type/url/headers/enabled） | 可能含 headers（如瑞幸 Token） | 缺失时自动创建，默认含启用的「AI小镇」`https://aisay.top/chatroom/mcp`（`mcp_client.py:77-100`） |
| `aion-chat/data/lounge_friends.json` | `routes/lounge_friends.py:72`、`lounge_friends.py:59-67` | 好友 `lounge_url` + `visitor_key` | 是（`visitor_key`） | 由「好友串门」页面写入 |
| `aion-chat/data/fund_config.json` / `fund_cache.json` | `fund.py:28-29`、`34-47` | `enabled`、`tendency`；缓存 | 否 | 默认 `enabled:true`（`fund.py:41`） |
| `aion-chat/data/taobao.sqlite3` | `taobao_shopping.py:223` | 淘宝桥接设置、心愿篮、逛街记录 | 否 | `DEFAULT_SETTINGS`：`transport=native_bridge`、`url=http://127.0.0.1:3654/mcp`、`autonomy_enabled:true`（`taobao_shopping.py:22`） |
| `aion-chat/data/qq_social/credentials.json` | `routes/qq_social.py:22-27`、`105-127` | 两个角色的 `app_id` / `secret` | 是 | 由 QQ 配置页写入；写入前会实际鉴权（`routes/qq_social.py:102-106`） |
| `aion-chat/data/qq_social/management.key` | `qq_social/worker.py:26`、`routes/qq_social.py:113-115` | 本机 worker 管理令牌 | 是 | 首次保存 QQ 凭据时生成 |
| `aion-chat/data/qq_social/social.db` | `qq_social/worker.py:22` | 群聊消息、成员、记忆、设置 | 否 | 首次配置时创建 |
| `~/.openclaw/openclaw-weixin/accounts/*.json` | `openclaw_weixin.py:45-80` | 微信 iLink 账号、Bot Token、context token、sync buf | 是（`token`、`context_token`） | 目录不存在即视为未接入（`openclaw_weixin.py:58-60`） |
| `%LOCALAPPDATA%/AionsHome/credentials/vertex.json` | `config.py:318` | GCP 服务账号 JSON（`project_id` 等） | 是 | 文件不存在则从 `BUILTIN_MODELS` 中移除全部 Vertex 模型（`config.py:341-346`） |
| `%LOCALAPPDATA%/AionsHome/codex-chat/` | `ai_providers.py:1449-1453` | Codex 陪伴模式的 `auth.json` 副本、`companion-models.json`、skills | 是（`auth.json`） | 启动时从 `~/.codex/auth.json` 复制（`ai_providers.py:1539-1548`） |
| `~/.codex/auth.json` + `~/.codex/config.toml` | `ai_providers.py:1448`；`flowai_image_gen.py:39-45` | Codex 登录态；FlowWall MCP 注册 | 是 | Codex 线路/Flow AI 生图依赖本机登录 |
| `~/.gemini/antigravity-cli/settings.json` | `antigravity_cli.py:25`、`64-78` | AGY 官方 CLI 权限与拒绝规则 | 否（策略） | 缺少禁写/禁执行规则会**拒绝调用**（`antigravity_cli.py:77`） |
| `~/.grok` | `grok_cli.py:22-27`；`grok_image_gen.py:54` | Grok CLI 登录态与会话 | 是 | 无二进制即不可用 |
| `aion-chat/data/antigravity_models.json` | `config.py:279`、`299-316`、`467-481` | AGY 模型目录缓存（自动生成） | 否 | 由 `/api/models` 触发刷新（`routes/settings.py:39-50`） |
| `AionsHome-Visitor-Lounge/.env` | `AionsHome-Visitor-Lounge/.env.example:1-4` | 会客室三项服务端密钥 | 是 | 独立服务；本仓库只读其 SQLite（`lounge_receptions.py:12`） |
| `AionsHome-Visitor-Lounge/data/visitor-lounge.sqlite3` | `lounge_receptions.py:12` | 接待会话只读镜像 | 否 | 文件不存在则仅影响接待历史 |

### 1.2 `settings.json` 键分组

| 功能组 | 键名 | 定义/持久化位置 |
| --- | --- | --- |
| 对话模型 | `gemini_key`、`gemini_free_key`、`siliconflow_key`、`aipro_key` | `config.py:118-129`；`routes/settings.py:351-365` |
| 自定义 OpenAI 兼容线路 | `custom_model_routes[]`（`id/name/base_url/api_key/models[]`） | 归一化 `config.py:366-433`；保存 `routes/settings.py:395-396` |
| 哨兵模型 | `sentinel_route`（`original`/`codex_luna`）、`sentinel_base_url`、`sentinel_api_key`、`sentinel_model` | `config.py:111-172` |
| 向量模型 | `embedding_base_url`、`embedding_api_key`、`embedding_model` | `config.py:174-196` |
| 语音合成 | `minimax_tts_key/model`、`minimax_{aion,connor}_voice_id`、`elevenlabs_tts_key/model`、`elevenlabs_{aion,connor}_voice_id`、`edge_tts_favorites[]` | `routes/settings.py:164-171`、`286-361`、`764-831` |
| 语音识别 | `asr_provider`（`openai`/`dashscope`）、`asr_base_url`、`asr_api_key`、`asr_model` | `asr.py:20-44`；`routes/settings.py:81-84` |
| 图像 | `image_gen_enabled`、`image_gen_provider`（`existing`/`codex`/`flowai`/`gemini`）、`flowai_image_model`、`image_gen_api_presets[]`、`image_gen_active_preset_id`、旧版 `image_gen_base_url/api_key/model` | `routes/settings.py:101-107`、`237-338`；`image_gen.py:71-153` |
| 歌曲 | `song_gen_enabled` | `capabilities.py:83`；`routes/settings.py:470-480` |
| 联网搜索 | `tavily_api_key` | `web_search.py:34-36` |
| 网易云音乐 | `netease_music_u` | `music.py:31-42`；`routes/settings.py:400-407` |
| 瑞幸 | `luckin_mcp_enabled`、`luckin_mcp_token`、`luckin_default_longitude/latitude/shop_keyword` | `luckin.py:84-93`、`228-231` |
| 微信桥接 | `wechat_bridge_enabled`、`wechat_bridge_transport`（`webhook`/`openclaw`）、`wechat_bridge_webhook_url/token`、`wechat_bridge_inbound_token`、`wechat_bridge_openclaw_home`、`wechat_bridge_context_stale_seconds`、`wechat_bridge_bindings`、`wechat_bridge_pending_bindings`、`wechat_bridge_pending_images`、`wechat_bridge_last_send` | `wechat_bridge.py:14-17`；`routes/settings.py:518-525` |
| CLI 工具 | `gemini_cli_tools_enabled` | `ai_providers.py:1199`；`routes/settings.py:590-601` |
| 其他开关 | `temperature`、`video_call_enabled`、`health_share_enabled`、`kitchen_enabled`、`pet_enabled`、`home_layout`、`model_transport_modes` | `routes/settings.py:429-466`、`604-625`；`capabilities.py:80-128` |

---

## 2. 环境变量

| 变量 | 读取点 | 作用 | 备注 |
| --- | --- | --- | --- |
| `TAVILY_API_KEY` | `web_search.py:34-36` | Tavily Key 的环境变量回退 | `settings.json` 优先 |
| `OPENCLAW_HOME` | `openclaw_weixin.py:39-43` | 微信账号目录 | 默认 `~/.openclaw` |
| `HA_URL` / `HA_TOKEN` / `HA_DRY_RUN` | `mcp_servers/home_assistant_server.py:60-62` | 覆盖 HA stdio MCP 的配置 | 仅影响 MCP server，**不影响**事件监听器（后者只读 JSON，`home_assistant_events.py:465-473`） |
| `CODEX_HOME` | `ai_providers.py:1448` | Codex 登录态/配置根 | 默认 `~/.codex` |
| `LOCALAPPDATA` | `config.py:318`、`ai_providers.py:1450`、`antigravity_cli.py:84` | Vertex 凭据、Codex 陪伴 home、AGY 二进制位置 | Windows 平台 |
| `GEMINI_CLI_DEBUG` | `ai_providers.py:1208-1214` | 把 Gemini CLI 原始 JSONL 写入 `data/cli_debug/` | 会落盘提示词，建议仅排障时开启 |
| `GROK_HOME` | `grok_image_gen.py:54` | Grok 会话/图片根 | 默认 `~/.grok` |
| `HOME` | `ai_providers.py:1574-1575` | Codex 子进程改用隔离的 profile 根 | 不继承桌面身份 |
| `XAI_API_KEY` | `grok_cli.py:32` | 被**主动移除**，强制走订阅登录 | 不会读取该 Key |
| `OPENAI_API_KEY` / `CODEX_API_KEY` | `codex_image_gen.py:214-215` | 被**主动移除**，禁止 API Key 混入订阅生图 | — |
| `HTTP(S)_PROXY` / `ALL_PROXY` | `xhs_lite.py:445-451` | 小红书默认清空代理 | 由 `no_proxy` 配置控制 |
| Windows 代理设置 | `elevenlabs_tts.py:15-18` | ElevenLabs 走系统 `urllib.getproxies()` | 唯一显式读取系统代理的模块 |

---

## 3. 对话/模型线路

统一入口：`stream_ai()` 读 `MODELS[model_key].provider` 后分发（`aion-chat/ai_providers.py:2081-2145`）。内置模型见 `config.py:320-339`；自定义线路见 `config.py:444-464`。

| 线路 | 调用点 | 端点 / 模型 ID | 凭据键与存储 | 启用条件/默认 |
| --- | --- | --- | --- | --- |
| Gemini 官方 | `ai_providers.py:646-653` | `https://generativelanguage.googleapis.com/v1beta/models/{model}:streamGenerateContent?alt=sse`；内置 `gemini-3.8-flash`、`gemini-4-{hydrogen,neon,argon,carbon}`（`config.py:323-327`） | `gemini_key`（`settings.json`） | 有 Key 即用；缺 Key 请求会失败 |
| Gemini Free（哨兵/向量共用） | `config.py:118-129`、`163-171`、`191-195` | 哨兵默认 `gemini-3.1-flash-lite`；向量默认 `gemini-embedding-001` | `gemini_free_key`，回退 `gemini_key` | 有 Key 才 `ready`；否则哨兵 `ready:false` |
| Vertex AI | `ai_providers.py:668-696` | `https://aiplatform.googleapis.com/v1/projects/{project_id}/locations/global/publishers/google/models/{model}:streamGenerateContent?alt=sse`；内置 `gemini-3.8-flash`、`gemini-4-*`（`config.py:329-334`） | `%LOCALAPPDATA%/AionsHome/credentials/vertex.json` 服务账号 | 凭据文件存在才注册模型（`config.py:341-346`） |
| SiliconFlow（OpenAI 兼容） | `ai_providers.py:587-590` | `https://api.siliconflow.cn/v1/chat/completions` | `siliconflow_key` | 内置模型被注释（`config.py:321`），当前**无内置对话模型**；仅通过代码路径/自定义线路可达 |
| AiPro 中转 | `ai_providers.py:765-768` | `https://shufulei.net/v1/chat/completions` | `aipro_key` | 无内置 AiPro 模型；需自定义模型项使用 `provider=aipro` 才会命中 |
| 自定义 OpenAI 兼容线路 | `ai_providers.py:816-860` | 用户填写的 `base_url`，自动补 `/v1/chat/completions`（`ai_providers.py:816-824`） | `custom_model_routes[].api_key` | 仅当用户新增线路且模型非空；保存后 `refresh_custom_models()`（`routes/settings.py:395-396`） |
| Gemini CLI（本地子进程） | `ai_providers.py:1173-1200` | `node @google/gemini-cli/bundle/gemini.js` 或全局 `gemini`；`--approval-mode plan/yolo` | 本机 Google OAuth；`gemini_cli_tools_enabled` 控制 yolo | `provider=gemini_cli` 被标记弃用（`config.py:277`），且无内置模型；仅历史模型键 `CLI-3.1pro` 被显式屏蔽（`config.py:278`） |
| Antigravity ACP | `ai_providers.py:1384-1407`；`antigravity_acp.py:437-440`、`375` | 本机 `agy acp --stdio --agent home-companion` | `~/.gemini/antigravity-cli/settings.json` 登录/策略 | 仅 `ANTIGRAVITY_ACP_ENABLED_MODELS` 白名单（`config.py:283-288`）；需 `antigravity_models.json` 缓存；启动前强制校验禁写/禁执行（`antigravity_cli.py:64-78`） |
| Antigravity CLI（旧） | `ai_providers.py:1330-1364` | `agy -p` 子进程 | 同上 | `provider=antigravity_cli` 仅作为目录缓存来源，运行时统一转为 `antigravity_acp`（`config.py:436-441`、`467-481`） |
| Codex CLI | `ai_providers.py:1735-1755`；命令构造 `ai_providers.py:1584-1630` | `Connor-Codex/node_modules/@openai/codex/bin/codex.js` 或全局 npm 安装（`ai_providers.py:1427-1444`）；模型 `gpt-5.6-sol`、`gpt-6.1-sol`、`gpt-6.2-sol`（`config.py:335-338`） | `~/.codex/auth.json`（复制到 `%LOCALAPPDATA%/AionsHome/codex-chat/auth.json`） | 找到 CLI 脚本才可用；找不到时聊天返回错误提示（`ai_providers.py:1743-1746`） |
| Grok CLI | `grok_cli.py:61-76` | `grok --model … --output-format streaming-json`；模型由调用方传入 | `~/.grok` 登录态 | **未注册**：`MODELS` 无 `grok_cli` 模型，`stream_ai()` 无对应分支（`ai_providers.py:2110-2145`），当前不可达 |
| 哨兵 `codex_luna` | `config.py:136-146` | 复用本机 Codex 登录；模型 `gpt-6-luna` | 同上 | `sentinel_route=codex_luna` 时 `ready:true`（不校验 Key） |

---

## 4. 语音

| 能力 | 调用点 | 端点 / 模型 ID | 凭据键 | 启用条件/默认 |
| --- | --- | --- | --- | --- |
| SiliconFlow TTS | `tts.py:289-312` | `https://api.siliconflow.cn/v1/audio/speech`；`FunAudioLLM/CosyVoice2-0.5B` | `siliconflow_key` | 默认线路；缺 Key 时 `_request_tts_audio` 返回 `None` 并跳过合成（`tts.py:290-292`） |
| MiniMax TTS | `tts.py:316-381` | `https://api.minimax.cn/v1/t2a_v2`；`speech-2.8-hd`（默认）/`2.8-turbo`/`2.6-hd`/`2.6-turbo`（`tts.py:52-58`、`327-329`） | `minimax_tts_key`；音色 ID `minimax_{aion,connor}_voice_id` | 音色 URI 前缀 `minimax:`（`tts.py:52`）；缺 Key 跳过 |
| ElevenLabs TTS | `elevenlabs_tts.py:25-47` | `https://api.elevenlabs.io/v1/text-to-speech/{voice_id}`；`eleven_v4`（默认）/`eleven_v3`（`elevenlabs_tts.py:12-13`、`29-31`） | `elevenlabs_tts_key`；音色 `elevenlabs_{aion,connor}_voice_id` | URI 前缀 `elevenlabs:`；失败**不自动重试**（可能已计费，`elevenlabs_tts.py:44-47`） |
| Edge TTS（免费） | `tts.py:390-404` | 本地 `edge_tts` 库，无自有端点；内置 14 个中文音色（`tts.py:32-50`） | 无 | URI 前缀 `edge:`；收藏列表 `edge_tts_favorites`（`routes/settings.py:764`、`808-831`） |
| SiliconFlow ASR（默认） | `asr.py:16-17`、`47-54`、`133-154` | `https://api.siliconflow.cn/v1/audio/transcriptions`；`FunAudioLLM/SenseVoiceSmall` | `siliconflow_key`（三项 ASR 配置全空时回退，`asr.py:49-53`） | `asr_provider=openai` 默认；三项全空即走硅基 |
| 阿里云 DashScope ASR | `asr.py:18-19`、`79-130` | `wss://dashscope.aliyuncs.com/api-ws/v1/inference`；`paraformer-realtime-v2` | `asr_api_key`（或回退硅基 Key） | `asr_provider=dashscope`；地址必须为 WSS（`asr.py:38-43`） |
| 定向语音（expressive voice） | `expressive_voice.py:125`、`178-186` | ElevenLabs | 同 ElevenLabs | 需能力 `expressive_voice` 开启且已配置 ElevenLabs Key/音色（`expressive_voice.py:125`） |
| 语音入口 | `routes/voice.py:55-75` | `POST /api/voice/remote-asr`、`/api/voice/transcribe` | 同上 | 上传音频后直接转写 |

---

## 5. 图像与歌曲

| 能力 | 调用点 | 端点 / 模型 ID | 凭据/配置 | 启用条件/默认 |
| --- | --- | --- | --- | --- |
| Gemini 生图 | `image_gen.py:599-635` | `https://generativelanguage.googleapis.com/v1beta/models/gemini-3.1-flash-lite-image:generateContent`（`image_gen.py:20`、`631`） | `gemini_key` | 默认兜底线路；`image_gen_provider=gemini` 或没有可用自定义预设时使用（`image_gen.py:443-447`、`567-599`） |
| OpenAI 兼容生图预设 | `image_gen.py:251-330` | 用户 `base_url`，自动补 `/images/generations`、`/images/edits` 或 `/chat/completions`（`image_gen.py:268-318`）；GIF 模型 `gpt-image-2.6-flare`、`gpt-image-2.6-sunburst`（`image_gen.py:22`） | `image_gen_api_presets[]`（`base_url/api_key/model`），旧字段 `image_gen_base_url/api_key/model` 作为兼容（`image_gen.py:117-137`） | 有预设即 `openai_ready`；`provider=existing` 时优先自定义预设，否则 Gemini |
| Codex 生图 | `codex_image_gen.py:177-224`；`image_gen.py:387-391` | Codex app-server，模型标签 `codex/image-generation`，代理模型 `gpt-6.1-sol`（`codex_image_gen.py:20-22`） | `~/.codex` 登录态；显式清除 `OPENAI_API_KEY/CODEX_API_KEY`（`codex_image_gen.py:214-215`） | `image_gen_provider=codex` 或图像工作室显式选择 |
| FlowWall MCP 生图 | `flowai_image_gen.py:26-82`；`image_gen.py:525-535` | 本机 Codex 的 `mcpServer/tool/call`，server 名 `flowwall`（`flowai_image_gen.py:39-45`、`64`）；模型 `gpt_image2_5_flare`、`seedream_5_5`（`flowai_image_gen.py:22-23`） | `~/.codex/config.toml` 中的 `flowwall` MCP 登录态 | `image_gen_provider=flowai` 或显式 `flow_model`；需要本机 Codex + FlowWall 登录 |
| Grok 生图（遗留） | `grok_image_gen.py:47-156` | `grok --model grok-4.7`，工具 `image_gen`/`image_edit`（`grok_image_gen.py:65`） | `~/.grok` | **未接入选路**：`image_gen.py` 的 `STUDIO_PROVIDERS` 不含 `grok`（`image_gen.py:23`），`generate_grok_image` 仅被测试引用；UI 仍保留 `grok` 名称（`static/image-studio.js:16`） |
| Gemini Lyria 歌曲 | `song_gen.py:99-110` | `https://generativelanguage.googleapis.com/v1beta/models/lyria-3-pro-preview:generateContent`（`song_gen.py:19`、`109`） | `gemini_key` | 需 `song_gen_enabled`；聊天解析 `[SONG]…[/SONG]` 后异步生成（`routes/chat.py:866-869`、`2927-2932`） |
| 图像总开关 | `capabilities.py:82` | — | `image_gen_enabled` | 默认关闭（`default_enabled=False`）；关闭后不注入 `[SELFIE]/[DRAW]` 提示 |

---

## 6. 信息与平台

| 能力 | 调用点 | 端点 / 服务 | 配置/凭据 | 启用条件/默认 |
| --- | --- | --- | --- | --- |
| Tavily 联网搜索 | `web_search.py:13-14`、`110-147` | `https://api.tavily.com/search`、`/extract` | `tavily_api_key` 或 `TAVILY_API_KEY` | 能力 `web_search` 默认开启，但仅在 Key 存在时注入（`capabilities.py:129`、`410-429`） |
| 高德地图 | `location.py:187-252`、`370-501` | `https://restapi.amap.com/v3/geocode/regeo`、`/v3/weather/weatherInfo`、`/v3/place/around` | `location_config.json:amap_key` | 需 `enabled:true` 且 Key 非空（`location.py:377-386`） |
| 基金数据（akshare） | `fund.py:14`、`72`、`162`、`211` | akshare 内部接口（东方财富等），无本仓库硬编码 URL | 无 | `fund_config.enabled` 默认 `true` |
| 上证指数（新浪） | `fund.py:81-82` | `https://hq.sinajs.cn/list=s_sh000001`，`Referer: https://finance.sina.com.cn` | 无 | 随基金分析执行；失败仅告警 |
| 网易云音乐 | `music.py:2-10`、`20-45` | pyncm 内部接口 | `netease_music_u`（可选，VIP） | 未配置时匿名登录（`music.py:39-42`） |
| 小红书 | `xhs_lite.py:506-555`；`xhs_lite_worker.js:53` | `https://edith.xiaohongshu.com`、`https://www.xiaohongshu.com`、`https://creator.xiaohongshu.com`；Node worker 调用 | `xhs_lite_config.json:cookie` | `enabled:false`；需本机 `node`（`xhs_lite.py:529`） |
| 淘宝（A2A） | `taobao_native_mcp.py:18`、`61-79` | `https://pc-taoclaw.taobao.com/a2a/itemSearch` | 无 Key（依赖本机淘宝 AI 代理/登录） | 由淘宝页面/MCP 触发 |
| 淘宝（本地 CLI 回退） | `taobao_native_mcp.py:22-29`、`97-136` | 本机 `C:/Program Files/nodejs/node.exe` + `H:/taobao/bin/cli-rpc.js` | 本机安装 | A2A 失败时回退；路径不存在会报错 |
| 淘宝（HTTP MCP 回退） | `taobao_shopping.py:22`、`238-245` | 默认 `http://127.0.0.1:3654/mcp` | `taobao.sqlite3` 设置 | `transport=http` 时使用；只允许 loopback（`taobao_shopping.py:101-106`） |
| 瑞幸咖啡 | `luckin.py:19`、`105-123` | `https://gwmcp.lkcoffee.com/order/user/mcp` | `luckin_mcp_enabled` + `luckin_mcp_token` | 两者都满足才注入 `[LUCKIN:…]`（`luckin.py:84-89`） |
| Home Assistant（控制） | `routes/chat.py:619-621`；`mcp_servers/home_assistant_server.py:218+` | stdio MCP → `{ha_url}/api/...` | `home_assistant_mcp.json` 或 `HA_URL/HA_TOKEN` | 聊天出现 `[HOME:…]` 时按需连接；默认 `dry_run:true` |
| Home Assistant（事件） | `main.py:245`、`home_assistant_events.py:37-54` | `ws(s)://{ha_url}/api/websocket`（`home_assistant_events.py:475-481`） | 同上 + `home_assistant_events.json` | 文件缺失/`enabled:false`/实体为空则不启动 |
| AI 小镇 MCP | `mcp_client.py:77-87` | `https://aisay.top/chatroom/mcp`（HTTP MCP） | `mcp_servers.json` | 首次使用自动创建且 `enabled:true`；仅在娱乐室手连/运行时连接（`routes/playground.py:45-85`） |
| 好友会客室 MCP | `lounge_friends.py:306-316`；`lounge_visit.py:517-521` | 用户填写的 `https://{host}/mcp` + `Authorization: Bearer {visitor_key}` | `lounge_friends.json` | 逐个好友配置；测试连接 `routes/lounge_friends.py:305-313` |
| 会客室接待历史（本地跨仓读取） | `lounge_receptions.py:12` | 直接读 `AionsHome-Visitor-Lounge/data/visitor-lounge.sqlite3` | 无 | 文件存在才可读 |
| 访问审计 IP 归属地 | `security_access.py:88-96` | `https://ipwho.is/{ip}` | 无 | 仅告警用途，失败静默 |

---

## 7. 消息通道

| 通道 | 调用点 | 端点 / 协议 | 凭据存储 | 启用条件/默认 |
| --- | --- | --- | --- | --- |
| QQ 官方机器人 | `qq_social/transport.py:1-12`、`34-50`、`90-128`；`qq_social_process.py:11-14` | `https://api.bot.qq.com`；`/app/getAppAccessToken`、WebSocket 网关（仅允许 `*.qq.com`/`*.tencent.com`，`transport.py:90`） | `data/qq_social/credentials.json`（`app_id`/`secret`）；`management.key` 保护 loopback worker | 有 `credentials.json` + `management.key` 才启动；worker 固定 `127.0.0.1:18788`（`qq_social_process.py:11-14`、`47-68`） |
| 微信 OpenClaw 桥接 | `openclaw_weixin.py:14-18`、`268-291`；`wechat_bridge.py:487-532` | `https://ilinkai.weixin.qq.com`（账号可覆盖 `baseUrl`）；图片下载 `https://novac2c.cdn.weixin.qq.com/c2c/download`（`openclaw_weixin.py:16`、`244`） | `~/.openclaw/openclaw-weixin/accounts/*.json` 的 `token`；绑定关系在 `settings.json:wechat_bridge_bindings` | `wechat_bridge_enabled=true` 且 `transport=openclaw`；还需存在对应 binding（`wechat_bridge.py:481-495`） |
| 通用微信 Webhook（出站） | `wechat_bridge.py:535-570` | 用户填写 `webhook_url`，可选 `Authorization: Bearer {webhook_token}` | `wechat_bridge_webhook_url/token` | `wechat_bridge_enabled=true` 且 `transport=webhook`（默认）；未配置则只记系统消息、不发送（`wechat_bridge.py:535-543`） |
| 通用微信 Webhook（入站） | `routes/wechat.py:50-58`、`97-99` | `POST /api/wechat/inbound` | `wechat_bridge_inbound_token` 作 Bearer 校验 | Token 为空时**不校验**（`routes/wechat.py:54-58`） |

---

## 8. 重复/重叠路径与风险

1. **AiPro 端点漂移**：主聊天用 `https://shufulei.net/v1/chat/completions`（`ai_providers.py:767`），娱乐室用 `https://vip.aipro.love/v1/chat/completions`（`routes/playground.py:175`、`179`、`222`、`225`）。同一凭据可能被发往两个不同主机，建议确认哪一个是正式中转。
2. **`Gemini` Key 一号多用**：主聊天（`ai_providers.py:652`）、生图（`image_gen.py:599-631`）、歌曲（`song_gen.py:101-109`）、哨兵/向量回退（`config.py:163`、`191-193`）共用 `gemini_key`/`gemini_free_key`。Key 失效会同时打断聊天、生图、写歌与记忆检索。
3. **SiliconFlow 对话线路形同虚设**：`call_siliconflow` 与 `provider=siliconflow` 分发仍存在（`ai_providers.py:587-590`、`2114-2115`），但唯一内置模型被注释（`config.py:321`），常规设置页也不提供新增 SiliconFlow 模型；实际被 ASR/TTS/音色列表大量复用（`asr.py:16`、`tts.py:298`、`routes/settings.py:788`）。
4. **Gemini CLI 已弃用但保留完整管线**：`DEPRECATED_MODEL_PROVIDERS={"gemini_cli"}`（`config.py:277`），`iter_visible_models()` 会过滤（`config.py:509-512`），但 `call_gemini_cli` 与 `_find_gemini_script` 仍完整存在（`ai_providers.py:915-940`、`1173-1322`）。
5. **Antigravity CLI 与 ACP 双轨**：`antigravity_cli` 模型目录被用于发现模型，但运行时 `_antigravity_routes()` 强制改写为 `antigravity_acp`（`config.py:436-441`）；`call_antigravity_cli` 分支仍保留（`ai_providers.py:1330`），容易误判实际线路。
6. **Grok 对话/生图是孤立代码**：`grok_cli.py`、`grok_image_gen.py` 均未注册进 `MODELS`/`STUDIO_PROVIDERS`，`stream_ai` 无 `grok_cli` 分支（`ai_providers.py:2110-2145`），`generate_grok_image` 无生产调用点；仅测试和 UI 文案残留（`static/image-studio.js:16`）。同时 `config.py:90-91` 会把旧 `image_gen_provider=grok` 迁移为 `existing`。
7. **默认模型字符串失效**：`DEFAULT_MODEL = "Gemini-3.5-flash"`（`config.py:487`）不在 `BUILTIN_MODELS` 中，`resolve_model_key()` 会回退到第一个可见模型（`config.py:515-525`）。依赖默认模型的功能（如部分后台任务）实际选中的模型可能与字面不一致。
8. **图像预设双写**：新预设 `image_gen_api_presets` 与旧字段 `image_gen_base_url/api_key/model` 并存（`image_gen.py:117-137`），保存时会同步旧字段（`routes/settings.py:210-218`）；读取时预设优先。两条路径容易产生“设置页看到的”和“运行时用的”不一致。
9. **MCP 配置是共享可变文件**：`mcp_servers.json` 同时承载用户手动添加的 Server、默认「AI小镇」，以及瑞幸运行时 `upsert_server(..., visible=False)` 的隐藏条目（`luckin.py:105-118`、`mcp_client.py:374-410`）。删除/导出该文件会影响多个功能。
10. **Home Assistant 两条独立路径**：控制走 stdio MCP（`mcp_servers/home_assistant_server.py`），事件走独立 WebSocket 监听（`home_assistant_events.py`）；两者都读同一个 `home_assistant_mcp.json`，但环境变量覆盖只对前者生效（`home_assistant_server.py:60-62` vs `home_assistant_events.py:465-473`）。
11. **淘宝桥接硬编码本机路径**：`C:/Program Files/nodejs/node.exe` 与 `H:/taobao/bin/cli-rpc.js`（`taobao_native_mcp.py:22-29`），且 `taobao_shopping.py:22` 默认 `http://127.0.0.1:3654/mcp`。换机/换盘符即失效，属于明显的部署耦合。
12. **小红书依赖未公开的私有 Web API**：Node worker 直接调用 `edith.xiaohongshu.com` 的签名接口（`xhs_lite_worker.js:53`、`620-927`），Cookie 明文存于 `xhs_lite_config.json`（`xhs_lite.py:58-98`）。接口/风控变化会导致整条功能不可用，风险高于官方 API 集成。
13. **设置接口暴露密钥原文**：`GET /api/settings` 返回 `gemini_key`、`siliconflow_key`、`minimax_tts_key`、`elevenlabs_tts_key`、`asr_api_key`、`aipro_key`、`tavily_api_key`、`netease_music_u`、`sentinel_api_key`、`embedding_api_key`、`luckin_mcp_token`、`image_gen_api_key` 及预设内的 `api_key`（`routes/settings.py:160-208`）。虽然另有 `*_masked` 字段，但原文仍在同一响应中；服务绑定 `0.0.0.0`（`main.py:759`）且中间件只审计不拦截（`security_access.py:1`、`main.py:340`）。
14. **QQ 与 OpenClaw 的凭据边界不同**：QQ 凭据收敛在 `data/qq_social/credentials.json` 并由 loopback worker 使用（`qq_social_process.py:11-14`、`routes/qq_social.py:22-27`）；OpenClaw Token 则散落在用户目录 `~/.openclaw/...`（`openclaw_weixin.py:45-80`），备份/清理策略需要分别处理。
15. **Homecoming 快照会导出提供商配置**：`homecoming/crypto.py:105-210` 把 Gemini/SiliconFlow/自定义线路的 `base_url`、`api_key`、模型整理成可移植 bundle，再加密给手机。它复制了模型线路清单，新增/删除线路时需要同步维护，否则灾备包会缺线或携带已废弃主机。
16. **访问审计外呼**：`security_access.py:88-96` 会把访问者 IP 发给 `ipwho.is`；这是唯一未在设置页出现的第三方外呼，若做“隔离/删除”决策需要一并考虑隐私说明。

---

## 9. 处置观察（供后续 keep / isolate / delete 决策）

以下仅列事实性观察，不代表最终决定：

| 对象 | 观察 |
| --- | --- |
| `grok_cli.py`、`grok_image_gen.py` | 无生产调用点、无 `MODELS` 注册；可优先确认是否删除 |
| `call_gemini_cli` / `_find_gemini_script` | 已被 `DEPRECATED_MODEL_PROVIDERS` 屏蔽，且无内置模型；保留成本主要是子进程与提示词落盘逻辑 |
| `call_antigravity_cli` | 运行时已被 ACP 取代；可确认是否仅保留 `discover_models` |
| AiPro 双主机 | 需确认 `shufulei.net` 与 `vip.aipro.love` 的归属与可用性，再决定统一到一个常量 |
| SiliconFlow 对话分支 | 无内置模型；若保留，应明确其定位为“自定义线路的默认示例”还是删除 |
| 淘宝本地 CLI 路径 | 与具体电脑绑定；若要保留需改为可配置路径 |
| 小红书 worker | 无官方 API 保障；删除会影响「小红书巡游」整个功能 |
| 会客室本地 DB 读取 | 跨仓库文件耦合；独立部署时路径不存在 |
| `home_assistant_events` | 与控制 MCP 分离，可单独保留/关闭 |
| `settings.json` 明文密钥 | 所有线路共用；若要“隔离”，这是首要改造点 |

---

## 附：关键代码入口索引

- 模型注册与分发：`aion-chat/config.py:274-506`、`aion-chat/ai_providers.py:2081-2145`
- 设置读写 API：`aion-chat/routes/settings.py:147-410`
- 语音：`aion-chat/tts.py:274-404`、`aion-chat/asr.py:16-154`、`aion-chat/elevenlabs_tts.py:25-71`
- 图像/歌曲：`aion-chat/image_gen.py:71-635`、`aion-chat/codex_image_gen.py:177-224`、`aion-chat/flowai_image_gen.py:26-82`、`aion-chat/song_gen.py:99-140`
- MCP：`aion-chat/mcp_client.py:26-410`、`aion-chat/mcp_servers/home_assistant_server.py:21-225`、`aion-chat/home_assistant_events.py:21-496`
- 消息：`aion-chat/qq_social/transport.py:12-128`、`aion-chat/openclaw_weixin.py:14-291`、`aion-chat/wechat_bridge.py:481-570`
