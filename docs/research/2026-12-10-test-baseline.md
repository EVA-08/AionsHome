# 测试基线（2026-12-10）

本文件只记录重构前的现状，不修复任何代码。测量对象是 `aion-chat` 的 Python 测试套件，另抽跑少量 Node 测试。

- 基线提交：`bdbe101325dd159d86d245ff20a4a3305007bdaf`（`Seeky音效，画图室图标提交`）
- 分支：`task/test-baseline`
- 时区 / 日期：2026-12-10

## 结论摘要

| 项目 | 结果 |
| --- | --- |
| Python 3.14 收集 | 2244 个测试，0 个收集错误（4.53s） |
| Python 3.14 全量运行 | **2187 passed，61 failed，1 skipped，539 subtests passed**，174.13s |
| 失败去重 | 61 条失败记录包含 5 条 `SUBFAILED` 子用例，对应 **58 个不同测试函数** |
| 隔离重跑 58 个失败测试 | 1 个完全通过（顺序相关），2 个主测试通过但子用例仍失败，其余复现 |
| Python 3.11 收集 | 2225 个测试 + **3 个收集错误**，退出码 2，无法继续全量 |
| Node 抽样 | 8 个文件：6 通过，2 失败 |
| 已知阻塞 | Python 必须 ≥ 3.12；Codex/Grok CLI 与真实凭据缺失；Playwright 未安装；1 个 Node 子进程测试会永久挂起 |

## 测试入口与环境事实

### 仓库内的测试线索

- `aion-chat/pytest.ini`：
  ```ini
  [pytest]
  pythonpath = .
  testpaths = .
  norecursedirs = data static prompts docs scripts routes __pycache__ .pytest_cache .antigravitycli Microsoft
  ```
  因此测试应在 `aion-chat` 目录内、用 `python -m pytest` 运行。
- `aion-chat/REPAIR_ROOM.md:49` 是仓库里唯一写明的 pytest 命令：
  ```
  python -m pytest test_repair_room.py test_codex_app_server.py test_asset_manifest.py -q
  ```
- `aion-chat/README.md` 推荐 Python 3.11；`离线安装环境.bat` 推荐 3.10～3.13；但当前代码已使用 Python 3.12+ 的 f-string 语法（见下文）。
- 没有 CI 配置（无 `.github/`）；`aion-chat` 没有 `conftest.py`。唯一的 `conftest.py` 在独立服务 `AionsHome-Visitor-Lounge/tests/`。
- `vendor/` 内置 cp310～cp314 的 Windows wheel，但 **不包含 `pytest`**。

### 本机可用解释器

| 解释器 | 版本 | 状态 |
| --- | --- | --- |
| 系统 `python` | 3.14.7 | 有 `fastapi`/`numpy`/`Pillow` 等，但无 `pytest`、`httpx`；无 `.venv` |
| `C:\Users\malia\.local\bin\python3.11.exe` | 3.11.15（uv 管理） | 无项目依赖 |
| Node | v24.22.3 | 无 `node_modules`，未安装 `playwright` |

系统 Python 的真实路径：`C:\Users\malia\AppData\Local\Python\pythoncore-3.14-64\python.exe`。

### 为本次测量创建的一次性环境（未提交）

| 路径 | 用途 |
| --- | --- |
| `.venv-test314/`（仓库根） | **主基线**，Python 3.14.7 |
| `.venv-test/`（仓库根） | Python 3.11.15 兼容性探测 |

### 安装过程

1. 先尝试在 3.11 venv 中用 `pip install --find-links vendor -r aion-chat/requirements.txt pytest`。pip 选择了 PyPI 上更新的 opencv（约 43 MB），下载速度约 13 KB/s，约 11 分钟后仍未完成，主动终止。**结论：大包应优先走 `vendor/` 本地 wheel。**
2. 两个 venv 都先用本地 wheel 离线安装主依赖：
   ```bash
   python -m pip install --no-index --find-links vendor -r <离线依赖清单>
   ```
   离线清单包含：`fastapi uvicorn httpx aiosqlite opencv-python Pillow sounddevice numpy webrtcvad-wheels pyncm pydantic python-multipart ebooklib beautifulsoup4 lxml websockets pywin32 psutil akshare chinese-calendar mcp cryptography google-auth`。两个 Python 版本均安装成功（3.11 与 3.14 各自的 wheel）。
3. 再从 PyPI 补装小包：
   ```bash
   python -m pip install pytest "edge-tts==7.2.8" "python-docx>=1.2.0,<2" pytest-timeout
   ```
   实际得到：`pytest 9.2.0`、`pytest-timeout`、`edge-tts 7.2.8`、`python-docx 1.2.0`、`aiohttp 3.14.5` 及其传递依赖。
4. 关键导入自检通过：
   ```bash
   .venv-test314/Scripts/python -c "import pytest,fastapi,httpx,aiosqlite,cv2,numpy,sounddevice,pyncm,psutil,akshare,mcp,docx,edge_tts,win32api; print('imports OK')"
   ```

## Python 3.11：收集阶段即被阻塞

命令（在 `aion-chat` 内）：

```bash
../.venv-test/Scripts/python -m pytest --collect-only -q -p no:cacheprovider
```

结果：`exit=2`，`2225 tests collected, 3 errors in 4.57s`。

3 个收集错误来自同一根因：

```
ERROR test_doodle_board.py
ERROR test_image_studio.py
ERROR test_toy_pages.py
```

这些文件导入 `main`，而 `routes/playground.py:385` 使用了 Python 3.12 才允许的语法：

```python
chat_text = "\n".join(f"{'\u7528\u6237' if m['role']=='user' else 'AI'}: {m['content']}" for m in recent_chat)
```

Python 3.11 报：

```
SyntaxError: f-string expression part cannot include a backslash
```

Python 3.14.7 对同一文件 `compile()` 成功。因此：**README/安装脚本推荐的 3.11 对当前代码树已经过时，实际需要 Python ≥ 3.12；本机真实运行环境是 3.14.7。** 未在 3.11 上继续跑全量。

## Python 3.14：主基线

### 收集

```bash
cd aion-chat
../.venv-test314/Scripts/python -m pytest --collect-only -q -p no:cacheprovider
```

结果：`exit=0`，**2244 tests collected，0 errors**，4.53s。

### 全量运行

```bash
cd aion-chat
../.venv-test314/Scripts/python -u -m pytest -v -p no:cacheprovider \
  --tb=line --continue-on-collection-errors \
  --timeout=60 --timeout-method=thread
```

结果：

```
= 61 failed, 2187 passed, 1 skipped, 1 warning, 539 subtests passed in 174.13s (0:02:54) =
```

说明：

- 61 条失败 = 56 条 `FAILED` + 5 条 `SUBFAILED`，去重后是 58 个测试函数。
- 唯一跳过：`test_codex_cli_minimal_mode.py::CodexCliMinimalModeTests::test_real_cli_prompt_omits_multi_agent_guidance`，原因 `bundled Codex CLI is unavailable`。
- 唯一警告：`anyio` pytest 插件对 `CallSpec2` 的 `PytestRemovedIn10Warning`，与项目代码无关。
- **挂起问题**：`test_idle_autonomy_friend_visit.py::test_activity_timeline_builds_safe_autonomous_visit_cards` 会启动一个永不退出的 `node -e` 子进程。`pytest-timeout` 的 thread 模式无法中断 `subprocess.run` 等待；本次手动结束该 node 进程后套件才继续。若不处理，全量运行会一直停在该测试。
- 运行后工作区没有新增被跟踪文件；只有两个未跟踪的一次性 venv。

## 失败测试清单（58 个测试函数）

说明：原因来自 `--tb=short` 隔离重跑。部分失败属于“测试断言的是旧文案/旧缓存键”，不一定是产品回归；表中按根因归类。

### A. 外部 CLI / 凭据 / 网络（本机不具备，短期无法变绿）

| 文件 | 测试 | 一行原因 |
| --- | --- | --- |
| test_codex_image_gen.py | `test_broken_first_connection_uses_backup_without_waiting` | `RuntimeError: 未安装 Codex CLI` |
| test_codex_image_gen.py | `test_cli_receives_small_copies_in_order_and_keeps_original_anchors` | 同上 |
| test_codex_image_gen.py | `test_codex_sends_all_named_photos_and_saves_image` | 同上 |
| test_codex_image_gen.py | `test_missing_image_keeps_provider_explanation_for_theater` | 期望含 `safety policy`，实际得到 `未安装 Codex CLI` |
| test_codex_image_gen.py | `test_selfie_keeps_secondary_anchor_and_missing_photo_fails` | `RuntimeError: 未安装 Codex CLI` |
| test_codex_image_gen.py | `test_slow_original_can_win_after_backup_starts` | 同上 |
| test_codex_image_gen.py | `test_timeout_closes_stream_without_saving_an_unfinished_image` | 同上 |
| test_codex_image_gen.py | `test_two_photos_run_independently_and_expired_waiter_never_starts` | `asyncio.CancelledError`（同属 CLI 不可用路径） |
| test_grok_cli.py | `test_errors_reach_shared_consumers` | `ai_providers` 没有 `call_grok_cli` |
| test_grok_cli.py | `test_models_have_correct_efforts_and_default_to_high` | 断言 `0 != 4`（未发现 Grok 模型） |
| test_grok_cli.py | `test_provider_routes_effort_and_usage_without_leaking_thought` | 实际返回 `[Gemini错误 403] Permission denied`，期望 `你好` |
| test_grok_cli.py | `test_settings_round_trip` | `KeyError: 'grok_models'` |
| test_grok_image_gen.py | `test_shared_route_and_settings_keep_other_sources` | `None != 'album/grok.jpg'` |
| test_antigravity_cli.py | `test_acp_carbon_low_enabled_and_sets_low_thought_level` | ACP 模型解析返回 `None` |
| test_antigravity_cli.py | `test_acp_chat_uses_existing_reasoning_field_and_original_route` | 模型目录缺 `AGY ACP · Gemini 4 Hydrogen (High)` |
| test_antigravity_cli.py | `test_acp_route_passes_gemini_voice_and_labels_it` | 2 个 `SUBFAILED`：模型标签不匹配；实际请求触发 `[Gemini错误 403]` |
| test_antigravity_cli.py | `test_model_list_serves_saved_catalog_while_agy_refreshes` | `asyncio.CancelledError` |
| test_antigravity_cli.py | `test_model_selection_refreshes_runtime_catalog_and_stays_visible` | 断言 `1 != 2` |
| test_deprecated_cli_models.py | `test_stream_ai_falls_back_instead_of_calling_gemini_cli` | 期望 `safe-model`，实际 `[Gemini错误 403]` |
| test_deprecated_cli_models.py | `test_codex_defaults_to_gpt_5_5_with_gpt_5_6_tiers_disabled` | `KeyError: 'Codex'` |
| test_taobao_native_mcp.py | `test_login_failure_is_reported_without_retry` | `RuntimeError: offline`（测试 harness 强制离线） |
| test_taobao_native_mcp.py | `test_native_stderr_error_is_preserved` | 同上 |
| test_taobao_native_mcp.py | `test_plain_stderr_failure_is_reported` | 同上 |
| test_taobao_native_mcp.py | `test_search_uses_known_working_node_command_and_stdin` | 同上 |
| test_taobao_native_mcp.py | `test_authorization_failure_survives_unavailable_cli_fallback` | 期望 `应用未运行`，实际 401 授权失败文案 |

### B. 生产代码/测试替身缺陷（值得在重构前留意）

| 文件 | 测试 | 一行原因 |
| --- | --- | --- |
| test_chat_stream_safety.py | `test_all_six_route_wrappers_forward_status_as_activity` | `chat.py:1704: NameError: name 'intercept_reaction_stream' is not defined` |
| test_svakom_ai.py | `test_real_private_and_group_prompt_assembly` | `_insert_private_ability_block()` 缺少必需关键字参数 `ai_name` |
| test_memory_search_evidence.py | `test_reply_routes_can_continue_search_and_save_only_final_answer` | `sqlite3.OperationalError: table messages has no column named reasoning_content` |
| test_chatroom_stream_safety.py | `test_connor_whisper_delivery_does_not_start_separate_audio` | 测试 lambda 不接受生产代码传入的 `resolve_xhs` 关键字 |
| test_chatroom_stream_safety.py | `test_persisted_failed_reply_can_be_loaded_and_regenerated_by_same_ai` | 同上 |
| test_idle_autonomy_actions.py | `test_aion_private_idle_message_saves_link_preview_attachments` | `_FakeCursor` 没有 `fetchall()`（测试替身不完整） |
| test_pat.py | `test_autonomy_aion_private_pat_is_removed_before_save` | `TypeError: 'NoneType' object is not subscriptable` |
| test_memory_count_api.py | `test_search_keeps_global_totals_separate_from_matching_items` | 返回多一个 `friend: 0` 键 |
| test_idle_autonomy_friend_visit.py | `test_activity_timeline_builds_safe_autonomous_visit_cards` | `node -e` 永不退出：`activity-logs.html` 顶层 `setInterval` 未被测试桩覆盖；手动 kill 后记为失败 |
| test_test_discovery_safety.py | `test_test_modules_do_not_start_event_loops_during_import` | 发现 `test_simulate_home.py:20`、`test_simulate_outside.py:39` 在导入时启动事件循环 |

### C. 源码/前端契约漂移（断言仍是旧文案、旧缓存键或旧结构）

| 文件 | 测试 | 一行原因 |
| --- | --- | --- |
| test_chat_bubble_style_parity.py | `test_main_chat_bubble_size_matches_chatroom` | 期望 `13.5px`，实际 `var(--chatroom-message-font-size)` |
| test_chat_regenerate.py | `test_regenerate_discards_unvalidated_tail_when_stream_breaks` | 续写分片断言不符：`['reg'] != ['…回复连接中断…']` |
| test_chatroom_composer_mobile_performance.py | `test_chatroom_script_cache_key_includes_composer_fix` | HTML 中找不到 `composer-mobile-performance-20260724` |
| test_chatroom_mobile_focus.py | `test_post_send_focus_is_guarded_on_touch_devices` | HTML 中找不到 `chatroom-mobile-focus-20260704` |
| test_chatroom_persona_mobile_performance.py | `test_chatroom_assets_are_cache_busted_for_the_persona_performance_fix` | 断言 `0 != 2`（缓存破坏标记数量） |
| test_device_context_ui_contract.py | `test_activity_page_contains_context_panels_and_status_endpoint` | `activity-logs.html` 缺 `contextPrimary` |
| test_link_preview_ui.py | `test_chatroom_renders_clickable_link_preview_cards` | CSS 缺 `--chatroom-message-avatar-size: 28px` |
| test_link_preview_ui.py | `test_main_chat_renders_clickable_link_preview_cards` | HTML 缺 `chat.css?v=link-preview-align-20260706` |
| test_outdoor_loading_sync.py | `test_settings_use_one_aggregate_endpoint` | JS 中仍出现 `await loadRooms()` |
| test_sentinel_routes.py | `test_settings_endpoint_persists_selected_route` | 响应多出 `image_gen_api_presets` / `image_gen_active_preset_id` |
| test_tts_providers.py | `test_minimax_settings_save_without_changing_existing_tts_keys` | 同样多出 `image_gen_*` 字段 |
| test_health_ring_background_handoff.py | `test_foreground_service_declares_connected_device_type_for_persistent_ble` | Manifest 缺 `foregroundServiceType="…connectedDevice…"` |
| test_health_ring_background_handoff.py | `test_ring_diagnostic_identifies_the_installed_build` | `build.gradle` 缺 `versionCode 23` |
| test_miband_persistent_connection_contract.py | `test_runtime_owns_one_connection_and_persists_backoff` | Android 源码缺 `void autoConnect()` |
| test_camera_sentinel_dispatch.py | `test_dispatch_policy_uses_configured_names_and_clear_both_boundary` | 派单规则文本缺 `转账` |
| test_english_corner.py | `test_enabled_nonzero_count_adds_one_natural_dynamic_name_reminder` | 断言 `0 != 1` |
| test_english_corner.py | `test_enabled_zero_count_injects_nothing` | mock 未被 await（0 次） |
| test_english_corner.py | `test_prompt_requires_structured_independent_daily_cards_and_dynamic_roles` | 3 个 `SUBFAILED`：prompt 缺三段中文片段 |
| test_wechat_mode.py | `test_overflow_is_merged_without_dropping_text` | 气泡合并结果与期望分片不同 |
| test_wechat_mode_dispatcher.py | `test_private_bubbles_send_sequentially` | 期望逐条气泡，实际合并为一条 |
| test_wechat_mode_dispatcher.py | `test_retry_resumes_at_failed_bubble_without_resending_previous_bubble` | 重试分片与期望不同 |
| test_wechat_mode_dispatcher.py | `test_ws_broadcast_continues_when_wechat_offer_raises` | 全量失败、隔离重跑通过（顺序/状态相关） |
| test_miband_ai_health_context.py | `test_ai_summary_uses_only_mi_band_wearable_data` | 健康摘要文本与期望不一致 |

## Node 抽样结果

命令：在 `aion-chat` 内直接 `node test_<name>.js`。仓库共有 112 个 `aion-chat/test_*.js`（全仓库 114 个），其中 74 个文件使用 `node:test`，11 个 `require('playwright')`；本机没有 `node_modules`，也未安装 Playwright，因此含浏览器的测试无法运行。

| 文件 | 结果 |
| --- | --- |
| test_model_transport_settings_ui.js | **失败**：首个断言通过后，第 34 行 `ReferenceError: renderGrokReasoning is not defined`（`settings.html` 已无该函数） |
| test_ambient_timeline.js | 通过（fail 0） |
| test_chatroom_markdown_messages.js | 通过（fail 0） |
| test_chatroom_startup.js | 通过（fail 0） |
| test_chat_image_preview.js | 通过（fail 0） |
| test_chat_ambience_burst.js | 通过（3 pass，0 fail） |
| test_chatroom_refresh_order.js | **失败**：8 项中 7 通过；`an unsuccessful group snapshot keeps its checkpoint…` 断言 `1 !== 0`，日志伴随 `ReferenceError: _crControl is not defined` |
| test_album_details.js | 通过（3 pass，0 fail） |

## 已知阻塞项

1. **Python 版本**：当前代码需要 Python ≥ 3.12（`routes/playground.py:385`），与 README 的 3.11 推荐冲突。3.11 会有 3 个文件无法收集。
2. **pytest 不在离线包内**：`vendor/` 没有 `pytest`；首次建立基线必须联网安装 `pytest`（以及 `pytest-timeout`、`edge-tts`、`python-docx`、`aiohttp`）。其余重依赖可完全离线。
3. **外部 CLI / 凭据缺失**：Codex CLI、Grok CLI、Antigravity 相关线路与真实 Gemini/OpenAI 凭据不在本机。相关 20+ 条失败短期无法变绿，不代表产品回归。
4. **Playwright 缺失**：11 个 JS 测试需要 `playwright`；本机无 `node_modules`。
5. **挂起测试**：`test_idle_autonomy_friend_visit.py::test_activity_timeline_builds_safe_autonomous_visit_cards` 的 `node -e` 子进程不会退出，`pytest-timeout` 无法中断；全量运行必须额外加 OS 级超时或先 `--deselect`。
6. **测试与文案/缓存键强耦合**：大量失败是 source-contract 断言（缓存参数、CSS 变量、Android 版本号），不是行为回归。重构时应把这些断言与实现解耦。
7. **测试卫生**：`test_test_discovery_safety.py` 自身报告 `test_simulate_home.py` / `test_simulate_outside.py` 在导入时启动事件循环。

## 如何在真实环境复现完整基线

1. 使用 **Python 3.12、3.13 或 3.14**（本机 3.14.7 已验证）。不要用 3.11。
2. 在仓库根创建 venv 并安装依赖：
   ```bash
   python -m venv .venv
   .venv\Scripts\python -m pip install --no-index --find-links vendor -r aion-chat\requirements.txt
   .venv\Scripts\python -m pip install pytest pytest-timeout
   ```
   若离线源缺 `edge-tts` / `python-docx`，去掉 `--no-index` 让它联网补齐。
3. 运行 Python 全量：
   ```bash
   cd aion-chat
   ..\.venv\Scripts\python -m pytest -v -p no:cacheprovider --tb=line \
     --continue-on-collection-errors --timeout=60 --timeout-method=thread
   ```
   若要稳定的全量结果，先排除挂起测试：
   ```bash
   --deselect test_idle_autonomy_friend_visit.py::test_activity_timeline_builds_safe_autonomous_visit_cards
   ```
4. 如需让 Codex/Grok/Antigravity 相关测试变绿：安装对应 CLI、配置可用的模型线路与凭据后重跑；否则应把预期失败数固定为当前水平。
5. 如需跑浏览器相关 JS 测试：
   ```bash
   npm install playwright
   npx playwright install
   cd aion-chat && node test_<name>.js
   ```
6. 期望基线（本机、无外部 CLI/凭据）：**2244 collected / 2187 passed / 61 failed entries / 1 skipped**；失败以外部 CLI、凭据、文案漂移为主。
