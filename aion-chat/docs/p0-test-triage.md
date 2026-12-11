# P0 测试基线分诊（58 项处置表）

Ticket: #22（T9 全量验收）· Parent: #13
基线：`docs/research/2026-12-10-test-baseline.md`（`task/test-baseline`），58 个不同测试函数
验证分支：`p0/safety-net` `ceb2cc5`（集成 #14–#22 与代码评审修复）

本表记录基线中 58 个失败测试函数在当前合并树上的最终处置。每一行都已按当前代码复核；
`Reason` 列写的是“当前为什么这样处理”，不是基线失败原文。

## 结果摘要

| 项目 | 结果 |
| --- | --- |
| 默认套件（`pytest.ini` 默认表达式） | **2275 passed, 2 skipped, 25 deselected, 0 failed**（Git Bash，`sh` 可用；PowerShell 下 3 个 shell 可用性用例 skip，为 2272 passed / 5 skipped） |
| smoke（`pytest -m smoke`） | **1 passed** |
| `--collect-only` | exit 0（2302 collected，25 deselected） |
| 逆序文件顺序重跑（根目录 `test_*.py` 逆序） | **2238 passed, 2 skipped, 25 deselected, 0 failed** |
| `scripts/check.ps1` / `scripts/check.sh` | 均 exit 0 |
| 真实 `aion-chat/data/` | 套件前后文件哈希一致，`git status` 无新增变化 |

分类：A = 外部 CLI / 凭据 / 网络（25），B = 测试替身 / fixture / 测试卫生（10），
C = 源码 / 前端契约漂移（23）。

处置词表：

- **MARK**：打 `requires_cli` / `requires_network` 等 marker，默认套件不运行。
- **FIX-TEST**：补测试替身、签名或建表，不改生产行为。
- **UPDATE**：把过期期望更新为当前真实契约。
- **REWRITE**：把源码文本/旧分片断言改成行为断言。
- **TRIM**：保留测试，只删除过期的缓存键/旧文案片段。
- **DELETE**：测试只钉死旧缓存键，已删除。
- **SKIP-P1**：P1 删除目标，显式 skip 并移交。
- **ISOLATION**：不是契约漂移，按顺序/全局状态隔离问题修复。

## A. 外部 CLI / 凭据 / 网络（25）

| # | 测试 | 处置 | Reason |
| --- | --- | --- | --- |
| 1 | `test_codex_image_gen.py::test_broken_first_connection_uses_backup_without_waiting` | MARK `requires_cli` | 需要 bundled Codex CLI。Codex 是保留能力，不删除；P3 再补 fake 子进程契约。 |
| 2 | `test_codex_image_gen.py::test_cli_receives_small_copies_in_order_and_keeps_original_anchors` | MARK `requires_cli` | 同上。 |
| 3 | `test_codex_image_gen.py::test_codex_sends_all_named_photos_and_saves_image` | MARK `requires_cli` | 同上。 |
| 4 | `test_codex_image_gen.py::test_missing_image_keeps_provider_explanation_for_theater` | MARK `requires_cli` | 同上。 |
| 5 | `test_codex_image_gen.py::test_selfie_keeps_secondary_anchor_and_missing_photo_fails` | MARK `requires_cli` | 同上。 |
| 6 | `test_codex_image_gen.py::test_slow_original_can_win_after_backup_starts` | MARK `requires_cli` | 同上。 |
| 7 | `test_codex_image_gen.py::test_timeout_closes_stream_without_saving_an_unfinished_image` | MARK `requires_cli` | 同上。 |
| 8 | `test_codex_image_gen.py::test_two_photos_run_independently_and_expired_waiter_never_starts` | MARK `requires_cli` | 同上。 |
| 9 | `test_grok_cli.py::test_errors_reach_shared_consumers` | MARK `requires_cli` + **P1 handoff** | Grok CLI 缺失；Grok 线路是 P1 删除目标，只标记不修。 |
| 10 | `test_grok_cli.py::test_models_have_correct_efforts_and_default_to_high` | MARK `requires_cli` + **P1 handoff** | 同上。 |
| 11 | `test_grok_cli.py::test_provider_routes_effort_and_usage_without_leaking_thought` | MARK `requires_cli` + **P1 handoff** | 同上。 |
| 12 | `test_grok_cli.py::test_settings_round_trip` | MARK `requires_cli` + **P1 handoff** | 同上。 |
| 13 | `test_grok_image_gen.py::test_shared_route_and_settings_keep_other_sources` | MARK `requires_cli` + **P1 handoff** | 同上。 |
| 14 | `test_antigravity_cli.py::test_acp_carbon_low_enabled_and_sets_low_thought_level` | MARK `requires_cli` | 需要 AGY CLI / Gemini 凭据。Antigravity 是保留能力。 |
| 15 | `test_antigravity_cli.py::test_acp_chat_uses_existing_reasoning_field_and_original_route` | MARK `requires_cli` | 同上。 |
| 16 | `test_antigravity_cli.py::test_acp_route_passes_gemini_voice_and_labels_it` | MARK `requires_cli` | 同上（基线含 2 个 SUBFAILED）。 |
| 17 | `test_antigravity_cli.py::test_model_list_serves_saved_catalog_while_agy_refreshes` | MARK `requires_cli` | 同上。 |
| 18 | `test_antigravity_cli.py::test_model_selection_refreshes_runtime_catalog_and_stays_visible` | MARK `requires_cli` | 同上。 |
| 19 | `test_deprecated_cli_models.py::test_stream_ai_falls_back_instead_of_calling_gemini_cli` | MARK `requires_cli` + **P1 handoff** | Gemini CLI 线路不可用，且该分支是 P1 删除目标。 |
| 20 | `test_deprecated_cli_models.py::test_codex_defaults_to_gpt_5_5_with_gpt_5_6_tiers_disabled`（现名 `test_codex_catalog_uses_current_sol_tiers_and_retires_older_names`） | UPDATE（不是环境依赖） | 基线误归类：纯 `BUILTIN_MODELS` 断言，不需要 CLI。旧 `Codex` 键已被 `Codex-5.6-Sol` / `Codex-6.1-Sol` / `Codex-6.2-Sol` 取代，已更新为当前目录并留在默认套件。 |
| 21 | `test_taobao_native_mcp.py::test_login_failure_is_reported_without_retry` | MARK `requires_cli` | 需要本机淘宝原生 Node CLI（`H:/taobao/bin/cli-rpc.js`），不是通用网络。 |
| 22 | `test_taobao_native_mcp.py::test_native_stderr_error_is_preserved` | MARK `requires_cli` | 同上。 |
| 23 | `test_taobao_native_mcp.py::test_plain_stderr_failure_is_reported` | MARK `requires_cli` | 同上。 |
| 24 | `test_taobao_native_mcp.py::test_search_uses_known_working_node_command_and_stdin` | MARK `requires_cli` | 同上。 |
| 25 | `test_taobao_native_mcp.py::test_authorization_failure_survives_unavailable_cli_fallback` | MARK `requires_cli` | 同上。 |

## B. 测试替身 / fixture / 测试卫生（10）

| # | 测试 | 处置 | Reason |
| --- | --- | --- | --- |
| 26 | `test_chat_stream_safety.py::test_all_six_route_wrappers_forward_status_as_activity`（现名 `test_all_seven_route_wrappers_forward_status_as_activity`） | FIX-TEST | 合成 `exec` 环境补齐 `intercept_reaction_stream` 等自由名；当前生产有 7 个 `content_stream` 包装器，断言已更新为 7。 |
| 27 | `test_svakom_ai.py::test_real_private_and_group_prompt_assembly` | FIX-TEST | 测试调用补上生产已要求的 `ai_name` 关键字，生产调用点本来已传。 |
| 28 | `test_memory_search_evidence.py::test_reply_routes_can_continue_search_and_save_only_final_answer` | FIX-TEST | 测试自建 `messages` 表补 `reasoning_content` 列；生产 INSERT 一直包含该列。 |
| 29 | `test_chatroom_stream_safety.py::test_connor_whisper_delivery_does_not_start_separate_audio` | FIX-TEST | 测试 lambda 改为 `lambda text, atts, **_kwargs`，接受生产传入的 `resolve_xhs`。 |
| 30 | `test_chatroom_stream_safety.py::test_persisted_failed_reply_can_be_loaded_and_regenerated_by_same_ai` | FIX-TEST | 同上。 |
| 31 | `test_idle_autonomy_actions.py::test_aion_private_idle_message_saves_link_preview_attachments` | FIX-TEST | `_FakeCursor` 补 `fetchall()`，匹配 `insert_private_assistant_message` 的 `PRAGMA table_info` 探测。 |
| 32 | `test_pat.py::test_autonomy_aion_private_pat_is_removed_before_save` | SKIP-P1 | `pat` 是 P1 删除目标；生产在仅剥除 pat 后返回 `None`。显式 `@unittest.skip` 写明原因，移交给 P1，不硬改生产。 |
| 33 | `test_memory_count_api.py::test_search_keeps_global_totals_separate_from_matching_items` | FIX-TEST | 生产 `kind_totals` 有意包含 `friend`；期望更新为 `{"all": 3, "daily": 2, "friend": 0, "long_term": 1}`。 |
| 34 | `test_idle_autonomy_friend_visit.py::test_activity_timeline_builds_safe_autonomous_visit_cards` | FIX-TEST | Node 桩补 `global.setInterval = () => 0`，不再留下永不退出的 `node -e` 事件循环；用例可正常结束。 |
| 35 | `test_test_discovery_safety.py::test_test_modules_do_not_start_event_loops_during_import` | FIX-TEST | `test_simulate_home.py` / `test_simulate_outside.py` 的 `asyncio.run` 移入 `if __name__ == "__main__":`，导入不再启动真实事件循环。 |

## C. 源码 / 前端契约漂移（23）

| # | 测试 | 处置 | Reason |
| --- | --- | --- | --- |
| 36 | `test_chat_bubble_style_parity.py::test_main_chat_bubble_size_matches_chatroom` | REWRITE | 比较前解析 `var(--chatroom-message-font-size)`；两侧行为一致（13.5px），不再钉死 CSS 写法。 |
| 37 | `test_chat_regenerate.py::test_regenerate_discards_unvalidated_tail_when_stream_breaks` | REWRITE | safe_live 有意释出已校验前缀并隔离 16 字符尾部；断言改为“严格前缀 + 尾部不泄露 + 含中断提示”，不再硬编码 `reg`。 |
| 38 | `test_chatroom_composer_mobile_performance.py::test_chatroom_script_cache_key_includes_composer_fix` | DELETE | 只钉死旧日期缓存键；同文件另外 3 个 composer 行为测试保留。 |
| 39 | `test_chatroom_mobile_focus.py::test_post_send_focus_is_guarded_on_touch_devices` | TRIM | 删除旧 `chatroom-mobile-focus-20260704` 缓存键断言；focus guard 行为断言全部保留。 |
| 40 | `test_chatroom_persona_mobile_performance.py::test_chatroom_assets_are_cache_busted_for_the_persona_performance_fix` | DELETE | 只钉死旧 `persona-mobile-performance-20260721` 缓存键；同文件 3 个行为测试保留。 |
| 41 | `test_device_context_ui_contract.py::test_activity_page_contains_context_panels_and_status_endpoint` | UPDATE | 当前页面把旧 `contextPrimary` / `contextDevices` 拆成 `contextPc` / `contextPhone`；端点/AionDeviceContext 断言保留。 |
| 42 | `test_link_preview_ui.py::test_chatroom_renders_clickable_link_preview_cards` | UPDATE + TRIM | 头像尺寸常量 28px → 21px；删除旧缓存键断言，保留行为/CSS 结构断言。 |
| 43 | `test_link_preview_ui.py::test_main_chat_renders_clickable_link_preview_cards` | TRIM | 删除旧 `chat.css?v=link-preview-align-*` 缓存键断言，其余保留。 |
| 44 | `test_outdoor_loading_sync.py::test_settings_use_one_aggregate_endpoint` | REWRITE | 正常保存只走一次聚合 PATCH，不重载当前房间；`loadRooms()` 仅允许出现在房间切换 guard 之后。 |
| 45 | `test_sentinel_routes.py::test_settings_endpoint_persists_selected_route` | UPDATE（#20 响应形状） | PUT 现在返回 `image_gen_api_presets` / `image_gen_active_preset_id`；测试只断言 `ok is True` 并递归确认无明文密钥。 |
| 46 | `test_tts_providers.py::test_minimax_settings_save_without_changing_existing_tts_keys` | UPDATE（#20 响应形状） | 同上；TTS 密钥保留断言与掩码断言都保留。 |
| 47 | `test_health_ring_background_handoff.py::test_foreground_service_declares_connected_device_type_for_persistent_ble` | UPDATE | Manifest 当前为 `dataSync\|location\|connectedDevice\|mediaProjection\|camera\|mediaPlayback`；能力声明契约保留。 |
| 48 | `test_health_ring_background_handoff.py::test_ring_diagnostic_identifies_the_installed_build` | UPDATE | 当前 `build.gradle` 为 `versionCode 33` / `versionName "1.32"`；诊断标记断言保留。 |
| 49 | `test_miband_persistent_connection_contract.py::test_runtime_owns_one_connection_and_persists_backoff` | UPDATE | 当前签名是 `public boolean autoConnect()`；单连接 + 持久退避契约保留。 |
| 50 | `test_camera_sentinel_dispatch.py::test_dispatch_policy_uses_configured_names_and_clear_both_boundary` | TRIM | 删除旧提示词片段 `转账`；配置名、`main_ai`/`second_ai`/`both` 与危险边界断言保留。 |
| 51 | `test_english_corner.py::test_enabled_nonzero_count_adds_one_natural_dynamic_name_reminder` | REWRITE | 提醒已从 `capabilities` 移到 `context_builder.build_ability_block`；改为在该 seam 断言次数/姓名/提醒片段。 |
| 52 | `test_english_corner.py::test_enabled_zero_count_injects_nothing` | REWRITE | 同一次迁移；断言零计数时不注入提醒且 `get_unlearned_count` 恰好 await 一次。 |
| 53 | `test_english_corner.py::test_prompt_requires_structured_independent_daily_cards_and_dynamic_roles` | UPDATE + TRIM | 第一段旧文案换成当前 `互相礼貌寒暄`；删除已不在提示词中的 `不是真实记忆` / `不得写回`；其余结构化卡片契约保留。 |
| 54 | `test_wechat_mode.py::test_overflow_is_merged_without_dropping_text` | REWRITE | 当前渲染器把整段文本作为**一个**气泡；断言一个气泡包含全部四行，不丢文本。 |
| 55 | `test_wechat_mode_dispatcher.py::test_private_bubbles_send_sequentially`（现名 `test_private_reply_is_delivered_as_one_complete_message`） | REWRITE | 同一渲染器变更；断言只发送一次且内容完整，不再假设逐行气泡。 |
| 56 | `test_wechat_mode_dispatcher.py::test_retry_resumes_at_failed_bubble_without_resending_previous_bubble`（现名 `test_retry_resends_the_failed_message_without_duplicating_it`） | REWRITE | 单气泡重试：断言失败内容重发且不重复投递，`attempts[0] == attempts[1]`。 |
| 57 | `test_wechat_mode_dispatcher.py::test_ws_broadcast_continues_when_wechat_offer_raises` | ISOLATION | 基线在全量运行时失败、隔离时通过，属于全局 hook/状态泄漏；测试显式隔离相关全局 hook，断言不削弱。 |
| 58 | `test_miband_ai_health_context.py::test_ai_summary_uses_only_mi_band_wearable_data` | UPDATE | 睡眠摘要格式改为换行 + `小睡:… \| 3m` / `深睡:2m \| 浅睡:2m \| REM:1m`；仅用 Mi Band 数据、不混入其他设备的断言保留。 |

## P1 已知移交

P0 不为将被删除的代码硬修，以下项目随 P1 删除：

| 能力 | 当前测试处置 | P1 动作 |
| --- | --- | --- |
| Grok CLI / Grok 生图 | `test_grok_cli.py` ×4、`test_grok_image_gen.py` ×1 已打 `requires_cli` | 删除 provider 分支与这些测试 |
| Gemini CLI 对话分支 | `test_deprecated_cli_models.py::test_stream_ai_falls_back_instead_of_calling_gemini_cli` 已打 `requires_cli` | 删除分支与该测试 |
| AiPro（`aipro_key`） | 58 项失败中没有对应测试；设置脱敏仍保留 `aipro_key` 掩码 | 删除线路与密钥字段 |
| SiliconFlow 对话分支 | 58 项失败中没有对应测试；相关 deprecated 路由断言已更新为“隐藏 gemini_cli、保留 siliconflow 可见模型” | 删除对话分支 |
| `pat` 能力 | `test_pat.py::test_autonomy_aion_private_pat_is_removed_before_save` 显式 `@unittest.skip` | 删除能力与测试 |

另：基线唯一一条“过期 Codex 期望”已更新（第 20 行），不是环境依赖。

## Skip 清单

默认套件实际跳过 2 项，均有显式原因：

| 测试 | 原因 |
| --- | --- |
| `test_pat.py::test_autonomy_aion_private_pat_is_removed_before_save` | 显式 `@unittest.skip("P1 removal target: …")`。 |
| `test_codex_cli_minimal_mode.py::test_real_cli_prompt_omits_multi_agent_guidance` | 条件 `skipTest("bundled Codex CLI is unavailable")`；CLI 存在时会真正执行 prompt 断言。 |

未在本机触发的条件 skip（代码中均带原因，不是静默跳过）：

- `test_model_audio_input.py::test_browser_recordings_are_converted_to_wav_only_when_enabled`：仅当 `ffmpeg` 不存在时 `skipTest('FFmpeg not installed')`；本机存在 ffmpeg，用例实际执行并通过。
- `test_qq_social.py::...run_restart_script`：仅非 Windows 平台 `skipTest('Windows restart helper')`；本机 Windows 实际执行并通过。

另有 25 个测试被 marker 主动排除（`requires_cli`），不是 skip；默认套件输出中的 `25 deselected` 即这些环境依赖用例。

## 顺序独立性与数据隔离验证

- **逆序重跑**：收集默认套件涉及的 249 个测试文件，按文件名逆序传给 pytest。
  修复前发现 1 个顺序依赖失败：
  `test_triggered_message_reasoning.py::test_private_triggered_message_saves_and_broadcasts_reasoning`
  在隔离运行时因 `band_commands.with_band_vibration_attachment` 使用自己的 DB 连接、而
  `health_miband_commands` 表尚未由其他测试创建而失败。修复：该测试显式 fake
  `schedule.with_band_vibration_attachment`，不再依赖其他测试的建表副作用。
  修复后逆序重跑 **0 failed**。
- **数据隔离**：`aion-chat/conftest.py` 在导入项目模块前把 `AIONSHOME_DATA_DIR` 指向带
  `aionshome-tests-` 前缀的会话临时目录；`isolated_data_dir` 再把 config 常量以及已导入
  模块中的派生路径（例如 `activity.ACTIVITY_LOGS_DIR`、`book.BOOKS_DIR`、
  `mcp_client.MCP_SERVERS_PATH`、`home_assistant_events.EVENT_LOG_PATH`）逐测试重绑到新根。
  在逆序全量运行前后对 `aion-chat/data/` 下所有文件做 SHA-256 快照，哈希完全一致；
  `git status --porcelain` 在运行前后一致。
- **数据隔离缺陷修复**：T9 审计发现 `test_voice_call_overlay.py` 把 `cache_dir` 硬编码为
  `ROOT / "data" / "test_tts_cache"`，会在真实 `aion-chat/data/` 下生成
  `vc_test_s0.mp3` / `vc_test_s1.mp3`（`aion-chat/data/**` 被 gitignore，所以 `git status`
  看不出来）。已改为 `tempfile.TemporaryDirectory()`；删除真实目录后重跑，确认不再生成。
  生产侧独立计算 `data/` 路径的模块（ai_providers、antigravity_cli、grok_cli/grok_image_gen、
  home_assistant_events、mcp_servers/home_assistant_server、qq_social.worker）均已改为从
  `config.DATA_DIR` 或 `AIONSHOME_DATA_DIR` 派生。本轮复核又发现并修复了三处仍绕过 seam
  的派生路径：`ai_providers._resolve_attachment_path` 的 `data/qq_social/media`、
  `qq_social.media.DIRECTORY`、`qq_social_process.DIRECTORY`；现在它们都随 `config.DATA_DIR`
  重定向，默认套件不会再把 QQ 媒体/暂停标记写进真实 `aion-chat/data/`。
  唯一有意保留的 `__file__` 相对路径是 `intimacy_skill._POOL_PATH`
  （`data/intimacy_play_pool.json`）：它读取随代码提交的种子数据，不是运行时写入，
  固定指向仓库内的种子文件才是正确行为；它不属于 `AIONSHOME_DATA_DIR` seam。
  除上述已修复的三处与本条有意例外外，本轮没有发现其他写入真实 `aion-chat/data/` 的默认套件路径。

## 复现命令

```bash
cd aion-chat
python -m pytest                     # 默认套件（pytest.ini addopts 已含选择表达式）
python -m pytest -m smoke            # smoke
python -m pytest --collect-only -q   # 收集
cd ..
scripts/check.sh                     # POSIX / Git Bash
scripts/check.ps1                    # Windows PowerShell
```
