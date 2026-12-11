# 测试指南

本仓库的 Python 测试统一从仓库根执行，默认套件与 smoke 分成两步。Windows 用
`scripts\check.ps1`，POSIX 用 `scripts/check.sh`；两者行为一致。

## 环境要求

- **Python >= 3.12**。`routes/playground.py` 使用了 3.12 才允许的 f-string 语法，
  3.11 会在收集阶段直接失败。`check` 脚本会先校验版本并给出明确错误。
- 安装开发依赖（不要装进运行时环境）：

  ```bash
  python -m pip install -r aion-chat/requirements-dev.txt
  ```

  `requirements-dev.txt` 只包含 `pytest` 和 `pytest-timeout`；运行时
  `aion-chat/requirements.txt` 不新增测试依赖。

## 默认命令

```powershell
scripts\check.ps1
```

```bash
scripts/check.sh
```

脚本会定位仓库根和 `aion-chat`，依次运行默认套件和 smoke；任一步失败立即返回非零。
也可以进入 `aion-chat` 直接运行默认套件（`pytest.ini` 的 `addopts` 已包含默认选择）：

```bash
cd aion-chat
python -m pytest
```

额外参数会透传给 pytest，例如只跑某个文件或关键字：

```bash
scripts/check.sh -k test_pytest_markers
scripts\check.ps1 -k test_pytest_markers
```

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
  因此 `check` 脚本再加一层 OS 级超时：默认整轮 900 秒，超时后杀掉整个进程树。
  可用环境变量覆盖：

  ```bash
  AIONSHOME_TEST_TIMEOUT_SECONDS=1800 scripts/check.sh
  ```

  ```powershell
  $env:AIONSHOME_TEST_TIMEOUT_SECONDS = '1800'; scripts\check.ps1
  ```

- 已知挂起用例：`test_idle_autonomy_friend_visit.py::test_activity_timeline_builds_safe_autonomous_visit_cards`
  曾因页面顶层 `setInterval` 未被测试桩覆盖，启动一个永不退出的 `node -e` 子进程；
  现在测试桩已覆盖 `setInterval`，该用例可在 1 秒内结束。后续若再出现挂起用例：
  优先修测试桩；无法及时修复时给它打 `slow` mark，并在两个 `check` 脚本中同时
  `--deselect` 该完整 node id，在 PR 描述里写明原因，不得让它悄悄回到默认套件。
  OS 级超时始终是最后防线。
