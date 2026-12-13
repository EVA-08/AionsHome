# P6 聊天业务运行时（`chat_runtime/`）

本文件记录 P6 阶段（issue #108）完成后的聊天业务层结构。P6 只做行为保持的收尾重构：删除旧的 `ai_providers.py`，把仍属于业务层的职责拆到 `aion-chat/chat_runtime/`，并把所有调用方迁移到新的兼容入口。HTTP / SSE / 数据库 / Provider 契约、依赖清单与安装方式均未改变。

## 边界

```
callers（routes / services / camera / autonomy / 定时任务 / 测试）
        │  兼容入口名：stream_ai、simple_ai_call、call_gemini、…
        ▼
chat_runtime/            （聊天业务层：编排、附件归一化、流过滤、Codex 业务装配）
        │  Registry 契约：ChatRequest / ChatChunk / UsageSink
        ▼
providers/               （唯一外部调用层：HTTP / CLI / WebSocket）
        ▼
外部服务 / 本地 CLI
```

- `chat_runtime` 只通过 `providers` 的 Registry 发起外部调用；自身不出现 `httpx` 调用、`subprocess`、transport 分支或 per-adapter 日志装饰器。
- `providers/` 不得 import 已删除的旧业务模块、`ai_runtime` 或 `chat_runtime`（静态或函数内惰性 import 都算违规），也不 import `config`；`import providers` 保持 import-safe（不读配置、不起进程、不写文件）。
- 明确的既有例外（P6 范围外）：P3 的惰性注入默认值会在 `providers/cli.py`、`providers/image/codex.py`、`providers/image/flowai_session.py` 中惰性 import `codex_image_gen` / `codex_app_server`。P6 的 spec 只移除 FlowAI → 旧业务模块这条边，不要求做大范围依赖注入重构；新增 provider 代码不得模仿这些例外。
- 进程 / 环境 / CLI 发现仍属于 `ai_runtime`。Codex 路径由中立的 `providers/codex_paths.py` 提供，`ai_runtime.find_codex_script` 委托给它，Flow AI 适配器不再反向依赖业务层。
- **P6 评审修正（有意的行为修正）**：`chat_runtime.codex._find_codex_script` 现在传入 `aion-chat` 目录。`find_codex_script` 的约定是“参数目录的父目录含 `Connor-Codex`”，因此项目本地发现与 Flow AI 一致，统一指向 `<repo>/Connor-Codex`。`_CODEX_WORKSPACE` 保持为仓库根（`aion-chat` 的父目录），继续作为 Codex 工作区。

### 有意的惰性反向缝隙：哨兵看图

`chat_runtime/entrypoints.py` 与 `chat_runtime/sentinel.py` 在需要时惰性调用 `memory._sentinel_call` / `memory._call_sentinel_vision`（继承自旧模块），以保持既有哨兵管线。这是对 `callers -> chat_runtime -> providers` 方向的一个明确、受控的例外，仅用于哨兵看图，不新增其他业务层反向依赖。

## `chat_runtime/` 模块与职责

| 模块 | 职责 |
| --- | --- |
| `__init__.py` | 兼容入口的公开名字 re-export（包根允许的唯一 re-export）；导入时不执行 npm 查询、原始响应清理或 config 快照。 |
| `entrypoints.py` | `stream_ai`、`simple_ai_call`、`call_gemini` / `call_vertex` / `call_custom_openai` / `call_codex_cli` / `call_antigravity_acp` / `call_codex_sentinel` 等旧入口；只做 Registry 委托与薄编排。 |
| `attachments.py` | 多模态消息构造、Gemini contents、附件路径解析（上传 / 相册 / 截图 / QQ 私有媒体）、音频 / 图片过滤与请求体构造；Provider 适配器只看到 bytes 与 MIME。 |
| `streaming.py` | Provider 事件到 chunk 的映射、think-tag 抽取与过滤、`CLI_STATUS_PREFIX` 活动 / 状态行过滤、Provider 错误文案。 |
| `codex.py` | Codex / Antigravity 的业务装配：adapter options、命令构造、并发信号量、usage meta；进程、环境与发现仍在 `ai_runtime`。 |
| `device_context.py` | `with_current_device_context` 的设备状态插入位置与确认语，全入口共用同一条规则。 |
| `sentinel.py` | 不支持视觉的模型按既有提示词与流程走哨兵看图。 |
| `raw_responses.py` | 原始响应留存的目录、JSON 字段与三天保留；清理由显式启动钩子（`main.py`）与每次保存前执行，import 时不删除文件。 |
| `registry.py` | 运行时 Registry 工厂：从 config 快照、密钥访问器、`SystemLogUsageSink` 与 transports 组装，按配置 generation 缓存。 |

## 结构守卫（P6 增补）

`aion-chat/test_structural_guard.py`、`aion-chat/test_p3_acceptance.py` 与 `aion-chat/test_chat_runtime_package.py` 在默认套件中运行，只读源码（`ast`）或启动子进程，不访问网络或数据库：

1. 旧模块 `ai_providers.py` 不得复活：`FORBIDDEN_ROOT_MODULES` 包含该名字，`test_no_shadowing_or_duplicate_modules` 直接检查文件存在性。
2. 全仓库（生产 + 测试）不得 import 旧模块：`test_no_module_imports_the_deleted_legacy_module` 静态扫描全部 `*.py`，`test_deleted_legacy_module_cannot_be_imported` 用子进程断言 `find_spec` 为 `None`。
3. `providers/` 不得 import 旧业务模块 / `ai_runtime` / `chat_runtime`：`test_providers_never_import_business_modules_statically`（AST，含函数内惰性 import）与 `test_importing_providers_leaves_business_modules_unloaded`（子进程检查 `config` / 旧模块 / `ai_runtime` / `chat_runtime` 均未加载）。P3 的 `codex_image_gen` / `codex_app_server` 惰性注入例外见“边界”一节。
4. `chat_runtime/` 纳入 P4 规模守卫：`NORMAL_PACKAGES` / `P4_PACKAGES` 含 `chat_runtime`，每个模块 ≤1000 行；同样禁止模块级 `__getattr__` 与纯 re-export shim（包根 `__init__.py` 除外）。
5. 业务层不得直接发起外部调用：`test_external_call_primitives_are_confined_to_providers` 断言 `chat_runtime` 无 `httpx.AsyncClient(`、`subprocess.*`、`websockets.connect(`，且仍通过 `_runtime_registry()` / `provider_call(` 委托。
6. `chat_runtime` 的兼容名字必须齐全，且导入不触发启动副作用：`test_chat_runtime_package.py` 固定公开名字集合，并以子进程验证导入时不查询 npm、不清理原始响应、不构建 Registry。
