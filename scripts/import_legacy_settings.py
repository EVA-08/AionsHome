#!/usr/bin/env python3
"""CLI wrapper for the one-time legacy configuration import (#39).

Default is a dry run: it prints the mapping summary and writes nothing.
``--apply`` writes ``config.json`` and ``secrets.json`` through the config
store; ``--force`` backs up existing target files first. Legacy sources are
never modified.

Examples::

    python scripts/import_legacy_settings.py --data-dir aion-chat/data
    python scripts/import_legacy_settings.py --data-dir aion-chat/data --apply
    python scripts/import_legacy_settings.py --data-dir aion-chat/data --apply --force --json
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[1]
_APP_DIR = _REPO_ROOT / "aion-chat"
if str(_APP_DIR) not in sys.path:
    sys.path.insert(0, str(_APP_DIR))

import legacy_settings_import  # noqa: E402

DEFAULT_DATA_DIR = _APP_DIR / "data"


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="把旧配置文件一次性导入 config.json / secrets.json（默认 dry-run）"
    )
    parser.add_argument(
        "--data-dir",
        default=str(DEFAULT_DATA_DIR),
        help="旧配置文件所在目录（默认 aion-chat/data）",
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="实际写入 config.json 与 secrets.json（默认只预览）",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="目标文件已存在时先写 *.bak-<timestamp> 备份再覆盖",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="以 JSON 输出摘要（不包含任何密钥原文）",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    data_dir = Path(args.data_dir)
    plan = legacy_settings_import.build_plan(data_dir)

    if not args.apply:
        summary = legacy_settings_import.summarize_plan(plan, applied=False)
        _emit(summary, as_json=args.json)
        return 0

    if not plan["sources"]:
        message = f"未在 {data_dir} 发现旧配置文件，未写入。"
        if args.json:
            print(json.dumps({"error": message}, ensure_ascii=False))
        else:
            print(message, file=sys.stderr)
        return 2

    try:
        result = legacy_settings_import.apply_plan(
            plan, data_dir, force=args.force
        )
    except legacy_settings_import.ImportTargetExistsError as exc:
        if args.json:
            print(json.dumps({"error": str(exc)}, ensure_ascii=False))
        else:
            print(str(exc), file=sys.stderr)
        return 2

    summary = legacy_settings_import.summarize_plan(
        plan, applied=True, result=result
    )
    _emit(summary, as_json=args.json)
    return 0


def _emit(summary: dict, *, as_json: bool) -> None:
    if as_json:
        print(json.dumps(summary, ensure_ascii=False, default=str))
    else:
        print(legacy_settings_import.format_summary(summary))


if __name__ == "__main__":
    raise SystemExit(main())
