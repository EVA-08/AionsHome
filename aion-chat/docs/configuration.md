# 配置与密钥

本页说明 AionsHome 的配置边界、一次性迁移、环境变量、设置 API 契约，以及新增配置项时要改哪里。面向部署者和维护者；运行时行为以 `aion-chat/config.py` 与 `aion-chat/config_store.py` 为准。

## 两个文件，一个读取入口

运行时只认 `DATA_DIR` 下的两个文件（默认 `aion-chat/data/`，可用 `AIONSHOME_DATA_DIR` 指向其他目录）：

| 文件 | 内容 | 是否进 Git |
| --- | --- | --- |
| `config.json` | 非密钥配置，只保存覆盖项；按 `core` / `integrations` / `models` 分组 | 忽略 |
| `secrets.json` | 扁平密钥名到值的映射，只放密钥 | 忽略 |

两者都必须带 `"schema_version": 1`。默认值只存在于代码（`config_store.py` 的 Pydantic 模型），文件里没有写的字段自动使用代码默认值；写回的值如果等于默认值，会从覆盖项里消失。未知字段、类型错误或缺失必填项在加载时直接失败，错误信息包含文件与字段路径（例如 `config.json:core.temperature: ...`），不会运行到一半才报错。

`config.json` 示例结构：

```json
{
  "schema_version": 1,
  "core": {
    "temperature": 0.8,
    "image_gen_enabled": false,
    "home_layout": {"version": 3, "positions": {}, "folders": {}}
  },
  "integrations": {
    "tavily": {"enabled": true},
    "home_assistant": {
      "control_enabled": false,
      "events_enabled": false,
      "url": "",
      "dry_run": true,
      "allowed_domains": []
    }
  },
  "models": {
    "custom_routes": [],
    "image_presets": [],
    "defaults": {},
    "fallbacks": {},
    "sentinel": {"route": "original", "base_url": "", "model": ""}
  }
}
```

`secrets.json` 使用**扁平密钥名**，不要嵌套：

```json
{
  "schema_version": 1,
  "secrets": {
    "gemini_key": "",
    "tavily_api_key": "",
    "integrations.location.amap_key": "",
    "integrations.home_assistant.token": "",
    "custom_model_routes.<route_id>.api_key": "",
    "image_gen_api_presets.<preset_id>.api_key": "",
    "integrations.mcp.servers.<server_id>.headers.<header_name>": ""
  }
}
```

自定义线路与生图预设的 `api_key` **只**存在于 `secrets.json` 的同 id 扁平键里；`config.json` 中的条目不得带 `api_key`。`secrets.json` 在 POSIX 上创建为 `0600`；Windows 上按最佳努力限制 ACL，失败只记录 warning，不阻塞保存。写入通过同目录临时文件 + `os.replace`，并持有 `.config.lock` 跨进程锁；任一校验失败时两个文件都保持原样。

## 示例配置

仓库提供一份不含密钥、可直接通过校验的示例：[`aion-chat/config.example.json`](../config.example.json)。它可以整体复制为 `aion-chat/data/config.json` 后按需删改：

```bash
mkdir -p aion-chat/data
cp aion-chat/config.example.json aion-chat/data/config.json
```

不要把任何 Key、Token、Cookie 写进这个文件或复制后的 `config.json`；密钥只进 `secrets.json`（通常通过设置页写入）。示例由默认测试 `aion-chat/test_config_example.py` 校验，必须始终满足当前 schema，且不得出现已知密钥名、`api_key` 字段或密钥形值。

## 能力默认与显式 fallback

`models.defaults` 与 `models.fallbacks` 是非密钥的可选配置，默认都是空对象；留空时行为与 P3 之前完全一致。当前没有设置页 UI，直接编辑 `config.json`：

```json
"models": {
  "defaults": {
    "chat": "官neon",
    "tts": "siliconflow",
    "asr": "openai",
    "image": "gemini",
    "embedding": "gemini",
    "search": "tavily"
  },
  "fallbacks": {
    "chat": ["官3.8h", "官hydrogen"],
    "image": ["codex", "gemini"]
  }
}
```

- `defaults` 中的 `chat` 写**模型 key**；其他能力写 **Provider id**。未配置或值无效时沿用原有核心默认：chat 为 Catalog 第一个可见模型，TTS 仍由 voice 前缀决定（`edge:` / `minimax:` / `elevenlabs:` / 无前缀走硅基流动），ASR 为设置里的接口类型，生图为当前生图线路，Embedding 为已配置的自定义地址或 Gemini，搜索为 Tavily。
- `fallbacks[capability]` 是**有序**列表，仅当列表非空时才会在失败后按顺序尝试。会回退的错误分类：Config / Auth / RateLimit / Timeout / Upstream；**不会**回退：Cancelled / BadRequest。聊天流式一旦已经输出可见正文就停止回退，避免两段回复拼接。
- 没有隐式跨 Provider 回退：Codex / FlowAI 生图失败不切线路等现有行为不变。每次尝试都单独记录用量；最终错误只列出尝试过的 Provider id，不包含任何密钥。
- 这两个字段保存在 `config.json`；后续任何设置保存都会保留手写的值，清空为空对象即恢复迁移前行为。

### 只启用自定义线路（单提供方部署）

`models.visible_providers` 是可选的白名单；留空表示所有模型可见。设为
`["custom_openai"]` 时，内置 Gemini/Vertex/Codex 与 ACP 目录都不会出现在
可见模型列表里。adapter 代码仍然保留，只是不再被默认选中。示例：

```json
{
  "models": {
    "custom_routes": [{
      "id": "grok",
      "name": "xAI Grok",
      "base_url": "https://api.x.ai/v1",
      "models": [{
        "key": "Grok-4.7",
        "model": "grok-4.7",
        "vision": true,
        "audio": false,
        "use_default_reasoning_effort": true
      }]
    }],
    "defaults": {"chat": "Grok-4.7", "embedding": "custom_openai", "image": "openai_api"},
    "fallbacks": {},
    "visible_providers": ["custom_openai"]
  }
}
```

`default_model_key()` 会先读 `models.defaults.chat`，再退回第一个可见模型。
自定义线路的密钥仍存 `secrets.json` 的
`custom_model_routes.<route_id>.api_key`，不要写进 `config.json`。

## 一次性导入旧配置

旧的 `settings.json`、`location_config.json`、`xhs_lite_config.json`、`home_assistant_mcp.json`、`mcp_servers.json` 等文件**运行时不再读取**。迁移只在操作者显式执行一次导入脚本时发生：

- 默认是 dry-run：只打印映射摘要，不创建、不修改任何文件。
- `--apply` 才写 `config.json` 与 `secrets.json`。
- 目标文件已存在时拒绝写入；加 `--force` 会先写 `*.bak-<timestamp>` 备份再原子替换。
- 源文件从不删除、改名或修改；导入失败时旧配置仍然可用。
- 未映射字段与冲突逐项打印，不会静默丢弃；摘要只包含密钥名，不包含密钥值。
- 旧 `settings.json` 里的 `image_gen_base_url` / `image_gen_api_key` / `image_gen_model` 在没有预设时会合成一个 `default` 生图预设。

在仓库根目录执行（脚本路径是 `scripts/import_legacy_settings.py`，默认数据目录是 `aion-chat/data`）：

```bash
# 1. 先预览（dry-run，默认行为）
python scripts/import_legacy_settings.py --data-dir aion-chat/data

# 2. 确认映射后写入
python scripts/import_legacy_settings.py --data-dir aion-chat/data --apply

# 3. 目标已存在、确认要覆盖时（先备份）
python scripts/import_legacy_settings.py --data-dir aion-chat/data --apply --force

# 可选：机器可读摘要（同样不含密钥值）
python scripts/import_legacy_settings.py --data-dir aion-chat/data --json
```

如果使用仓库虚拟环境，把 `python` 换成 `.venv/Scripts/python.exe`（Windows）或 `.venv/bin/python`（POSIX）。使用 `AIONSHOME_DATA_DIR` 部署时，把 `--data-dir` 指向同一个目录。

`GET /api/settings` 的 `legacy_import_detected` 只在 `config.json` 不存在且任一旧配置文件存在时为 `true`；导入后自然变为 `false`，不需要标记文件。设置页会在此时显示导入提示。

## 环境变量 allowlist

只有下列变量参与配置，未列出的环境变量不会覆盖任何设置。环境变量值**永远不会写回** `config.json` / `secrets.json`。

| 环境变量 | 映射到 | 类别 / 说明 |
| --- | --- | --- |
| `TAVILY_API_KEY` | `secrets.json` 的 `tavily_api_key` | 密钥 |
| `HA_URL` | `config.json` 的 `integrations.home_assistant.url` | 非密钥；末尾 `/` 会去掉 |
| `HA_DRY_RUN` | `config.json` 的 `integrations.home_assistant.dry_run` | 非密钥布尔；`1/true/yes/on` 与 `0/false/no/off`，无效值忽略并 warning |
| `HA_TOKEN` | `secrets.json` 的 `integrations.home_assistant.token` | 密钥 |
| `CODEX_HOME` | `config.json` 的 `integrations.codex.home` | 只读探测 Codex 登录目录 |
| `OPENCLAW_HOME` | `config.json` 的 `integrations.wechat.openclaw_home` | 只读探测 OpenClaw 目录 |
| `VERTEX_CREDENTIALS_PATH` | `config.json` 的 `models.vertex_credentials_path` | Vertex 服务账号 JSON 路径；默认 `%LOCALAPPDATA%/AionsHome/credentials/vertex.json` |

优先级固定为：

```
环境变量 > secrets.json > config.json > 代码默认值
```

密钥的有效值按“环境变量 > `secrets.json` > 空”解析；非密钥配置先合并代码默认值与 `config.json`，再叠加环境变量。`GET /api/settings` 的 `secret_sources` 会为顶层密钥标记 `env` / `file` / `none`，因此“文件里清除了、但环境变量仍在提供”时，界面仍显示 `env` 且 `secrets_configured` 为 true。

## 设置 API 契约

### `GET /api/settings`

保持扁平响应以兼容设置页，同时新增配置状态字段：

- 非密钥字段与嵌套 `image_gen_api_presets` / `custom_model_routes`；嵌套项只含 `api_key_masked`，永不返回 `api_key`。
- 顶层密钥以 `<name>_masked` 形式返回，响应递归不出现任何密钥原文。
- `secrets_configured`：顶层密钥名 → 是否有效配置。
- `secret_sources`：顶层密钥名 → `"env" | "file" | "none"`。
- `config_schema_version`：当前为 `1`。
- `legacy_import_detected`：是否需要先运行一次性导入。
- `integrations`：集成 id → `{enabled, ready, reason}`。`enabled=false` 时 `ready` 恒为 `false`、`reason` 为“未开启”；`ready=false` 时 `reason` 是可直接展示的中文缺失原因。状态探测只做本地配置/文件/模块/二进制检查，不联网、不启动子进程。六个 Capability 相关的 id（`dashscope_asr`、`minimax_tts`、`elevenlabs`、`expressive_voice`、`codex_image`、`flowwall_image`、`tavily`）由 Provider Registry 提供，其余集成仍由 `integration_registry` 提供；两者的 `enabled/ready/reason` 语义一致。
- `GET /api/models` 的条目由 Model Catalog 生成；响应字段（`key`、`provider`、`custom`、`route_name`、`transport_mode`、`supports_safe_live`）与 relay 线路置后的排序保持不变。

### `PUT /api/settings`

- 三态语义：字段缺省或显式 `null` = 保留原值；非空字符串/值 = 写入；空字符串 = 清除。
- 嵌套预设与线路按 `id` 匹配：缺省 Key = 沿用已存 Key；显式空串 = 清除；新条目没有 Key 时 400；回显的 `api_key_masked` 不会被当作 Key 写回。
- `clear_secrets: list[str]`：显式删除密钥；名称未知时 400。
- 未知配置字段或未知密钥名返回 400，不会静默忽略拼写错误。
- 所有字段（Pydantic、生图预设、ASR、音色格式、自定义线路、跨字段一致性）先整体校验，再在同一把锁内写两个文件；任一失败返回 400，磁盘与内存状态都保持不变。
- 其他设置开关端点（温度、视频通话、生图、写歌、桌宠、健康分享、微信桥接等）保留原 URL，但内部都调用同一个 store。

`GET/PUT /api/settings/wechat-bridge` 也不再返回 Webhook / 入站 / OpenClaw Token 原文，改为 `*_masked`、`*_configured`、`*_source` 结构。

## 维护：新增一个集成

1. 在 `aion-chat/config_store.py` 定义该集成块的 `_StrictModel`（默认值写在字段上），并把字段加入 `IntegrationsConfig`。这样它自动获得 `schema_version`、`extra="forbid"` 校验与原子写入。
2. 如果设置页或既有端点仍使用扁平字段名，在 `_FLAT_CONFIG_PATHS` 增加“扁平键 → 嵌套路径”的映射；不需要扁平兼容时省略。
3. 在 `aion-chat/integration_registry.py` 增加 `IntegrationSpec`：id、显示名、`enabled_path`、必需密钥/配置/本地依赖，以及中文缺失原因。注册表只允许廉价本地检查。
4. 如果集成有密钥，按下一节注册密钥名，并在业务代码中通过 `config.get_secret(name)` 读取。
5. 业务模块通过 `config.get_integration(section)` 读取、`config.update_integration(section, updates)` 写入；不要直接 import `config_store` 或读写 JSON。

## 维护：新增一个密钥

1. 在 `config_store.py` 的密钥注册表登记：顶层名加入 `_TOP_LEVEL_SECRET_NAMES`，固定嵌套名加入 `_EXTRA_EXACT_SECRET_NAMES`，动态 id 形态加入 `_SECRET_NAME_PATTERNS`。未登记的名称会被 `secrets.json` 校验拒绝。
2. 业务代码只用 `config.get_secret(name)` 读取；`SETTINGS` 是只读且不含密钥的兼容视图，不能放进密钥，也不能写。
3. 序列化自动派生：顶层密钥的 `<name>_masked` 来自 `config.TOP_LEVEL_SECRET_NAMES`（`settings_serialization.SECRET_FIELDS`）；嵌套预设/线路的 `api_key_masked` 来自 `NESTED_SECRET_FIELDS`。不要手工维护掩码字段清单。
4. 如果需要环境变量覆盖，在 `config_store._SECRET_ENV_MAP` 增加映射；环境变量值不会写回文件。
5. 如果该密钥来自旧配置，在 `legacy_settings_import.py` 增加映射，并补导入测试。
6. 写入方使用 `config.apply_settings(...)`、`config.update_config(...)`、`config.update_integration(...)`、`config.set_secret(...)`、`config.clear_secret(...)`；`SETTINGS[...] = ...` 会立即抛出 `TypeError`。

## 运行时状态不是配置

下列文件是运行时状态或缓存，不是 Config，不要搬进 `config.json`，也不要在设置 API 里暴露：

- `xhs_lite_runtime.json`：小红书登录账号展示状态。
- `wechat_runtime.json`：微信路由、绑定、待处理握手/图片、最后发送与模式会话。
- `idle_autonomy_state.json`：闲暇自主安排的调度状态。
- `fund_cache.json`、`xhs_lite_runs.jsonl`、`*_state.json`、各类缓存、数据库与聊天索引等。

第三方工具自己拥有的登录态（Codex / Gemini / OpenClaw 账号、Vertex 服务账号 JSON、QQ worker 的 `management.key`）也不复制进 `secrets.json`；它们只作为就绪探测目标。

## 排错

- 启动时报 `config.json:<path>: ...` 或 `secrets.json:<path>: ...`：按提示修正字段；未知字段不会被忽略，删除或改对名称后再启动。
- 设置页提示“检测到旧配置”：运行上面的 dry-run，确认映射后加 `--apply`。运行时不会回退去读旧文件。
- 清除了密钥但状态仍显示“由环境变量提供”：说明对应环境变量仍在生效，文件清除不会改变有效值。
- 配置文件损坏：服务不会自动覆盖用户文件；先备份再修正，或从 `config.example.json` 重新开始。
