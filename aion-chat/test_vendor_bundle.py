"""Committed vendor bundle contract (ticket #104).

``test_vendor_manifest_tools.py`` exercises the generator/validator against
synthetic wheels.  These tests check the *real* committed bundle instead: the
wheels under ``vendor/`` plus ``vendor/manifest.json`` must cover the current
full + dev closure, so an offline ``pip install --no-index --find-links vendor``
does not fail on a missing wheel.

The bundle carries Windows x64 wheels for every interpreter in the
``target_python`` range (currently ``>=3.12,<3.15``) and is structural only (no
sha256 pass), so the default suite stays offline and fast.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest
from packaging.requirements import Requirement
from packaging.specifiers import InvalidSpecifier, SpecifierSet
from packaging.utils import canonicalize_name
from packaging.version import Version

from p5_test_support import SUBPROCESS_ENV

pytestmark = pytest.mark.unit

REPO_ROOT = Path(__file__).resolve().parents[1]
VENDOR = REPO_ROOT / "vendor"
MANIFEST = VENDOR / "manifest.json"
VALIDATOR = REPO_ROOT / "scripts" / "validate_vendor.py"
RUNTIME_PYTHON = Version(f"{sys.version_info.major}.{sys.version_info.minor}.0")


def _manifest_target() -> str | None:
    if not MANIFEST.is_file():
        return None
    document = json.loads(MANIFEST.read_text(encoding="utf-8"))
    target = document.get("target_python")
    return target if isinstance(target, str) else None


def _requires_matching_bundle() -> str | None:
    if sys.platform != "win32":
        return "vendor bundle carries Windows wheels"
    target = _manifest_target()
    if target is None:
        # Let the validation test report the missing manifest itself.
        return None
    try:
        supported = SpecifierSet(target)
    except InvalidSpecifier:
        return f"vendor manifest has an invalid target_python range: {target}"
    if not supported.contains(RUNTIME_PYTHON, prereleases=True):
        return f"vendor bundle targets Python {target}"
    return None


def test_committed_vendor_bundle_covers_full_and_dev_closure():
    reason = _requires_matching_bundle()
    if reason:
        pytest.skip(reason)

    completed = subprocess.run(
        [sys.executable, str(VALIDATOR)],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=SUBPROCESS_ENV,
        timeout=60,
    )
    assert completed.returncode == 0, completed.stdout + completed.stderr
    assert "校验通过" in completed.stdout


def test_vendor_keeps_lxml_as_transitive_reading_dependency():
    reason = _requires_matching_bundle()
    if reason:
        pytest.skip(reason)
    if not MANIFEST.is_file():
        pytest.fail("vendor/manifest.json 缺失（由 generate_vendor_manifest.py 生成）")

    entries = json.loads(MANIFEST.read_text(encoding="utf-8"))["entries"]
    lxml_entries = [entry for entry in entries if entry["name"] == "lxml"]
    assert lxml_entries, "ebooklib 的 lxml 传递依赖必须保留在 vendor/ 中"
    assert {entry["group"] for entry in lxml_entries} == {"reading"}
    for entry in lxml_entries:
        assert (VENDOR / entry["file"]).is_file()

    requirement_files = [
        REPO_ROOT / "aion-chat" / "requirements.txt",
        REPO_ROOT / "aion-chat" / "requirements-full.txt",
        REPO_ROOT / "aion-chat" / "requirements-dev.txt",
        *(REPO_ROOT / "aion-chat" / "requirements-optional").glob("*.txt"),
    ]
    direct_names = set()
    for path in requirement_files:
        for raw in path.read_text(encoding="utf-8").splitlines():
            line = raw.split("#", 1)[0].strip()
            if line:
                direct_names.add(canonicalize_name(Requirement(line).name))
    assert "lxml" not in direct_names
