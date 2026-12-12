#!/usr/bin/env python3
"""Validate ``vendor/manifest.json`` against the wheel directory (ticket #96).

Structural validation (the default) never hashes every wheel.  It checks:

* the manifest schema and per-entry fields;
* every registered file exists and its name/version match the entry;
* the full + dev direct-dependency closure resolves, applying environment
  markers for the running interpreter;
* every required distribution has a satisfying, interpreter-compatible wheel
  registered in the manifest;
* every file under ``vendor/`` is registered (``unregistered file``).

``--verify-hashes`` additionally recomputes sha256 for each entry.  Offline
installers run the structural check before ``pip``; the slow hash pass is an
explicit opt-in.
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

from packaging.utils import parse_wheel_filename  # noqa: E402
from packaging.version import Version  # noqa: E402

from vendor_wheels import (  # noqa: E402
    SCHEMA_VERSION,
    build_resolution,
    sha256_file,
)

REPO_ROOT = _SCRIPT_DIR.parent

REQUIRED_ENTRY_FIELDS = (
    "file",
    "name",
    "version",
    "sha256",
    "group",
    "requires_dist",
    "python_tags",
    "platform_tags",
)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="校验 vendor 离线安装清单")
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
        help="清单文件（默认 <vendor>/manifest.json）",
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
    parser.add_argument(
        "--verify-hashes",
        action="store_true",
        help="额外校验每个 wheel 的 sha256（默认不哈希全部文件）",
    )
    return parser


def _load_manifest(manifest_path: Path) -> dict[str, object]:
    try:
        document = json.loads(manifest_path.read_text(encoding="utf-8"))
    except FileNotFoundError as error:
        raise ValueError(f"清单不存在：{manifest_path}") from error
    except json.JSONDecodeError as error:
        raise ValueError(f"清单不是合法 JSON：{manifest_path}（{error}）") from error
    if not isinstance(document, dict):
        raise ValueError("清单顶层必须是 JSON 对象")
    if document.get("schema_version") != SCHEMA_VERSION:
        raise ValueError(
            f"清单 schema_version 应为 {SCHEMA_VERSION}，"
            f"实际为 {document.get('schema_version')!r}"
        )
    if not isinstance(document.get("target_python"), str):
        raise ValueError("清单缺少 target_python")
    entries = document.get("entries")
    if not isinstance(entries, list):
        raise ValueError("清单缺少 entries 数组")
    for position, entry in enumerate(entries):
        if not isinstance(entry, dict):
            raise ValueError(f"entries[{position}] 必须是对象")
        missing = [field for field in REQUIRED_ENTRY_FIELDS if field not in entry]
        if missing:
            raise ValueError(
                f"entries[{position}] 缺少字段：{', '.join(missing)}"
            )
    return document


def _entry_versions(entries: list[dict[str, object]]) -> dict[str, set[Version]]:
    versions: dict[str, set[Version]] = {}
    for entry in entries:
        try:
            versions.setdefault(str(entry["name"]), set()).add(
                Version(str(entry["version"]))
            )
        except Exception:  # invalid version is reported by the field check
            pass
    return versions


def validate_vendor(
    vendor: Path,
    manifest_path: Path,
    requirements_full: Path,
    requirements_dev: Path,
    requirements_core: Path | None = None,
    optional_dir: Path | None = None,
    verify_hashes: bool = False,
) -> list[str]:
    """Return human-readable issue lines; an empty list means the vendor is valid."""
    issues: list[str] = []
    document = _load_manifest(manifest_path)
    entries = document["entries"]
    assert isinstance(entries, list)

    registered: set[str] = set()
    for entry in entries:
        filename = str(entry["file"]).replace("\\", "/")
        if filename in registered:
            issues.append(f"[manifest] 重复登记：{filename}")
        registered.add(filename)
        path = vendor / filename
        if not path.is_file():
            issues.append(f"[missing] 清单已登记但文件不存在：{filename}")
            continue
        try:
            parsed_name, parsed_version, _build, _tags = parse_wheel_filename(
                path.name
            )
        except Exception as error:
            issues.append(f"[manifest] 无法解析 wheel 文件名 {filename}：{error}")
            continue
        if parsed_name != str(entry["name"]):
            issues.append(
                f"[manifest] {filename} 的包名应为 {parsed_name}，"
                f"清单为 {entry['name']}"
            )
        if str(parsed_version) != str(entry["version"]):
            issues.append(
                f"[version] {filename} 的实际版本为 {parsed_version}，"
                f"清单为 {entry['version']}"
            )
        if not isinstance(entry["group"], str) or not entry["group"]:
            issues.append(f"[manifest] {filename} 的 group 必须是非空字符串")
        if not isinstance(entry["requires_dist"], list):
            issues.append(f"[manifest] {filename} 的 requires_dist 必须是数组")

    try:
        resolution = build_resolution(
            vendor,
            requirements_full,
            requirements_dev,
            requirements_core,
            optional_dir,
        )
    except (FileNotFoundError, ValueError, zipfile.BadZipFile) as error:
        raise ValueError(f"无法解析依赖闭包：{error}") from error

    issues.extend(issue.line() for issue in resolution.issues)

    versions_in_manifest = _entry_versions(entries)
    for name, version in sorted(resolution.selected.items()):
        if version is None:
            continue
        registered_versions = versions_in_manifest.get(name, set())
        if not registered_versions:
            issues.append(f"[missing] {name}=={version}（清单未登记该包）")
        elif version not in registered_versions:
            rendered = ", ".join(str(item) for item in sorted(registered_versions))
            issues.append(
                f"[version] {name} 需要 {version}，清单登记的是 {rendered}"
            )

    manifest_resolved = manifest_path.resolve()
    for path in sorted(vendor.rglob("*")):
        if not path.is_file():
            continue
        if path.resolve() == manifest_resolved:
            continue
        relative = path.relative_to(vendor).as_posix()
        if relative not in registered:
            issues.append(f"[unregistered] {relative}")

    if verify_hashes:
        for entry in entries:
            filename = str(entry["file"]).replace("\\", "/")
            path = vendor / filename
            if not path.is_file():
                continue
            actual = sha256_file(path)
            if actual != str(entry["sha256"]):
                issues.append(f"[sha256] {filename}（期望 {entry['sha256']}，实际 {actual}）")

    return issues


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    manifest_path = args.manifest or (args.vendor / "manifest.json")

    try:
        issues = validate_vendor(
            args.vendor,
            manifest_path,
            args.requirements_full,
            args.requirements_dev,
            args.requirements_core,
            args.optional_dir,
            verify_hashes=args.verify_hashes,
        )
    except ValueError as error:
        print(f"错误：{error}", file=sys.stderr)
        return 2

    if issues:
        print("vendor 清单校验失败：", file=sys.stderr)
        for issue in issues:
            print(issue, file=sys.stderr)
        return 1

    print(
        f"vendor 清单校验通过：{manifest_path}"
        + ("（含 sha256）" if args.verify_hashes else "（结构校验）")
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
