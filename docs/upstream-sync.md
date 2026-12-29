# Upstream sync ledger

- Upstream repository: <https://github.com/death34018-hue/AionsHome>
- Fork point: `bdbe101325dd159d86d245ff20a4a3305007bdaf` (2026-12-07)
- Last reviewed upstream `main`: `53c090292ddd27316c687c52877defddfcc94ac6` (2026-12-26)
- Reviewed on: 2026-12-29
- Sync policy: [ADR 0003](adr/0003-upstream-sync-without-merge.md)
- Tracking issue: #137

## How to sync

1. Fetch upstream `main` and compare against the last reviewed commit above.
2. Map each new feature or fix to a child issue and a batch (1: low risk, 2:
   medium/frontend or provider adaptation, 3: cross-context/large).
3. Branch from `main` (or the current `integration/upstream-sync` base while
   the sync PR is open), one feature per branch/PR. Port to our module layout
   (`providers/` + `chat_runtime/`, route packages, `autonomy/`, `camera/`,
   strict `config_store`) and adapt tests.
4. Run `scripts/check.ps1` plus any JS/node tests and Lounge check entry; use
   the Windows manual checklist for desktop GUI behavior.
5. Update the table below with the integration merge commit and status. Every
   sub-issue is marked `done` once its feature branch is merged into
   `integration/upstream-sync`; the sync PR to `main` is still pending.

Status values: `tracked`, `in-progress`, `done`, `skipped`.

## Feature mapping

| Batch | Feature | Upstream commit(s) | Sub-issue | Status | Integration merge |
| --- | --- | --- | --- | --- | --- |
| B1 | 用户画像过期条目清理与预算调整 | `11727b7` | #138 | done | `593785b` |
| B1 | 小厨房显式触发词与查看报错修复 | `f35c9a5` (查看), `11727b7` (触发词) | #139 | done | `7765759` |
| B1 | AGY 语音发送内容解析修复 | `11727b7` | #140 | done | `62ec0e5` |
| B1 | 球桌完整历史对话与记录导出 | `f35c9a5` | #141 | done | `3885828` |
| B1 | 手机桌面小组件留言文字 | `11727b7` | #142 | done | `c5de21f` |
| B1 | Codex 模型目录缓存合并与模型列表工具 | `f35c9a5` | #143 | done | `a8b2fff` |
| B2 | 音乐盒 JSON 乐谱与 Web Audio 合成器 | `11727b7` (主), `f35c9a5` (流限制) | #144 | done | `a72c9bd` |
| B2 | Home UI v3 文件夹与布局引擎 | `11727b7` (主), `f35c9a5` (Home 留言板入口) | #145 | done | `6092662` |
| B2 | Codex 6.3 Astra 原生音频支持 | `f35c9a5` | #146 | done | `953ca6b` |
| B2 | AGY/ACP 模型键迁移与显示规范化 | `f35c9a5` | #147 | done | `1114589` |
| B3 | 电脑桌面互动与网易云桌面播放 | `11727b7`, `ac1592b` | #148 | done | `6ff22d2` |
| B3 | 会客室主机接待（Aion 接待与空闲拜访报告） | `f35c9a5` | #149 | done | `2ce1755` |
| B3 | 电脑桌面屏幕涂鸦与自动清理 | `11727b7`, `ac1592b` | #150 | done | `7d885b0` |
| B3 | 电脑桌面鼠标轻拉、静默模式与 DND 保护 | `11727b7`, `ac1592b` | #151 | done | `80e3f12` |
| B3 | 电脑网易云桌面播放与网页音乐互斥 | `11727b7`, `ac1592b` | #152 | done | `bb3ca4d` |
| B3 | 会客室多主机接待记录与空闲拜访报告 | `f35c9a5` | #153 | done | `b318905` |

Note: `ac1592b` only adds the omitted `desktop_companion.py` file and is folded
into #148. All 16 upstream feature ports have landed on
`integration/upstream-sync`; the sync PR to `main` remains pending.

## Batch 2 (reviewed 2026-12-29)

Ported by hand from `7a6db37` / `53c0902`. Only the four features the operator
asked for were taken.

| Feature | Upstream commit(s) | Status |
| --- | --- | --- |
| 闹铃语音、弹出界面与 Android 闹铃浮层 | `7a6db37`, `53c0902` | done |
| 夜间时段监控提示音静音 | `7a6db37` | done |
| 自助行动同步卡片到聊天窗口 | `7a6db37` | done |
| 用户画像过期记录清理 | `7a6db37` | done |

`349a6da` on `main` already ported upstream batch 1 from `0707198` / `062c713`
(English Corner v2, extra TTS voices, BLE scale, freehand doodles and small
fixes).

Not ported, by operator decision: AGY handoff and surprise cards, AGY session
reuse, Codex/AGY prompt-cache changes, phone-ADB Xiaohongshu (`AionPhoneBridge`),
ambient-listening wake words, settings backup, auto-digest loop rework, MiniMax
sentinel support and autonomy wake jitter.
## Excluded upstream changes

| Change | Reason |
| --- | --- |
| `93edb5c` cleanup-only deletions of legacy files and tests | Cleanup, not a feature; some legacy files/tests still exist in our tree and removals need their own change with structural review. Widget-specific old classes/tests stay for #142; any later deletion is a separate cleanup. |
| Root `pytest.ini` from `93edb5c` | Conflicts with our `aion-chat/pytest.ini` (`addopts`, markers, timeout and test selection); our gate uses the existing config. |
