# 一次性数据恢复 / 归档脚本

本目录保存 2026-07 数据事故后使用过的一次性恢复、校验与归档工具。它们**不是运行时依赖**，应用、定时任务和测试门禁都不会自动执行这里的内容。

使用前注意：

- 多数脚本硬编码了事故机器的绝对路径（例如 `F:\MyDreamWorld\...`、`H:\Aion的数据备份存档...`），换机后需要先改路径。
- 运行任何写库脚本前，先备份 `aion-chat/data/chat.db` 与相关 `data/` 子目录。
- 这些脚本没有统一的 CLI；`monthly_chat_archive.py` 的入口是 `archive_chat_windows(...)`。

| 文件 | 用途 |
| --- | --- |
| `monthly_chat_archive.py` | 按本地月份把私聊/群聊窗口归档到新会话；一次性归档工具。 |
| `archive_original_recovered_database.py` | 为事故前的完整数据库生成带校验的归档副本。 |
| `merge_theater_tts_cache.py` | 按消息 ID 合并剧场 TTS 分段缓存。 |
| `recover_chrome_cache_assets.py` | 从 Chrome HTTP 缓存快照恢复礼物图片和剧场产物。 |
| `recover_recycle_theater.py` | 从回收站中的旧 `chat.db` 恢复缺失的剧场行。 |
| `recover_recycle_theater_audio.py` | 从回收站恢复缺失的剧场 MP3。 |
| `restore_original_memory_state.py` | 恢复事故时点的两套旧记忆表。 |
| `restore_original_social_diary_state.py` | 合并事故时点的朋友圈与日记，保留较新的线上行。 |
| `restore_required_data_from_backup.py` | 按 allowlist 从备份恢复缺失的数据文件，不覆盖线上数据。 |
| `verify_original_memory_state.py` | 校验线上旧记忆表与事故源完全一致。 |
| `verify_original_social_diary_state.py` | 校验恢复后的朋友圈、日记、媒体和 Connor 记忆。 |
