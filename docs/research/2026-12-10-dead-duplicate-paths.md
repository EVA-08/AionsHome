# 死代码与重复路径盘点（2026-12-10）

Issue: [#3 盘点：死代码与重复路径](https://github.com/EVA-08/AionsHome/issues/3)
分支: `research/dead-duplicate-paths`
范围: `aion-chat/` 运行时、`static/` 前端、测试、仓库文档与脚本
方法: 静态 import 图（AST + grep）、`config.MODELS` 运行时枚举、调用链反查、测试实跑、`git show` 追溯。只读调查，未修改实现。

## 结论摘要

1. **已确认的生产不可达入口**：`grok_cli.py` / `grok_image_gen.py`（最新提交 `d810c64` 已移除接线）、旧 `gemini_cli` 传输、`siliconflow` / `aipro` 对话分支、旧 `antigravity_cli` 子进程传输。它们唯一的生产调用者都是 `ai_providers.stream_ai()` 中不可达的 `elif`。
2. **完全孤立模块**：`pat_commands.py` 无任何 import；`monthly_chat_archive.py` 只被测试 import，无入口、无 `__main__`。
3. **重复的 HTTP/协议路径**：`ai_providers.call_custom_openai()`（`ai_providers.py:829-912`）已是 OpenAI 兼容的通用实现，`call_siliconflow` / `call_aipro` / `routes/playground.py` 的流式解析都是它的重复；`memory.py` 的 embedding/sentinel 与 `ai_providers.py` 的 URL 拼接规则不一致（`base_url` 带 `/v1` 时会拼成 `/v1/v1/...`）。
4. **重复的请求校验**：私聊与聊天室的消息编辑、反馈、表情、已阅章几乎逐行重复（`routes/chat.py` 与 `routes/chatroom.py`）；ASR 有两个同构端点（`routes/voice.py:55-79`）。
5. **无效果的配置面**：`DEFAULT_MODEL = "Gemini-3.5-flash"` 不在 `MODELS` 中；`model_transport_modes` 只写不读，`resolve_model_transport_mode()` 恒返回 `"safe_live"`；`gemini_cli_tools_enabled` 只影响不可达的 `call_gemini_cli()`。
6. **已失效的测试与文档**：`test_grok_cli.py` 断言 4 个 Grok 模型（运行期为 0，已实跑失败）；`test_model_transport_settings_ui.js` 引用已删除的 `renderGrokReasoning()`（已实跑 `ReferenceError`）；两份内容相同的 Gemini CLI 部署教程仍在教用户安装已移除的管线。

---

## 汇总表

| ID | 发现 | 关键证据 | 替代路径 | 风险 | 建议 | 规模 |
|---|---|---|---|---|---|---|
| D1 | `grok_cli.py` / `grok_image_gen.py` 死模块 | 生产 import 图为 0；`grok_image_gen.py:14` 是其唯一内部依赖；`d810c64` 提交说明“去掉grok cli线路”并删除 `call_grok_cli`/模型 | Codex CLI（`ai_providers.py:1735`）、ACP（`ai_providers.py:1384`） | 低；需删对应测试 | 删除 | 283 LOC + 255 测试 |
| D2 | `pat_commands.py` 完全孤立 | 无任何 import；`capabilities.py:159-162`、`292-341` 已实现更新版；调用方都用 `capabilities.process_pat_commands` | `capabilities.py` | 无 | 删除 | 97 LOC |
| D3 | 旧 `gemini_cli` 传输链 | `config.py:320-339` 无此 provider；`ai_providers.py:2132-2134` 分支不可达；`config.py:277` 明确标记废弃 | Gemini REST（`call_gemini`）、`custom_openai`、ACP | 中；测试/前端需同步清理 | 删除（保留 `_strip_gemini_cli_noise`） | ~400 LOC + ~25 前端 |
| D4 | `siliconflow`/`aipro` 对话分支 | `ai_providers.py:2114-2116,2126-2128`；`config.py:320-339,366-465` 不会产生这两个 provider | `call_custom_openai`（`ai_providers.py:829-912`） | 低；测试需改指向 | 删除/合并 | ~110 LOC |
| D5 | 旧 `antigravity_cli` 子进程传输 | 路由统一改成 `antigravity_acp`（`config.py:436-441`）；`call_antigravity_cli`（`ai_providers.py:1329-1380`）无生产调用 | `antigravity_acp.stream`（`ai_providers.py:1384-1423`） | 中；`antigravity_cli.py` 仍有大量共享 helper | 仅删传输层，保留 helper（需确认无手动回退需求） | ~250 LOC + 大块测试 |
| D6 | CLI 气泡换行 normalizer 恒为 no-op | `routes/chatroom.py:470-486` 仅在 provider 为 `gemini_cli` 时生效，而该 provider 不存在 | 无需替代 | 低；1 个测试引用 | 删除 | ~30 LOC |
| D7 | 未使用 import | `ai_providers.py:21`、`memory.py:11`、`routes/playground.py:15` | — | 无 | 删除 | 3 行 |
| D8 | Playground 重复 OpenAI 兼容路径且默认配置失效 | `routes/playground.py:160-254` 重复 URL/SSE 解析；`312-321` 引用不存在的“硅基GLM-*”键 | `ai_providers._openai_chat_completions_url` / `call_custom_openai` | 中；无后端测试 | 合并并修复 provider 选择 | ~100 LOC |
| D9 | `memory.py` embedding/sentinel 重复协议实现 | `memory.py:232-263,567-658`；URL 拼接 `239,578,623` 与 `ai_providers.py:816-824` 不一致 | `_openai_chat_completions_url`、统一 Gemini/OpenAI 调用 helper | 中；有 embedding 测试 | 合并 | ~150 LOC |
| D10 | ASR 双端点重复 | `routes/voice.py:55-65` 与 `68-79` 逻辑相同 | 同一 `asr.transcribe_audio` | 低；有测试 `test_asr.py:91` | 合并为一个实现、保留两个路径别名 | ~25 LOC |
| D11 | 私聊/聊天室校验重复 | `routes/chat.py:1361-1393` vs `routes/chatroom.py:3338-3375`；`4418-4452` vs `5245-5282` | 提取共享校验 helper | 低-中 | 合并 | ~40 LOC |
| D12 | 两套记忆写接口 | `routes/memories.py:310-433`（POST/PUT/PATCH），`routes/memory_library.py:166-210`；前端只调用后者 | `routes/memory_library.py` | 中；可能被外部 API/旧客户端使用，零测试 | needs-verification → 逐步废弃 | ~124 LOC |
| D13 | `model_transport_modes` 无效果 | `config.py:353-363,490-497`；`routes/settings.py:114,198,397-398`；前端 `static/settings.html:1130-1138` 固定输出“已统一启用” | 直接用 `"safe_live"` | 低；API 字段兼容 | needs-verification 后删除 | ~30 LOC |
| D14 | `DEFAULT_MODEL` 是退役 ID | `config.py:487`；运行时 `DEFAULT_MODEL in MODELS == False`；`config.py:515-525` 靠 fallback 兜底 | 取 `iter_visible_models()` 第一项 | 低；测试断言字符串 | 修正/派生 | 2 行 |
| D15 | 废弃 provider 标记与迁移 shim | `config.py:72-92`（FlowAI 迁移，有测试，保留）；`277-278,500-506`（CLI 废弃标记）；`517-518`（AGY 改名） | — | 低 | FlowAI/AGY 保留；CLI 标记可留作兼容 | ~15 LOC |
| D16 | 重复配置读取 | `config.load_worldbook` 生产调用 85 处、`chatroom.load_chatroom_config` 67 处，均每次读盘（`config.py:215-225`, `chatroom.py:217-225`） | 可按 mtime 缓存 | 低-中；缓存失效逻辑 | 保留/后续优化 | 跨模块 |
| D17 | `monthly_chat_archive.py` 仅测试使用 | `monthly_chat_archive.py:1-433`；仅 `test_monthly_chat_archive.py:7,135,191`；无 `__main__` | 无 | 中；可能是人工一次性迁移工具 | needs-verification → 归档/删除 | 433 LOC + 200 测试 |
| D18 | 一次性恢复脚本 1.8k LOC | `aion-chat/scripts/*.py` 10 个文件均无引用 | 无 | 低；个人数据恢复可能需要 | 归档到 `scripts/archive/` | 1834 LOC |
| D19 | 过时/重复文档 | 两份相同的 Gemini CLI 教程（md5 `25a45a...`）；根目录 4 份与 `说明&教程/` 重复；`README.md:11` 仍列 Gemini CLI；`模型预设.txt` 宣称已内置硅基模型 | 保留 `说明&教程/` 单一副本 | 无运行风险 | 删除/合并/更新 | ~17KB + |
| D20 | 过时测试/前端残留 | `test_grok_cli.py:74-81` 实跑失败；`test_model_transport_settings_ui.js:27-41` 实跑 `ReferenceError`；`static/image-studio.js:16` 的 `grok` 标签 | 删除/更新 | 无 | 删除/修正 | ~300 LOC |

---

## 详细发现

### D1. `grok_cli.py` + `grok_image_gen.py`：接线已删，模块和测试遗留

**证据**

- `aion-chat/grok_cli.py:1-126`、`aion-chat/grok_image_gen.py:1-157`。
- 生产 import 图中，`grok_image_gen` 没有任何生产 import；它只被 `aion-chat/test_grok_image_gen.py:8` 引用。`grok_cli` 的唯一模块内引用是 `grok_image_gen.py:14`（`from grok_cli import find_binary, chat_environment, _stderr_tail`），其余都在 `test_grok_cli.py`。
- 最新提交 `d810c64`（提交说明“去掉grok cli线路”）删除了：
  - `ai_providers.py` 中的 `import grok_cli`、`call_grok_cli()` 和 `stream_ai()` 的 `grok_cli` 分支；
  - `config.py` 中的 4 个 `Grok ·` 模型与 `grok_reasoning_efforts`；
  - `image_gen.py` 中的 `grok` 生图 provider 接线（同提交 diff）。
- 当前 `config.py:320-339` 的 `BUILTIN_MODELS` 只有 `gemini`、`vertex`、`codex_cli`；`image_gen.py:23` 的 `STUDIO_PROVIDERS` 只有 `codex/flowai/openai_api/gemini`。
- 实跑 `python -m unittest test_grok_cli`：`test_models_have_correct_efforts_and_default_to_high` 失败，`AssertionError: 0 != 4`（`test_grok_cli.py:74-81`）。

**替代路径**

- 订阅制文本：Codex CLI（`ai_providers.py:1735` `call_codex_cli`）与 Antigravity ACP（`ai_providers.py:1384` `call_antigravity_acp`）。
- 生图：Codex / FlowAI / OpenAI 兼容 / Gemini（`image_gen.py:23`、`image_gen.py:525-567`）。

**删除风险**

- 只影响 `test_grok_cli.py`、`test_grok_image_gen.py`（255 LOC）。`test_image_gen.py:791-802` 是“Grok 渠道已移除”的回归断言，应保留。
- 如果未来还要恢复 Grok 订阅线路，应连同 `config.py` 模型、`ai_providers.stream_ai` 分支、`image_gen` 生图路由一起恢复；当前状态是半删除，保留模块没有运行价值。

**建议**：删除两个模块及两个测试文件；保留 `test_image_gen.py` 的移除断言。

---

### D2. `pat_commands.py`：完全孤立，且是 `capabilities.py` 的旧版重复

**证据**

- `aion-chat/pat_commands.py:1-97`。全量 import 图（排除自身与测试）无任何命中。
- 新版实现已经在 `capabilities.py`：
  - `capabilities.py:159-162` `build_pat_ability_text(user_name)`；
  - `capabilities.py:168` `PAT_COMMAND_PATTERN`；
  - `capabilities.py:292-341` `_clean_pat_text_and_positions()` / `process_pat_commands()`。
- 生产调用方全部指向 `capabilities`：`routes/chat.py:96,1770`、`routes/chatroom.py:99,937`、`schedule.py:19,1535`、`autonomy.py:1062,1232`。
- `pat_commands.py:35-57` 的 `build_pat_ability_text` 是旧的多角色签名，与 `capabilities.py:159` 的新签名不兼容；`pat_commands.py:60-97` 仍使用旧的 `PatRequest(target/action/suffix)`，而 `capabilities.py:329` 使用 `PatTextRequest(text=...)`。

**风险**：零（无 import、无测试、无动态 `importlib` 引用）。

**建议**：删除 `pat_commands.py`。

---

### D3. `gemini_cli` 传输链：配置已废弃，代码仍完整存在

**证据**

- `config.py:277` `DEPRECATED_MODEL_PROVIDERS = {"gemini_cli"}`；`config.py:278` `DEPRECATED_MODEL_KEYS = {"CLI-3.1pro", "AGY-3.1pro"}`。
- `config.py:320-339` / `config.py:366-465` 只会产生 `gemini`、`vertex`、`codex_cli`、`custom_openai`、`antigravity_acp` 五种 provider；运行时枚举（本 worktree）为 `['codex_cli', 'gemini']`（Vertex 因无本机凭证被 `config.py:342-346` 过滤）。
- 不可达分发：`ai_providers.py:2132-2134`（`cfg["provider"] == "gemini_cli"`）。
- 完整实现：`ai_providers.py:1172-1325` `call_gemini_cli`（约 154 行）。
- 仅该函数使用的 helper：
  - `ai_providers.py:204-225` `_extract_gemini_cli_report_error`；
  - `ai_providers.py:228-341` `GeminiCliNoiseFilter` 及其 `_NOISE_BLOCK_TRIGGERS`/`_NOISE_LINE_PREFIXES`/`_MAX_TRIGGER_LEN`（注释 `ai_providers.py:1195` 已说明“不再需要”，无引用）；
  - `ai_providers.py:426-436` `_ensure_gemini_accessible`（只由 `_build_cli_prompt(copy_cr_uploads=True)` 使用，而该参数只有 `call_gemini_cli` 传，`ai_providers.py:1176`）；
  - `ai_providers.py:915-940` `_find_gemini_script` / `_GEMINI_SCRIPT`；
  - `ai_providers.py:1139-1155` `_spawn_cli_process`（唯一调用点 `ai_providers.py:1204`）。
- 对外设置面：
  - `routes/settings.py:590-601` `/api/settings/gemini-cli-tools` 的 GET/PUT；
  - `static/chat.html:255` 复选框；
  - `static/chat.js:987-1003` `toggleGeminiCliTools()` / 初始化；
  - `static/chat.js:8,2422,2462` 前端重复的 `DEPRECATED_MODEL_PROVIDERS` 过滤（后端 `config.iter_visible_models()` 已过滤）。
- 聊天室还有一处专门的死分支：`routes/chatroom.py:470-486` `_normalize_cli_bubble_breaks()`，只有 provider 为 `gemini_cli` 才会执行，否则原样返回；调用点 `routes/chatroom.py:1567,1638,1757,1846,1951,4264,4548,4754` 全部退化为直通。`routes/chatroom.py:460` 的 `_STRUCTURED_LINE_RE` 与 `:95` 的 `VOICE_SPAN` import 也只服务该函数。
- 其他残留：`homecoming/crypto.py:103` 把 `gemini_cli` 列入跳过集合；`static/chat.js:8`；`test_random_model_pool.py:42` 把 `gemini_cli` 当作废弃 provider fixture。

**可保留的部分**

- `ai_providers.py:159-171` 的 `_GEMINI_CLI_NOISE_PATTERNS` 与 `191-202` 的 `_strip_gemini_cli_noise` 仍被 `_build_cli_prompt()` 用于清洗所有 CLI（Codex/ACP）的历史 assistant 文本（`ai_providers.py:1063`），**不要删**。
- `config.py:277-278` 的废弃标记是一个 2 行的防御 shim：即使未来有旧配置/旧客户端注入 `gemini_cli`，也会被过滤。可以保留；若要彻底删除，需要同步 `capabilities.py:19,497`、`test_random_model_pool.py:42`、`test_elevenlabs_voice.py:124-126`。

**替代路径**：Gemini 原生 REST（`ai_providers.py:647` `call_gemini`）、OpenAI 兼容中转站（`ai_providers.py:829` `call_custom_openai`）、ACP（`ai_providers.py:1384`）。

**风险**：中。删除 `call_gemini_cli` 及 helper 本身安全；但 `test_deprecated_cli_models.py:84-97` 会 patch `ai_providers.call_gemini_cli`（虽然实际走 fallback），`test_elevenlabs_voice.py:124-126` 依赖 normalizer 存在，需同步修改。旧会话记录里可能存有 `CLI-3.1pro`，`resolve_model_key()`（`config.py:515-525`）仍会 fallback，不依赖该函数。

**建议**：
1. 删除 `call_gemini_cli`、`_extract_gemini_cli_report_error`、`GeminiCliNoiseFilter`、`_find_gemini_script/_GEMINI_SCRIPT`、`_spawn_cli_process`、`_ensure_gemini_accessible` 及其 `copy_cr_uploads` 参数、`stream_ai` 分支。
2. 删除 `routes/settings.py:590-601`、`static/chat.html:255`、`static/chat.js:987-1003`、`static/chat.js:8,2422,2462`。
3. 删除 `routes/chatroom.py:460,470-486` 与对应调用点，移除 `VOICE_SPAN` import。
4. 保留 `_GEMINI_CLI_NOISE_PATTERNS` / `_strip_gemini_cli_noise`；保留 `DEPRECATED_MODEL_*` 作为兼容 shim（或单独 PR 清理）。

---

### D4. `siliconflow` / `aipro` 对话分支：`MODELS` 不可达，但 TTS/ASR/Playground 仍在用同名 Key

**证据**

- 不可达分发：`ai_providers.py:2114-2116`（siliconflow）、`ai_providers.py:2126-2128`（aipro）。
- 实现：`ai_providers.py:586-644` `call_siliconflow`、`ai_providers.py:764-813` `call_aipro`。
- `config.py:320-339` 无 `siliconflow`/`aipro` 模型；`config.py:366-465` 的自定义线路统一是 `custom_openai`；`config.py:444-465` 只从 `BUILTIN_MODELS`、`_antigravity_routes()`、自定义线路构建 `MODELS`。
- 通用替代实现：`ai_providers.py:816-824` `_openai_chat_completions_url()` + `ai_providers.py:829-912` `call_custom_openai()`。后者支持 `base_url`、`api_key`、`max_completion_tokens`、reasoning effort、错误体透传，是前两者的超集。
- 注意：`siliconflow_key` 仍被 TTS/ASR/音色列表使用（`tts.py:289-313`、`asr.py:16,47-54`、`routes/settings.py:782-795`），**不要删配置键**。
- `aipro_key` 目前唯一的生产消费者是 Playground 的 Gemini fallback（`routes/playground.py:174-180,221-226`），而 `MODELS` 不会产生 `aipro` provider。见 D8。
- 影响测试：`test_relay_provider_errors.py:15,371,459,522`、`test_system_logs.py:121` 直接 import/调用这两个函数；`test_deprecated_cli_models.py:86-87` 也 patch 了 `call_siliconflow`。

**替代路径**：`call_custom_openai`（通用 OpenAI 兼容流式）。若要保留 `siliconflow`/`aipro` 的“provider 类型”语义，可在 `stream_ai` 里把静态 URL 和 `get_key(...)` 组装成 `cfg` 后调用 `call_custom_openai`，不必保留两份解析器。

**风险**：低。`MODELS` 不是持久化的，用户无法通过设置页创建这两个 provider。删除会破坏直接 import 这两个函数的测试，需要改指向 `call_custom_openai`。外部脚本若直接 `import ai_providers.call_siliconflow` 不在仓库内，无证据。

**建议**：删除两个函数和两个分支；测试改用 `call_custom_openai`（或保留一个内部 `_call_relay` 包装）。

---

### D5. 旧 `antigravity_cli` 子进程传输 vs 活跃 `antigravity_acp`

**证据**

- 模型路由：`config.py:299-316` 读取 `antigravity_models.json` 时仍以 `value.get("provider") == "antigravity_cli"` 作为缓存行标记，但 `config.py:436-441` `_antigravity_routes()` 会统一改写成 `"provider": "antigravity_acp"`；`config.py:467-481` 同样。因此运行时**不会有** `antigravity_cli` provider。
- 不可达分发：`ai_providers.py:2135-2137`；实现 `ai_providers.py:1329-1380` `call_antigravity_cli`；binary finder `ai_providers.py:942-943` 只被它调用（`ai_providers.py:1333`）。
- `antigravity_cli.py` 的旧传输层：
  - `antigravity_cli.py:363-386` `_stage_image`；
  - `antigravity_cli.py:353-361` `_read_stderr`；
  - `antigravity_cli.py:236-244` `build_chat_command`；
  - `antigravity_cli.py:387-428` `stream_chat`；
  - `antigravity_cli.py:429-440` `_stream_chat`；
  - `antigravity_cli.py:441-559` `_stream_chat_once`。
- 仍被生产使用的共享 helper（**必须保留**）：
  - `antigravity_cli.py:80-88` `find_binary`（`antigravity_acp.py:438`、`agy_usage.py:8,43`、`routes/settings.py` 经由 `discover_models`）；
  - `antigravity_cli.py:108-188` `extract_persona_identity_core`（`ai_providers.py:1385`、`1337`）；
  - `antigravity_cli.py:206-235` `prepare_chat_workspace`（`antigravity_acp.py:450,454`）；
  - `antigravity_cli.py:64-79` `require_chat_permissions`（`antigravity_acp.py:441`）；
  - `antigravity_cli.py:245-251` `_timeout_seconds`（`ai_providers.py:1402`）；
  - `antigravity_cli.py:252-260` `_process_options`（`agy_usage.py:8`）；
  - `antigravity_cli.py:277-352` `update_loop` / `parse_model_catalog` / `catalog_due` / `discover_models`（`main.py:43,249`、`routes/settings.py:41,57`）。
- 实跑/静态检查未发现任何 ACP 失败后回退到旧 CLI 的路径：`call_antigravity_acp`（`ai_providers.py:1384-1423`）只调用 `antigravity_acp.stream`。

**替代路径**：`antigravity_acp.stream()`（`antigravity_acp.py:437`），由 `ai_providers.py:1384` 调用；ACP worker 复用 `antigravity_cli` 的 workspace/权限/profile helper。

**风险**：中。
- `test_antigravity_cli.py`（1433 行）同时覆盖 ACP 和旧 CLI；删除旧传输需要移除其中约半数测试，并重跑 ACP 覆盖。
- 若维护者把旧 CLI 保留为 ACP 不可用时的“手动回退”，删除会改变运维预案；代码中目前没有自动回退。

**建议**：needs-verification。确认无手动回退需求后：
1. 删除 `call_antigravity_cli`、`_find_antigravity_binary`、`stream_ai` 的 `antigravity_cli` 分支；
2. 删除 `antigravity_cli.py` 的 `stream_chat/_stream_chat/_stream_chat_once/_stage_image/_read_stderr/build_chat_command` 及其专属常量（`_requests`、`VISION_AGENT_NAME`、`_LoginPrompt` 等）；
3. 保留上述共享 helper；可考虑把 helper 重命名为 `antigravity_shared.py` 以避免“模块名暗示还有 CLI 传输”的误导，但这属于重构，另开任务。

---

### D6. `_normalize_cli_bubble_breaks` 恒为 no-op

**证据**：`routes/chatroom.py:470-486`；守卫 `routes/chatroom.py:473` 检查 `MODELS[resolved_model]["provider"] == "gemini_cli"`，而该 provider 不存在（见 D3）。所有 8 个调用点（`1567,1638,1757,1846,1951,4264,4548,4754`）都只得到原字符串。`routes/chatroom.py:460` 的 `_STRUCTURED_LINE_RE` 和 `:95` 的 `VOICE_SPAN` 也只被它使用。

**替代路径**：无需替代；正常回复换行由各 provider 的流式文本保留。

**风险**：低。`test_elevenlabs_voice.py:124-126` 调用它来断言工具指令不被改写，删除后需移除该断言或改为直接断言输入原样。

**建议**：删除函数、`_STRUCTURED_LINE_RE`、`VOICE_SPAN` import 和调用点。

---

### D7. 未使用 import

| 文件:行 | 未使用符号 | 证据 |
|---|---|---|
| `ai_providers.py:21` | `CodexAppServerEvent` | 全文件仅 import 行出现；实际只用 `build_codex_app_server_command`、`stream_codex_app_server`（`ai_providers.py:20-24`） |
| `memory.py:11` | `get_key`, `get_sentinel_config` | 全文件无引用（AST 检查 + grep） |
| `routes/playground.py:15` | `SETTINGS` | 全文件无引用 |

**建议**：删除。风险为零。

---

### D8. Playground：重复 OpenAI 兼容路径 + 失效的默认模型选择

**证据**

- `routes/playground.py:160-206` `_call_ai_with_tools()` 与 `routes/playground.py:210-254` `_stream_ai_text()` 各自重复了 provider→URL 的映射（`171-181`、`218-228`）和 OpenAI SSE 解析（`241-254`）。
- 通用实现已存在：`ai_providers.py:816-824` `_openai_chat_completions_url`、`ai_providers.py:829-912` `call_custom_openai`（流式、usage、错误体、reasoning）。
- 默认模型选择失效：`routes/playground.py:312-321` 的 `_get_model_cfg()` 先找 `"硅基GLM-5.1"`、`"硅基GLM-5"`、`"硅基Kimi2.6"`（`config.py:320-339` 均不存在），再取 `next(iter(MODELS))`。本 worktree 的 `MODELS` 第一项是 `官3.8h`（provider `gemini`），于是 `_call_ai_with_tools` 走 `provider == "gemini"` 分支，使用 **AiPro** URL/Key（`routes/playground.py:177-181`）。
- `RunRequest.model` 默认空串（`routes/playground.py:35`），前端 `static/playground.js:195-199` 不传 model，所以上述 fallback 是唯一路径。
- `provider == "custom_openai"` 会落入 `else` 抛 `ValueError`（`routes/playground.py:182-183`、`227-228`），而自定义线路正是当前唯一可配置的 OpenAI 兼容 provider（`config.py:274,449-465`）。
- 后端无 Playground 测试（`test_*playground*` 不存在）。

**替代路径**：把 `_call_ai_with_tools` / `_stream_ai_text` 改为调用 `ai_providers` 的通用 helper；模型选择使用 `resolve_model_key()` 或显式支持 `custom_openai` / `gemini` 原生 tools。若继续用 OpenAI tools 格式，至少应把 `custom_openai` 的 `base_url/api_key` 传进去，而不是硬编码 AiPro。

**风险**：中。Playground 是 UI 可达功能（`static/home.html:657`、`static/playground.js:195`），当前在未配置 `aipro_key` 的默认环境下会 401；修复它属于行为变更，且无测试保护。

**建议**：合并到 `call_custom_openai`，修正 `_get_model_cfg`，删除未使用的 `SETTINGS` import；补一条后端测试。

---

### D9. `memory.py` 的 embedding / sentinel 与 `ai_providers.py` 重复，且 URL 拼接不一致

**证据**

- `memory.py:232-263` `get_embedding()`：
  - OpenAI 兼容分支手工拼 `f"{base_url}/v1/embeddings"`（`memory.py:239`）；
  - Gemini 分支手工拼 `...:embedContent?key=...`（`memory.py:255`）。
- `memory.py:567-607` `_call_sentinel_text()`、`memory.py:610-658` `_call_sentinel_vision()` 各自重复 OpenAI `/v1/chat/completions` 与 Gemini `generateContent` 的 URL、headers、payload、错误处理；`memory.py:578,623` 同样手工拼 `/v1/chat/completions`。
- 与 `ai_providers.py:816-824` `_openai_chat_completions_url()` 的规范化规则不一致：如果用户把 `embedding_base_url` / `sentinel_base_url` 填成以 `/v1` 结尾，`memory.py` 会生成 `/v1/v1/embeddings` 或 `/v1/v1/chat/completions`；`ai_providers` 的 helper 会避免重复。
- Gemini 安全设置字面量在三处重复：`ai_providers.py:638-643`（`GEMINI_SAFETY_SETTINGS`）、`memory.py:597-602`、`memory.py:648-653`；生图还有第四处 `image_gen.py:638-643`。
- 替代实现：`ai_providers._openai_chat_completions_url`、`ai_providers.call_custom_openai`、`ai_providers.call_gemini`，以及 `memory._extract_gemini_final_text()`（`memory.py:554-564`）可复用的非流式解析。

**替代路径**：抽一个 `openai_base_url()` 到 `config.py` 或 `ai_providers.py` 并让 `memory.py` 使用；把 Gemini safety 常量移到 `config.py`；为 sentinel 提供“任意 cfg → 非流式文本/视觉”的共享函数（`call_custom_openai` 目前是流式，可加一个 `collect` 包装）。

**风险**：中。`test_embedding_client.py:43-90` 覆盖客户端复用、配置变更、超时；`test_sentinel_routes.py:110`、`test_system_logs.py:244` 覆盖 sentinel。URL 规范化修复会改变“以 `/v1` 结尾”的输入行为（从错误变为正确），需要更新/新增测试。

**建议**：合并 URL 拼接与 safety 常量；保留 Gemini/OpenAI 两个协议分支，但集中到一处。规模约 150 LOC。

---

### D10. ASR：两个同构端点

**证据**

- `routes/voice.py:55-65` `/api/voice/remote-asr`：读文件 → `transcribe_audio(..., timeout=15)` → 返回 `{text}` 或 `{text:"", error}`。
- `routes/voice.py:68-79` `/api/voice/transcribe`：同样的逻辑，仅默认文件名和 timeout 不同。
- 两个端点都有真实前端消费者：
  - `/api/voice/remote-asr`：`static/chat.js:847`、`static/voice-call.js:638`；
  - `/api/voice/transcribe`：`static/chat.js:5871`、`static/chatroom.js:2129,8197`、`static/table-voice.js:67`、`static/video-call.js:806`、`AionApp/.../WidgetAsrClient.java:50`。
- `test_asr.py:91-96` 同时调用两个函数，验证共享 ASR 配置。

**替代路径**：两者都落到 `asr.transcribe_audio()`（`asr.py:133-157`），已是统一实现。

**风险**：低。保留两个 URL 以兼容客户端，只合并函数体/提取一个 `_transcribe_upload(file, default_name, timeout)` helper。

**建议**：合并实现，保留两个路由别名；不要删除任一路径（有外部客户端依赖）。

---

### D11. 私聊/聊天室：重复的请求校验与错误文案

**证据**

- 编辑消息：
  - `routes/chat.py:1320-1338`：空内容 400（`1322-1323`）、404（`1329`）、角色 400（`1331`）；
  - `routes/chatroom.py:3317-3335`：相同三段校验（`3320-3321,3327,3329`），仅表名/角色名不同。
- 反馈：
  - `routes/chat.py:1361-1393`：rating 校验（`1365-1366`）、reason 必填（`1367-1368`）、404（`1375`）、assistant 校验（`1376-1377`）；
  - `routes/chatroom.py:3338-3375`：相同 rating/reason/404（`3342-3345,3356`），角色规则因房间类型不同（`3357-3363`）。
- 表情/已阅章：
  - `routes/chat.py:4418-4452`；
  - `routes/chatroom.py:5245-5282`。
- 文案逐字重复：`"内容不能为空"`（`chat.py:1323` / `chatroom.py:3321`）、`"rating must be like or dislike"`（`1366` / `3343`）、`"reason is required"`（`1368` / `3345`）、`"only AI messages can receive user reactions"`（`4424` / `5251`）、`"only AI messages can be stamped"`（`4448,4469` / `5278,5297`）。

**替代路径**：提取 `normalize_feedback(rating, reason)`、`require_message_exists(row)`、`require_ai_actor(row, scope)` 到共享模块；表名/角色差异用参数表达。

**风险**：低-中。两个模块的表结构、广播事件不同；合并时只共享校验、不共享 DB 写入。现有测试覆盖设置/路由较多，但未见这两组端点的逐条测试。

**建议**：合并校验 helper，约 40 LOC；保持两个路由和各自广播逻辑不变。

---

### D12. 两套记忆写接口：`routes/memories.py` vs `routes/memory_library.py`

**证据**

- 旧/独立 API：`routes/memories.py:310-433`
  - `POST /api/memories`（`310-342`）
  - `PUT /api/memories/{mem_id}`（`344-376`）
  - `PATCH .../kind`、`DELETE`、`PATCH .../unresolved`（`378-433`）
- 新 API：`routes/memory_library.py:166-210`（`POST/PUT /api/memory-library/{store}`）。
- 前端已迁移：`static/memory.html:166` 只加载 `memory-library.js`；`static/memory-library.js:12` 使用 `/api/memory-library/{store}`。全仓 `static/` 中没有 `POST/PUT /api/memories` 的调用（仅有 `GET /api/memories/by-conv` 于 `static/chat.js:3625`，以及 calendar-compression 子路径）。
- 旧 CRUD 没有测试引用（`grep test_*.py "api/memories'"` 无命中）。
- 但仍可能有外部 API 客户端/旧版本 App 使用；仓库内无证据。

**替代路径**：`routes/memory_library.py`。

**风险**：中。删除会改变公开 HTTP API；没有测试/前端证据，但无法排除外部客户端。`routes/memories.py` 中 `compress-daily`、`calendar-compression`、`digest`、`by-conv` 仍有使用（`test_daily_compression_safety.py`、`static/memory-compression.html:406,497,511,553`、`static/chat.js:3625`），**只能删 CRUD 部分**。

**建议**：needs-verification。先标记 deprecated/加日志观察，再删 `POST/PUT/PATCH/DELETE /api/memories`；保留压缩、摘要、by-conv 路由。

---

### D13. `model_transport_modes`：只写不读的配置面

**证据**

- `config.py:276` `MODEL_TRANSPORT_MODES = {"legacy", "safe_live"}`；
- `config.py:353-363` `normalize_model_transport_modes()`；
- `config.py:490-497` `model_supports_safe_live()`（`return key in MODELS`，对可见列表恒真）与 `resolve_model_transport_mode()`（恒 `return "safe_live"`）。
- API 仍接受/返回：`routes/settings.py:114`（Pydantic 字段）、`198`（GET 返回规范化值）、`397-398`（PUT 保存）。
- 前端已退役：`static/settings.html:1130-1133` 固定渲染“已统一启用，无需逐个设置”，`1135-1137` `collectModelTransportModes()` 恒返回 `{}`。
- 所有调用方对 `resolve_model_transport_mode()` 的比较都是常量：`routes/chat.py:1669,2428,3967,4550`、`routes/chatroom.py:4158,4439,4645`、`schedule.py:791,812,1160,1180`、`camera.py:1807,2075`。

**替代路径**：直接使用字符串常量 `"safe_live"`；删除设置字段和前端收集函数。

**风险**：低。API schema 删除字段可能影响旧客户端；建议先停止保存、再删字段。

**建议**：needs-verification；低优先级清理。`resolve_model_transport_mode` 本身调用点很多，不建议大改。

---

### D14. `DEFAULT_MODEL` 是已退役的模型 ID

**证据**

- `config.py:487` `DEFAULT_MODEL = "Gemini-3.5-flash"`。
- 运行时验证：`config.DEFAULT_MODEL in config.MODELS == False`；`config.resolve_model_key(config.DEFAULT_MODEL)` 返回第一个可见模型 `官3.8h`。
- `resolve_model_key()` 的 fallback 逻辑在 `config.py:515-525`：先查 key，再查 `DEFAULT_MODEL`，再取 `iter_visible_models()` 第一项。
- 大量模块直接把 `DEFAULT_MODEL` 写入数据库/日志，例如 `autonomy.py:422-423,437,1047`、`camera.py:1943`、`memory.py:1117-1118`、`persona_evolution.py:509`、`date_theater.py:756`、`fund.py:333`。
- 同类退役 ID：`routes/seeky.py:24` `DEFAULT_SEEKY_MODEL = "Gemini-3.1-lite" if ... in MODELS else DEFAULT_MODEL`，实际也回落到 `DEFAULT_MODEL`。

**替代路径**：`next(iter(iter_visible_models()))[0]`，或显式选一个真实 key（如 `"官3.8h"`），或把 `DEFAULT_MODEL` 改为从 `MODELS` 派生。

**风险**：低。多数路径最终经过 `resolve_model_key()`；直接写库的值只是展示/审计字段。`test_date_theater.py:205` 断言字符串 `"Gemini-3.5-flash"`，需同步。

**建议**：把 `DEFAULT_MODEL` 改为真实可见 key（或派生函数）；修正 `DEFAULT_SEEKY_MODEL`。

---

### D15. 退役 FlowAI 模型与迁移 shim

**证据/结论**

- `config.py:72-81` `RETIRED_FLOWAI_MODELS` + `validate_flowai_model()`；`config.py:88-91` 旧 settings 自动迁移（`flowai_image_model` → `seedream_5_5`，`image_gen_provider == "grok"` → `"existing"`）。
- `test_flowai_image_gen.py:57-67` 明确覆盖：旧模型保存后读取会升级，新保存会被拒绝；`future_image_v1` 不受影响。
- **建议保留**。这是有效的数据迁移，不是死代码。
- `config.py:277-278,500-506` 的 CLI 废弃标记见 D3；`config.py:517-518` 的 `AGY ·` → `AGY ACP ·` 改名、`chatroom.py:92-93` 的兼容、`routes/settings.py:43` 的 `AGY ·` 目录键都是旧选择迁移，**建议保留**。

---

### D16. 重复/无缓存的配置读取

**证据**

- `config.load_worldbook()`（`config.py:215-225`）在生产代码中有 85 处调用；`chatroom.load_chatroom_config()`（`chatroom.py:217-225`）有 67 处。两者每次调用都执行 `Path.exists()` + `read_text()` + `json.loads()`。
- 示例：`autonomy.py:339,492`、`camera.py:1306,1915,2565`、`chatroom.py:239,240,964`。
- `qq_social/context.py:82` 在子进程中主动 `SETTINGS.update(load_settings())`，这是跨进程刷新，属于必要行为，不是重复。

**替代路径/建议**：可选地按 `st_mtime_ns` 缓存 worldbook/chatroom config，写入时主动失效；但要注意这些函数返回可变 dict，很多调用方会直接修改后保存。当前不建议在本盘点中直接改。风险中，收益中等。

**结论**：保留现状；若要做性能优化，另开任务并补并发测试。

---

### D17. `monthly_chat_archive.py`：仅测试可达

**证据**

- `aion-chat/monthly_chat_archive.py:1` 文档字符串为 “One-time, transactional monthly archive for private and group chat windows.”；433 行。
- 唯一 import：`aion-chat/test_monthly_chat_archive.py:7`，调用 `135,191`。
- 无 `if __name__ == "__main__"`、无 `argparse`、无 `sys.argv`（grep 无命中），也不是任何启动脚本的子进程（全仓 grep `archive_chat_windows` 只有上述两处）。

**替代路径**：无；这是一次性数据归档/校验工具。

**风险**：中。“monthly” 命名暗示可能在每月手动运行；如果维护者仍用它做数据归档，删除会丢失带外键校验的迁移逻辑。

**建议**：needs-verification。若已执行完毕，删除模块和测试；若要保留，移到 `aion-chat/scripts/` 并加 `README`/`__main__` 入口，明确为人工工具。

---

### D18. `aion-chat/scripts/` 一次性恢复脚本

**证据**：10 个文件、共 1834 行，均无仓库内引用：

- `archive_original_recovered_database.py`
- `merge_theater_tts_cache.py`
- `recover_chrome_cache_assets.py`
- `recover_recycle_theater.py`
- `recover_recycle_theater_audio.py`
- `restore_original_memory_state.py`
- `restore_original_social_diary_state.py`
- `restore_required_data_from_backup.py`
- `verify_original_memory_state.py`
- `verify_original_social_diary_state.py`

**建议**：needs-verification → 归档到 `scripts/archive/` 或删除。它们不影响运行时，但增加仓库噪音和误运行风险。

---

### D19. 文档与脚本中的过时/重复内容

**证据**

1. **已移除的 Gemini CLI 教程**：
   - `Gemini CLI管线部署教程.md` 与 `说明&教程/Gemini CLI管线部署教程.md` 内容完全相同（md5 `25a45a594d0339629f05aa51cbdf7e34`）；
   - `Gemini CLI管线部署教程.md:139` 声称 `config.py` 有 `CLI-2.5pro/CLI-3.1pro/CLI-2.5flash`；`156-157` 列出这些模型；`80,96,217-218,233,256` 教用户 `npm install -g @google/gemini-cli` 并 OAuth 登录。
   - 实际 `config.py:320-339` 已无这些模型；`ai_providers.py:2132-2134` 不可达（D3）。
2. **根目录与 `说明&教程/` 重复副本**：
   - `微信接入部署教程.md`：相同 md5 `79c97e453e7660e3b94a62736b4c1720`；
   - `朋友接入智能家居教程.md`：相同 md5 `eb18f6167ab8297a964564a4bae28ef6`；
   - `AI好友串门使用说明.md`：`说明&教程/` 与 `docs/` 相同 md5 `48104ba65d0daa2ee5cd316232819be3`；
   - `局域网多端同步方案.md`：仅空白差异（`diff` 仅 3 行空格）；
   - `无障碍截屏自动恢复说明.txt`：内容有漂移（root 版本缺 “银行等敏感界面” 和 ADB 提示），需要人工合并。
3. **README/配置说明过时**：
   - `README.md:11` 仍把 “Gemini CLI（本地子进程调用，免费 OAuth 认证）” 列为当前 AI 接口；`README.md:1644` 仍给安装命令；
   - `README.md:11` 的 `硬基流动` 是 `硅基流动` 的错别字；同段“AI 生图”模型 `gemini-3.1-flash-image-preview` 与代码 `IMAGE_GEN_MODEL = "gemini-3.1-flash-lite-image"`（`image_gen.py:20`）不一致；
   - `模型预设.txt` 宣称 `Pro/zai-org/GLM-5（已内置）`、`Pro/moonshotai/Kimi-K2.5（已内置）`，但 `config.py:321` 的硅基对话模型已注释掉；
   - `给朋友的部署教程.md:80,230-236` 仍暗示可用硅基流动做聊天模型，实际只剩 TTS/ASR（`tts.py:289`、`asr.py:16`）。
4. **前端残留**：`static/image-studio.js:16` 的 `PROVIDER_NAMES.grok = 'Grok'`，但 `image_gen.py:23` 的 `STUDIO_PROVIDERS` 已无 `grok`。

**替代路径**：保留 `说明&教程/` 作为唯一用户文档入口；删除根目录重复副本；把 Gemini CLI 教程移入 `docs/history/` 或删除；更新 README 技术栈与 `模型预设.txt`。

**风险**：无运行风险；仅影响用户按文档安装无效依赖。删除根副本前确认没有外部链接（仓库内 README 未链接这些文件）。

**建议**：删除/归档 Gemini CLI 教程两份；根目录重复文档各保留一份；更新 README 与模型预设。

---

### D20. 过时测试与前端残留（会直接失败）

**证据**

1. `test_grok_cli.py:74-81`：断言 `len(rows) == 4`，运行期 `MODELS` 中 `grok_cli` 行数为 0；实跑失败 `AssertionError: 0 != 4`。`test_grok_cli.py:96-98`、`122` 还调用已删除的 `ai_providers.stream_ai("Grok · 4.7")` / `ai_providers.call_grok_cli`。
2. `test_grok_image_gen.py:8` import 死模块 `grok_image_gen`。
3. `test_deprecated_cli_models.py:101-105` 断言 `config.BUILTIN_MODELS["Codex"]` 存在，但 `config.py:320-339` 只有 `Codex-5.6-Sol` 等，`"Codex"` 不存在（会 `KeyError`）。`test_deprecated_cli_models.py:84-97` 依赖 `call_gemini_cli`。
4. `test_model_transport_settings_ui.js:27-41` 从 `static/settings.html` 截取 `renderGrokReasoning()`，该函数已删除；实跑 `node test_model_transport_settings_ui.js` 报 `ReferenceError: renderGrokReasoning is not defined`。同文件 `78-82` 还断言 `imageGenGrokHint`，该元素也不存在。
5. `static/image-studio.js:16` 的 `grok` 展示名无对应 provider。
6. `test_elevenlabs_voice.py:124-126` 依赖 `routes.chatroom._normalize_cli_bubble_breaks`（D6）。
7. `test_random_model_pool.py:42` 用 `gemini_cli` 作为废弃 provider fixture；若保留 `DEPRECATED_MODEL_PROVIDERS` 则无需改。

**建议**：删除 `test_grok_cli.py`、`test_grok_image_gen.py`；修正 `test_deprecated_cli_models.py`（删除 Codex 遗留断言、移除 `call_gemini_cli` fallback 用例或改为断言 resolve）；从 `test_model_transport_settings_ui.js` 删除 `renderGrokReasoning` 与 `imageGenGrokHint` 段；删除 `static/image-studio.js:16`；更新 `test_elevenlabs_voice.py:124-126`。

---

## 重复路径的结论性说明（TTS / ASR / Embedding）

- **TTS**：路由已集中在 `tts.py:274-404`（siliconflow/minimax/edge/elevenlabs 分支），上层 `synthesize_text_to_mp3`（`tts.py:407-467`）、`TTSStreamer`（`tts.py:488+`）统一；`elevenlabs_tts.py` 是独立 keepsake 通道（`expressive_voice.py:178-180`）。**没有需要删除的重复实现**，不要合并不同厂商 API。
- **ASR**：已集中在 `asr.py:133-157`；唯一重复是 `routes/voice.py` 的两个同构端点（D10）。
- **Embedding**：已集中在 `memory.get_embedding()`（`memory.py:232-263`）；没有第二套 embedding 实现。重复的是 URL 拼接规则与 Gemini safety 常量（D9）。
- **OpenAI 兼容 HTTP**：真正的重复集中在 `ai_providers.py` 的 `call_siliconflow`/`call_aipro`、`routes/playground.py` 的两个函数、`memory.py` 的 sentinel/embedding、`image_gen.py` 的 Gemini 调用；统一目标是 `call_custom_openai` + `_openai_chat_completions_url` + 一个共享 Gemini safety 常量。

---

## 优先级行动清单

### P0 — 零/低风险，建议立即删除

1. `aion-chat/grok_cli.py`、`aion-chat/grok_image_gen.py`（D1）。
2. `aion-chat/test_grok_cli.py`、`aion-chat/test_grok_image_gen.py`（D20）。
3. `aion-chat/pat_commands.py`（D2）。
4. `ai_providers.py` 未使用 import `CodexAppServerEvent`；`memory.py:11` 的 `get_key, get_sentinel_config`；`routes/playground.py:15` 的 `SETTINGS`（D7）。
5. `static/image-studio.js:16` 的 `grok` 标签；`test_model_transport_settings_ui.js` 的 Grok 段（D20）。
6. 删除/归档两份 Gemini CLI 部署教程；合并根目录重复文档（D19）。

### P1 — 低-中风险，按依赖顺序清理

7. 删除 `call_gemini_cli` 及其专属 helper、`stream_ai` 分支、设置页 `gemini-cli-tools` 与前端开关（D3）。
8. 删除 `routes/chatroom._normalize_cli_bubble_breaks` 及相关调用/常量/import（D6）。
9. 删除 `call_siliconflow`/`call_aipro` 与分发分支，测试改指向 `call_custom_openai`（D4）。
10. 合并 `routes/voice.py` 两个 ASR 端点实现（D10）。
11. 修正 `DEFAULT_MODEL` / `DEFAULT_SEEKY_MODEL`（D14）。
12. 合并 Playground 的 OpenAI 兼容调用并修复模型选择（D8，需补测试）。

### P2 — needs-verification / 中等重构

13. 删除旧 `antigravity_cli` 子进程传输，保留共享 helper（D5）。
14. 合并 `memory.py` 的 URL 拼接 / Gemini safety 常量（D9）。
15. 合并私聊/聊天室的共享校验（D11）。
16. 评估删除 `POST/PUT/PATCH/DELETE /api/memories` CRUD（D12）。
17. 评估删除 `model_transport_modes` API 字段（D13）。
18. 决定 `monthly_chat_archive.py` 与 `aion-chat/scripts/` 一次性脚本的归档策略（D17/D18）。
19. 可选：worldbook/chatroom config 的 mtime 缓存（D16）。

---

## 验证方法与残余风险

- **import 图**：对 `aion-chat/**/*.py` 建 AST import 表，排除 `test_*.py`，结果为 `grok_image_gen`、`monthly_chat_archive`、`pat_commands` 无生产 importer（`main.py` 为入口、`taobao_native_mcp.py` 由 `taobao_shopping.py:240` 以子进程脚本方式启动，均属正常）。
- **运行时枚举**：`python -I -c "import config; print({v['provider'] for v in config.MODELS.values()})"` 在本 worktree 得到 `{'codex_cli','gemini'}`；`DEFAULT_MODEL in MODELS` 为 `False`。
- **测试实跑**：`python -m unittest test_grok_cli` 失败（`0 != 4`）；`node test_model_transport_settings_ui.js` 失败（`renderGrokReasoning is not defined`）。其余 Python 测试因本机缺少 `httpx` 无法完整执行，报告中的相关结论基于静态调用链。
- **未覆盖风险**：
  - 外部客户端可能直接调用 `/api/memories` CRUD（D12）或直接 import `call_siliconflow`（D4）。
  - `antigravity_cli` 旧传输可能是维护者保留的手动回退（D5）。
  - `monthly_chat_archive.py` 可能是尚未执行完的人工迁移工具（D17）。
  - 删除 `model_transport_modes` 字段会影响旧设置客户端的 PUT 兼容性（D13）。
- **未修改任何生产代码**；本报告只读调查。

## 附：关键证据速查

| 主题 | 命令/位置 |
|---|---|
| Grok 移除提交 | `git show d810c64 -- aion-chat/ai_providers.py aion-chat/config.py aion-chat/image_gen.py` |
| `MODELS` provider 集合 | `config.py:320-339,436-441,444-465` |
| 废弃 provider | `config.py:277-278,500-506` |
| 不可达 provider 分支 | `ai_providers.py:2114,2126,2132,2135` |
| 通用 OpenAI 兼容实现 | `ai_providers.py:816-824,829-912` |
| 旧 Gemini CLI 实现 | `ai_providers.py:1172-1325` |
| 旧 antigravity CLI 传输 | `ai_providers.py:1329-1380`; `antigravity_cli.py:343-559` |
| Playground 重复路径 | `routes/playground.py:160-254,312-321` |
| Memory sentinel/embedding | `memory.py:232-263,567-658` |
| 双 ASR 端点 | `routes/voice.py:55-79` |
| 双记忆写接口 | `routes/memories.py:310-433`; `routes/memory_library.py:166-210` |
| 旧测试失败 | `test_grok_cli.py:74-81`; `test_model_transport_settings_ui.js:27-41` |
