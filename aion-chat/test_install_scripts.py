"""Static contract for the P5 install scripts and their documentation (#105).

The one-click and offline installers are the user-facing entry points that the
P5 dependency split must keep working unchanged (same file names, same launch
entry points, same parameters).  These tests only read the batch files: they
never execute them, install a package or touch the network.

The fixed contracts are:

* all three installers target ``aion-chat/requirements-full.txt`` (the
  single source of truth for "install everything") instead of the old single
  list;
* the offline installer runs the structural ``scripts/validate_vendor.py``
  check, without hashing, *before* it invokes pip, and stops with the package
  list visible when validation fails.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

REPO_ROOT = Path(__file__).resolve().parents[1]

INSTALLERS = (
    REPO_ROOT / "install.bat",
    REPO_ROOT / "一键安装环境.bat",
    REPO_ROOT / "离线安装环境.bat",
)

OFFLINE_INSTALLER = REPO_ROOT / "离线安装环境.bat"


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8", errors="ignore")


def _pip_requirement_targets(text: str) -> list[str]:
    """The ``requirements*.txt`` files passed to a pip invocation."""
    return re.findall(
        r"pip\s+install[^\r\n]*?-r\s+\"?([^\"\s]+requirements[^\"\s]*\.txt)",
        text,
        flags=re.IGNORECASE,
    )


@pytest.mark.parametrize("installer", INSTALLERS, ids=lambda path: path.name)
def test_installer_installs_the_full_manifest(installer):
    text = _read(installer)

    targets = _pip_requirement_targets(text)
    assert targets, f"{installer.name} does not invoke pip with a requirements file"
    assert all(target.endswith("requirements-full.txt") for target in targets), (
        f"{installer.name} must install requirements-full.txt, got {targets}"
    )
    # The old single list must not survive anywhere in the scripts.
    assert "aion-chat\\requirements.txt" not in text
    assert "aion-chat/requirements.txt" not in text


def test_offline_installer_validates_manifest_before_pip():
    text = _read(OFFLINE_INSTALLER)

    validate_at = text.find("validate_vendor.py")
    first_pip_at = re.search(r"pip\s+install", text, flags=re.IGNORECASE)
    assert validate_at != -1, "offline installer does not run scripts/validate_vendor.py"
    assert first_pip_at is not None, "offline installer does not invoke pip"
    assert validate_at < first_pip_at.start(), (
        "the vendor manifest must be validated before the first pip invocation"
    )


def test_offline_installer_shows_the_package_list_when_validation_fails():
    text = _read(OFFLINE_INSTALLER)
    lines = text.splitlines()

    validate_index = next(
        index
        for index, line in enumerate(lines)
        if "validate_vendor.py" in line
    )
    validate_line = lines[validate_index]

    # Structural validation only: no --verify-hashes, and stderr stays visible.
    assert "--verify-hashes" not in validate_line
    assert ">nul" not in validate_line.lower()
    assert "2>nul" not in validate_line.lower()

    # The failure branch must stop the script so pip never runs on a bad vendor.
    tail = "\n".join(lines[validate_index : validate_index + 12]).lower()
    assert "errorlevel" in tail
    assert "exit /b 1" in tail
