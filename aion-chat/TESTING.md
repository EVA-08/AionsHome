# 测试指南

本仓库的 Python 测试统一从仓库根执行，默认套件与 smoke 分成两步。Windows 用
`scripts\check.ps1`，POSIX 用 `scripts/check.sh`；两者行为一致。

## 环境要求

- **Python >= 3.12**。`routes/playground.py` 使用了 3.12 才允许的 f-string 语法，
  3.11 会在收集阶段直接失败。`check` 脚本会先校验版本并给出明确错误。
- 安装依赖（开发环境需要全量运行时 + 开发依赖；只想跑部分测试时，也可以只装
  核心清单加上覆盖所用测试的可选组）:

  ```bash
  python -m pip install -r aion-chat/requirements-full.txt
  python -m pip install -r aion-chat/requirements-dev.txt
  python -m pip install -r aion-chat/requirements-lint.txt
  ```

  `requirements-full.txt` 是 `core` 与七个可选组的去重并集。若只验证某个可选
  能力，可改为 `aion-chat/requirements.txt` + 对应的
  `aion-chat/requirements-optional/<组>.txt`，避免安装无关的重依赖。
  `requirements-dev.txt` 包含 `pytest`、`pytest-timeout`，以及静态测试解析
  PEP 508 所需的 `packaging`；运行时清单不新增测试依赖。
  `requirements-lint.txt` 包含 `ruff` 与 `pyright`，单独成表，避免离线
  vendor 包（运行时 + 测试闭包）混入 lint 二进制。

## 默认命令

```powershell
scripts\check.ps1
```

```bash
scripts/check.sh
```

脚本会定位仓库根和 `aion-chat`，先运行 Ruff 与 Pyright 静态检查，再依次运行默认套件和
smoke；任一步失败立即返回非零。只跑静态检查时用 `scripts\lint.ps1` 或
`scripts/lint.sh`。也可以进入 `aion-chat` 直接运行默认套件（`pytest.ini` 的 `addopts`
已包含默认选择）：

```bash
cd aion-chat
python -m pytest
```

额外参数会透传给 pytest，例如只跑某个文件或关键字：

```bash
scripts/check.sh -k test_pytest_markers
scripts\check.ps1 -k test_pytest_markers
```

## 快速循环

改动集中在少数模块时，先在 `aion-chat` 下跑受影响文件，避免每次等完整门禁：

```bash
cd aion-chat
python -m pytest test_foo.py test_bar.py -q
```

提交前再跑完整门禁。默认套件会输出最慢的 25 个用例（`--durations=25`）；
超过 `AIONSHOME_TEST_BUDGET_SECONDS`（默认 600 秒）时门禁会打印警告，但不会失败。
需要更严格的本地预算时，把这个环境变量调小即可。

## 静态检查（Ruff + Pyright）

配置文件位于仓库根：`ruff.toml` 与 `pyrightconfig.json`。两者都按“正确性优先、
兼容存量代码”的原则启用规则：

- **Ruff**：启用 pyflakes（未定义名、未使用导入/变量、重定义）、flake8-bugbear、
  flake8-async、pylint 错误/关键警告与 RUF006/RUF012，覆盖 `aion-chat`、
  `desktop_companion.py`、`scripts/` 与 `AionsHome-Visitor-Lounge`。纯格式化类规则
  （单行多语句、`E402` 等历史写法）在 `ruff.toml` 中显式忽略，保持存量代码零告警。
- **Pyright**：`typeCheckingMode: basic`，只把高置信度的运行时正确性诊断设为错误
  （未定义变量、可能未绑定变量、未等待的协程、重复导入、不可达 `except`、缺失导入），
  关闭存量无类型代码上噪声很大的参数/可选值检查。新增代码应保持 0 error；后续可逐步
  收紧 `pyrightconfig.json`。

```powershell
scripts\lint.ps1
```

```bash
scripts/lint.sh
```

Pyright 的 Python 包装首次运行会通过 `nodeenv` 下载 Node 与 Python 运行时，需要一次网络；
之后复用本地缓存。

## smoke 命令

smoke 不混进默认套件，单独运行：

```bash
cd aion-chat
python -m pytest -m smoke
```

命令行上的 `-m smoke` 会覆盖 `addopts` 里的默认 `-m` 表达式。smoke 已在 T6 落地：
不带额外过滤参数运行 `check` 时，smoke 必须至少收集并跑过一个用例，退出码 5（未收集到
测试）会被视为失败。只有调用 `check` 时额外传入了 pytest 过滤参数（例如 `-k`）导致
smoke 被筛掉，脚本才接受退出码 5。

## P6 结构守卫与标准门禁

P6 删除了旧的 `ai_providers.py`，把聊天业务层收口到 `chat_runtime/`。以下守卫都在默认套件中运行，只读源码（`ast`）或启动子进程，不访问网络或数据库：

- **旧模块不存在 / 禁止 import**：`test_structural_guard.py` 把 `ai_providers.py` 列入 `FORBIDDEN_ROOT_MODULES`，并静态扫描 `aion-chat` 与 `AionsHome-Visitor-Lounge`（生产 + 测试，跳过缓存 / 虚拟环境 / Node 依赖）不得 import 它；`test_p3_acceptance.py` 与 `test_chat_runtime_package.py` 再用子进程断言 `find_spec` 为 `None`、模块不可导入。
- **Provider 边界**：`test_p3_acceptance.py` 用 AST 审计 `providers/` 不得 import `ai_providers` / `ai_runtime` / `chat_runtime`（函数内惰性 import 也算违规），并用子进程确认 `import providers` 后 `config`、旧模块、`ai_runtime`、`chat_runtime` 均未加载；同时断言 `chat_runtime` 无 `httpx.AsyncClient(` / `subprocess.*` / `websockets.connect(`，外部调用只在 `providers/`。
- **`chat_runtime` 规模与形态**：`test_structural_guard.py` 把 `chat_runtime` 纳入普通运行时包，每个模块 ≤1000 行，并禁止模块级 `__getattr__` 与纯 re-export shim（包根 `__init__.py` 的公开 re-export 除外）。
- **行为与导入契约**：`test_chat_runtime_package.py` 固定兼容名字集合，验证导入不触发 npm 查询、原始响应清理或 Registry 构建；`test_core_install_acceptance.py` 继续覆盖 core 安装的启动验收。

**标准门禁**：`scripts/check.sh`（POSIX）或 `scripts\check.ps1`（Windows）先运行 Ruff + Pyright，再运行默认套件 + smoke，任一步失败立即非零。Provider 契约与核心验收可显式选择：

```bash
cd aion-chat
python -m pytest -q test_p3_acceptance.py test_p3_convergence.py test_p3_fallbacks.py \
  test_p3_provider_chat.py test_p3_provider_chat_http.py test_p3_provider_tts.py \
  test_p3_provider_asr.py test_p3_provider_image.py test_p3_provider_search.py \
  test_p3_embedding_provider.py test_p3_cli_chat.py test_p3_image_cli.py \
  test_p3_sentinel.py test_structural_guard.py test_core_install_acceptance.py \
  test_chat_runtime_package.py
```

## 配置与密钥

服务运行时只读 `aion-chat/data/config.json`（非密钥覆盖项）与
`aion-chat/data/secrets.json`（扁平密钥名），两者都带 `schema_version: 1`。
默认值在代码里；未知或非法字段会在加载时报出文件与字段路径。运行时不再读旧
`settings.json`、`location_config.json`、`xhs_lite_config.json`、
`home_assistant_mcp.json`、`mcp_servers.json`。`secrets.json` 已被
`.gitignore` 忽略，POSIX 上创建为 `0600`。示例见 `config.example.json`，完整说明见
[configuration.md](docs/configuration.md)。

一次性导入命令（在仓库根目录执行；默认 dry-run，不写文件）：

```bash
python scripts/import_legacy_settings.py --data-dir aion-chat/data
python scripts/import_legacy_settings.py --data-dir aion-chat/data --apply
python scripts/import_legacy_settings.py --data-dir aion-chat/data --apply --force
```

`--apply` 才写入；目标已存在时拒绝覆盖，`--force` 会先写
`*.bak-<timestamp>` 备份，源文件从不修改。测试或本地验证导入时只对
`tmp_path` / 临时目录执行，**不要**对真实 `aion-chat/data` 运行 `--apply`。

环境变量 allowlist 与优先级（`环境变量 > secrets.json > config.json > 代码默认值`；
环境变量值不会写回文件）：

| 环境变量 | 映射 |
| --- | --- |
| `TAVILY_API_KEY` | `tavily_api_key`（密钥） |
| `HA_URL` | `integrations.home_assistant.url` |
| `HA_DRY_RUN` | `integrations.home_assistant.dry_run` |
| `HA_TOKEN` | `integrations.home_assistant.token`（密钥） |
| `CODEX_HOME` | `integrations.codex.home`（只读探测） |
| `OPENCLAW_HOME` | `integrations.wechat.openclaw_home` |
| `VERTEX_CREDENTIALS_PATH` | `models.vertex_credentials_path` |

`GET /api/settings` 只返回非密钥配置、`*_masked` 密钥、`secrets_configured`、
`secret_sources`、`config_schema_version`、`legacy_import_detected` 和每个集成的
`enabled/ready/reason`；`PUT /api/settings` 使用“缺省/null 保留、非空写入、空串清除、
`clear_secrets` 显式删除”的三态语义，所有校验通过后才原子写入两个文件。新增集成或密钥
需要同步的模型、注册表与序列化位置见 [configuration.md](docs/configuration.md)。

`test_config_example.py` 属于默认套件：它用 `config_store.ConfigFileModel` 校验
`config.example.json`，断言 `schema_version`，并拒绝已知密钥名、`api_key` 字段与密钥形值。
改动示例文件后直接运行默认套件即可。

## 可选的 Node 设置页测试

`test_settings_secrets_ui.js` 是设置页密钥脱敏的 Node VM 夹具（ticket #21）。它属于可选、
手动运行的检查，**不进入** Python 默认套件或 smoke 门禁，也不需要为了门禁安装 Node。
在 `aion-chat` 目录运行：

```bash
node test_settings_secrets_ui.js
```

## marker 含义

| marker | 含义 | 是否进默认套件 |
| --- | --- | --- |
| `unit` | 快速、无外部依赖的单元测试 | 是 |
| `integration` | 跨多个本地模块的集成测试 | 是 |
| `requires_cli` | 需要本机安装的外部 CLI（Codex/Grok/AGY 等） | 否 |
| `requires_network` | 需要真实网络或真实凭据 | 否 |
| `requires_playwright` | 需要 Node + Playwright/浏览器 | 否 |
| `slow` | 对默认套件来说过慢 | 否 |
| `smoke` | 主链路端到端 smoke，单独运行 | 否 |

`unit` / `integration` 只是描述性分类，不作为门禁；真正决定是否默认运行的是
`requires_cli`、`requires_network`、`requires_playwright`、`slow`、`smoke`。
`pytest.ini` 启用了 `--strict-markers`，marker 拼错会立即报错。

默认选择表达式：

```
not requires_cli and not requires_network and not requires_playwright and not slow and not smoke
```

## 超时与挂起用例

- `pytest-timeout` 以 thread 模式对每个测试兜底 60 秒（`pytest.ini`）。
- thread 模式无法中断阻塞在子进程里的测试（例如 `subprocess.run(["node", "-e", ...])`），
  因此 `check` 脚本再加一层 OS 级超时：每个 pytest 阶段（默认套件、smoke 各算一轮）
  默认 1800 秒，超时后杀掉整个进程树。该默认值覆盖了 spec 记录的最慢实测值
  （1326.86 秒，并发负载；安静重跑为 1308.66 秒），正常情况下无需再手动覆盖超时。可用环境变量覆盖：

  ```bash
  AIONSHOME_TEST_TIMEOUT_SECONDS=1800 scripts/check.sh
  ```

  ```powershell
  $env:AIONSHOME_TEST_TIMEOUT_SECONDS = '1800'; scripts\check.ps1
  ```

### 实测时长与覆盖

`check` 的两轮分别覆盖：

| 阶段 | 覆盖范围 | 实测结果 | 实测时长 |
| --- | --- | --- | --- |
| 默认套件 | `pytest.ini` 默认选择表达式选中的全部用例（排除 `requires_cli` / `requires_network` / `requires_playwright` / `slow` / `smoke`） | 2898 passed / 6 skipped / 505 subtests | 569.76 s |
| smoke | `-m smoke` 选中的主链路端到端用例 | 1 passed | 3.47 s |

上表为 2026-12-14 在本仓库 Windows 开发机上的完整单轮实测（无并发）。
spec 记录的主项目默认套件最慢一次为 1326.86 秒（并发负载），安静重跑为
1308.66 秒，因此默认 1800 秒是覆盖真实时长的安全下限。OS 超时按阶段独立计时；
任一轮超时都会杀掉整个进程树并返回 124。

- 已知挂起用例：`test_idle_autonomy_friend_visit.py::test_activity_timeline_builds_safe_autonomous_visit_cards`
  曾因页面顶层 `setInterval` 未被测试桩覆盖，启动一个永不退出的 `node -e` 子进程；
  现在测试桩已覆盖 `setInterval`，该用例可在 1 秒内结束。后续若再出现挂起用例：
  优先修测试桩；无法及时修复时给它打 `slow` mark，并在两个 `check` 脚本中同时
  `--deselect` 该完整 node id，在 PR 描述里写明原因，不得让它悄悄回到默认套件。
  OS 级超时始终是最后防线。
