#!/usr/bin/env python3
"""Generate the ``vendor/manifest.json`` from wheel metadata (ticket #96).

The closure starts at ``requirements-full.txt`` + ``requirements-dev.txt``,
applies environment markers for the running interpreter, validates that every
required distribution has a compatible wheel, then records file name, canonical
package name, version, sha256, dependency group, ``Requires-Dist`` and wheel
tags for every wheel of the selected versions.

Example::

    python scripts/generate_vendor_manifest.py \
        --vendor vendor \
        --requirements-full aion-chat/requirements-full.txt \
        --requirements-dev aion-chat/requirements-dev.txt \
        --requirements-core aion-chat/requirements.txt \
        --optional-dir aion-chat/requirements-optional
"""

from __future__ import annotations

import argparse
import json
import sys
import zipfile
from pathlib import Path

_SCRIPT_DIR = Path(__file__).resolve().parent
if str(_SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPT_DIR))

from vendor_wheels import build_manifest  # noqa: E402

REPO_ROOT = _SCRIPT_DIR.parent


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="生成 vendor 离线安装清单")
    parser.add_argument(
        "--vendor",
        type=Path,
        default=REPO_ROOT / "vendor",
        help="包含 wheel 的目录（默认仓库 vendor/）",
    )
    parser.add_argument(
        "--manifest",
        type=Path,
        default=None,
        help="输出文件（默认 <vendor>/manifest.json）",
    )
    parser.add_argument(
        "--requirements-full",
        type=Path,
        default=REPO_ROOT / "aion-chat" / "requirements-full.txt",
    )
    parser.add_argument(
        "--requirements-dev",
        type=Path,
        default=REPO_ROOT / "aion-chat" / "requirements-dev.txt",
    )
    parser.add_argument(
        "--requirements-core",
        type=Path,
        default=REPO_ROOT / "aion-chat" / "requirements.txt",
        help="core 组清单，用于给条目分组",
    )
    parser.add_argument(
        "--optional-dir",
        type=Path,
        default=REPO_ROOT / "aion-chat" / "requirements-optional",
        help="可选组清单目录（*.txt，文件名即组名）",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    manifest_path = args.manifest or (args.vendor / "manifest.json")

    try:
        manifest, resolution = build_manifest(
            args.vendor,
            args.requirements_full,
            args.requirements_dev,
            args.requirements_core,
            args.optional_dir,
        )
    except (FileNotFoundError, ValueError, zipfile.BadZipFile) as error:
        print(f"错误：{error}", file=sys.stderr)
        return 2

    if manifest is None:
        print("清单生成失败：依赖闭包不完整。", file=sys.stderr)
        for issue in resolution.issues:
            print(issue.line(), file=sys.stderr)
        return 1

    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    manifest_path.write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    print(f"已生成 {manifest_path}（{len(manifest['entries'])} 个条目）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
