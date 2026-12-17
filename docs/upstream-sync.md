# Upstream sync ledger

- Upstream repository: <https://github.com/death34018-hue/AionsHome>
- Fork point: `bdbe101325dd159d86d245ff20a4a3305007bdaf` (2026-12-07)
- Last reviewed upstream `main`: `93edb5cd3fec5b1ca24da923a98e58fc451d319b` (2026-12-14)
- Reviewed on: 2026-12-17
- Sync policy: [ADR 0003](adr/0003-upstream-sync-without-merge.md)
- Tracking issue: #137

## How to sync

1. Fetch upstream `main` and compare against the last reviewed commit above.
2. Map each new feature or fix to a child issue and a batch (1: low risk, 2:
   medium/frontend or provider adaptation, 3: cross-context/large).
3. Branch from `main` (after `task/grok-only-migration` lands), one feature per
   branch/PR. Port to our module layout (`providers/` + `chat_runtime/`, route
   packages, `autonomy/`, `camera/`, strict `config_store`) and adapt tests.
4. Run `scripts/check.ps1` plus any JS/node tests and Lounge check entry; use
   the Windows manual checklist for desktop GUI behavior.
5. Update the table below with the merged PR/commit and status.

Status values: `tracked`, `in-progress`, `done`, `skipped`.

## Feature mapping

| Batch | Feature | Upstream commit(s) | Sub-issue | Status |
| --- | --- | --- | --- | --- |
| B1 | 用户画像过期条目清理与预算调整 | `11727b7` | #138 | tracked |
| B1 | 小厨房显式触发词与查看报错修复 | `f35c9a5` (查看), `11727b7` (触发词) | #139 | tracked |
| B1 | AGY 语音发送内容解析修复 | `11727b7` | #140 | tracked |
| B1 | 球桌完整历史对话与记录导出 | `f35c9a5` | #141 | tracked |
| B1 | 手机桌面小组件留言文字 | `11727b7` | #142 | tracked |
| B1 | Codex 模型目录缓存合并与模型列表工具 | `f35c9a5` | #143 | tracked |
| B2 | 音乐盒 JSON 乐谱与 Web Audio 合成器 | `11727b7` (主), `f35c9a5` (流限制) | #144 | tracked |
| B2 | Home UI v3 文件夹与布局引擎 | `11727b7` (主), `f35c9a5` (Home 留言板入口) | #145 | tracked |
| B2 | Codex 6.3 Astra 原生音频支持 | `f35c9a5` | #146 | tracked |
| B2 | AGY/ACP 模型键迁移与显示规范化 | `f35c9a5` | #147 | tracked |
| B3 | 电脑桌面互动与网易云桌面播放 | `11727b7`, `ac1592b` | #148 | tracked |
| B3 | 会客室主机接待（Aion 接待与空闲拜访报告） | `f35c9a5` | #149 | tracked |

Note: `ac1592b` only adds the omitted `desktop_companion.py` file and is folded
into #148.

## Excluded upstream changes

| Change | Reason |
| --- | --- |
| `93edb5c` cleanup-only deletions of legacy files and tests | Cleanup, not a feature; some legacy files/tests still exist in our tree and removals need their own change with structural review. Widget-specific old classes/tests stay for #142; any later deletion is a separate cleanup. |
| Root `pytest.ini` from `93edb5c` | Conflicts with our `aion-chat/pytest.ini` (`addopts`, markers, timeout and test selection); our gate uses the existing config. |
