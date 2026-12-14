# P4 模块结构地图（camera / xhs / autonomy / routes.chat / routes.chatroom）

本文件记录 P4 阶段（issue #62）拆分完成后的模块边界与依赖方向。P4 只做行为保持的结构拆分，不新增功能、不改 HTTP / SSE / 数据库契约。行数上限与依赖方向由 `aion-chat/test_structural_guard.py` 固定。

## 依赖方向

```
routes/chat, routes/chatroom  (HTTP: 解析、校验、状态码、响应、SSE 封装)
        │
        ▼
services/                     (业务编排；不 import FastAPI/starlette)
        │
        ├──▶ repositories/    (只接收数据库句柄，返回普通行/字典)
        └──▶ providers/       (P3 外部调用层；repositories 不得调用)
```

- 路由子模块只做 HTTP，不直接写 SQL；SQL 在 `repositories/`。
- `services/` 使用 config 快照、共享纯函数模块与现有基础设施，但不 import FastAPI / starlette。
- `repositories/` 不 import FastAPI、HTTP 客户端、Provider、`services/` 或 `routes/`；不发起子进程。
- `camera/`、`xhs/`、`autonomy/` 是能力包，位于路由之下，不得 import P4 路由包（尤其 camera 旧有的 `routes.chatroom` 反向依赖已移除）。
- 规模上限对 P4 范围（`camera/`、`xhs/`、`autonomy/`、`routes/chat/`、`routes/chatroom/`、`services/`、`repositories/`）生效：普通运行时模块 ≤1000 行；路由子模块 ≤400 行；`services/` ≤800 行。

**范围例外（#62 Out of Scope）**：根目录的 `schedule.py`、`context_builder.py`、`database.py`、`location.py`，以及 `routes/seeky.py`、`memory.py`、`doodle_board.py` 等既有巨型模块不在 P4 拆分范围内，不参与上述规模检查。它们的大小沿用历史状态，后续单独评估。

## 五个 P4 包

### `camera/` — 摄像头能力

| 模块 | 职责 |
| --- | --- |
| `types.py` | `[CAM_CHECK]`、监控图片/提示上下文、唤醒目标常量。 |
| `decisions.py` | 纯哨兵决策：布局提示、唤醒目标规范化/解析、分发策略；不依赖 `cv2` / `numpy`。 |
| `availability.py` | 依赖组就绪判定与「摄像头未安装」的 `MonitorImageResult` / prompt 上下文；只用 `find_spec`，不 import `cv2`。 |
| `capture.py` | 设备探测、帧采集、截图保存与清理、手机/ESP32 画面合成。 |
| `monitor.py` | `CameraMonitor` 采集循环、自动间隔、安静时段，`cam` 单例。 |
| `sentinel.py` | 哨兵分析（`SentinelMixin`）与告警数据构造；纯决策函数已移至 `decisions.py`。 |
| `wake.py` | Core / peer 唤醒、`[CAM_CHECK]` 取图与受限检查。 |
| `wake_core.py` | 唤醒核心：模型解析与共享唤醒流程。 |
| `logs.py` | 监控日志读写、清理、时间线与最近消息时间。 |

包根 `__init__.py` 只做公开名字 re-export；单例语义不变。

### `xhs/` — 小红书能力

| 模块 | 职责 |
| --- | --- |
| `config.py` | 配置读写、公开视图/掩码、就绪判断、持久化运行状态。 |
| `auth.py` | Cookie / 登录检查、目标用户解析。 |
| `client.py` | Node worker 子进程、全局串行锁、随机节流与失败分类。 |
| `roam.py` | 目标主页与自由搜索漫游、决策提示词。 |
| `mentions.py` | 提及状态、过滤、检测与回复决策。 |
| `publish.py` | 评论与写入路径。 |
| `share.py` / `cache.py` | 分享卡片解析与缓存。 |
| `media.py` | 图片下载、压缩与缓存。 |
| `logs.py` | 运行日志持久化。 |
| `types.py` | 纯类型、错误与无 IO 解析辅助（URL / 笔记 ID / 分享文本）。 |

Node worker 文件与调用协议保持独立、内容不变。根目录不再有 `xhs_lite.py` shim。

### `autonomy/` — 闲置自主性能力

| 模块 | 职责 |
| --- | --- |
| `state.py` | 每演员配置、紧凑状态 payload、唤醒调度。 |
| `planner.py` | 动作候选、权重抽样、最近动作排除、动作描述。 |
| `actions.py` | 轻量动作执行器。 |
| `integration.py` | 重动作执行器（好友串门、Seeky、愿望池、家庭动态、小红书漫游等）。 |
| `journey.py` | 有界联网旅程。 |
| `niches.py` | 小众纪念物存储。 |
| `reading.py` | 共读选择与片段。 |
| `reports.py` | 闲置事件、家庭动态文本与快照。 |

`autonomy/__init__.py` 仍拥有唯一定时器与动作选择；旧同级模块名不再保留 shim。

### `routes/chat/` — 私聊 HTTP 包

| 模块 | 职责 |
| --- | --- |
| `send.py` | 发送、重新生成、编辑重发、中止与 SSE 响应封装；请求附件字段在此规范化。 |
| `attachments.py` | HTTP 边界的 `attachments` 解析（`parse_request_attachments`）；去重与解码仍在 `services.chat_attachments`。 |
| `history.py` | 对话/消息 CRUD、星标、前后窗口、反馈、已读、反应；已阅回应委托给 `services.chat_history`。 |
| `commands.py` | 家居、愿望、微信、玩具、视频通话等命令的 HTTP 入口。 |
| `context.py` | 服务端监控检查（`cam-check-trigger`）。 |
| `legacy.py` | 亲密关系、订单查询与共享取消助手（不再包含已阅回应流，不是 shim）。 |

`routes/chat/__init__.py` 组装唯一 `router`，路由数量与路径保持不变（27 条）。

### `routes/chatroom/` — 聊天室 HTTP 包

| 模块 | 职责 |
| --- | --- |
| `rooms.py` | 房间 CRUD 与房间设置。 |
| `messages.py` | 消息 CRUD、搜索、窗口、反馈、反应、已读。 |
| `ai_turns.py` | 发送、单人回复、群聊 AI 回合、环境语音、生成状态与中止、重新生成/编辑重发。 |
| `memory.py` | 记忆列表/创建/更新、来源查看与选择、摘要。 |
| `uploads.py` | 上传、图片保存与失败重试。 |
| `settings.py` | 聊天室全局配置。 |
| `connor.py` | Connor 状态与私聊耳语 HTTP 入口。 |
| `legacy.py` | 亲密关系路由（仅剩的未归位路由，不是 shim）。 |

`routes/chatroom/__init__.py` 组装唯一 `router`（`/api/chatroom` 前缀与 peer-history 依赖不变），路由数量与路径保持不变（47 条）。

## `services/` — 业务编排

私聊：

- `chat_send` / `chat_generation` / `chat_edit_resend`：发送、重新生成、编辑重发的编排与生成队列。
- `chat_send_persistence`：发送路径的用户转账入账、回复附件序列化、消息落库、广播、侧任务启动与 debug 帧。
- `chat_stream`：流消费、回复收尾、停止回复保存等共享助手。
- `chat_history`：对话与消息历史业务操作，以及已阅回应的后台生成流。
- `chat_commands` / `chat_attachments` / `chat_context`：命令、附件、模型解析与回复后上下文流程。
- `chat_followup_checks`：回复后的联网搜索、POI 与设备动态检查执行器；`chat_context` 保留触发分发并 re-export 这些执行器，两者通过惰性 wrapper 互相引用以避免循环 import。

聊天室：

- `chatroom_ai_turns` / `chatroom_replies` / `chatroom_turn_stream` / `chatroom_turn_commands` / `chatroom_turn_followups`：AI 回合、回复生成、流消费、命令与后台后续。
- `chatroom_reply_debug`：聊天室回复的 debug payload 与发送助手；`chatroom_replies` 继续 re-export 供既有调用点/测试使用。
- `chatroom_turn_helpers`：系统消息气泡、记忆搜索完成状态、最近消息渲染与命令附件构造；`chatroom_turn_commands` 继续 re-export 供命令处理器使用。
- `chatroom_ambient_voice`：环境语音监听状态、哨兵判定、冷却/去重与后台回复流程（从 `chatroom_ai_turns` 拆出）。
- `chatroom_regeneration`：重新生成、编辑重发与中止。
- `chatroom_rooms` / `chatroom_messages` / `chatroom_memory` / `chatroom_settings` / `chatroom_uploads`：房间、消息、记忆、配置、上传。
- `chatroom_connor` / `connor`：Connor 业务与稳定的模型解析/流路由（camera 等后台能力依赖这里，而不是路由模块）。

`services` 不 import FastAPI，也不新增 import 时的网络/子进程/DB/配置落盘副作用。

## `repositories/` — SQL 访问

| 模块 | 职责 |
| --- | --- |
| `chat_repository.py` | 私聊对话、消息、星标、已读、反馈、生成状态相关 SQL。 |
| `chat_context_repository.py` | 私聊上下文后续流程的 SQL。 |
| `chatroom_repository.py` | 聊天室房间、消息、搜索、记忆、来源、环境语音监听状态等 SQL。 |

仓库函数只接收数据库句柄与查询参数，返回普通行/字典；schema 未变。

## 结构守卫

`aion-chat/test_structural_guard.py` 在默认 pytest 套件中运行，只读源码（`ast` 解析），不 import 应用、不访问网络或数据库。它检查：

1. 普通运行时模块 ≤1000 行，路由子模块 ≤400 行，`services/` ≤800 行。
2. `services/` 不 import FastAPI / starlette。
3. `repositories/` 不 import FastAPI、HTTP 客户端、Provider、`services/` 或 `routes/`。
4. `services/` 不反向 import 路由模块；`camera/`、`xhs/`、`autonomy/` 不 import P4 路由包。
5. 不存在根级兼容 shim、`__getattr__` shim、重复实现文件或纯 re-export 模块（包根 `__init__.py` 的公开 re-export 是唯一例外）。

**显式例外**：

- `services/` 中 7 处对 `routes.files`、`routes.lounge_friends`、`routes.moments` 的既有惰性 import 指向 P4 之外的模块，#62 Out of Scope 明确不服务化这些辅助文件；守卫以 `(文件, 模块)` 白名单逐条记录，新增反向 import 仍会失败。
- 根目录 `schedule.py`、`context_builder.py`、`database.py`、`location.py` 与 `routes/seeky.py`、`memory.py`、`doodle_board.py` 属于 #62 Out of Scope 的既有模块，不参与 P4 规模检查，也不要求在 P4 内拆分。
- 包根 `__init__.py` 的公开 re-export 是唯一允许的 re-export 例外；行为模块内为既有调用点保留的 re-export 不构成 shim。

## P6（#108）：聊天业务运行时

P6 删除旧的 `ai_providers.py`，把聊天业务层收口到 `aion-chat/chat_runtime/`。模块边界、职责表与 `callers -> chat_runtime -> providers` 依赖方向见 [p6-chat-runtime.md](p6-chat-runtime.md)。

P6 对结构守卫的增补（均由默认套件执行）：

- `test_structural_guard.py`：旧模块进入 `FORBIDDEN_ROOT_MODULES`（禁止复活），新增全仓库 import 扫描与子进程 `find_spec` 断言；`chat_runtime` 加入 `NORMAL_PACKAGES` / `P4_PACKAGES`，受 ≤1000 行、禁止 `__getattr__` 与纯 re-export shim 的约束。
- `test_p3_acceptance.py`：Provider 侧 AST 审计禁止 import `ai_providers` / `ai_runtime` / `chat_runtime`（含惰性 import），并用子进程确认 `import providers` 后业务模块均未加载；同时断言 `chat_runtime` 无直接外部调用、仍走 Registry 委托。
- `test_chat_runtime_package.py`：固定 `chat_runtime` 的兼容名字集合，并验证导入不触发 npm 查询、原始响应清理、Registry 构建等启动副作用。
