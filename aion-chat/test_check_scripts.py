"""Contract tests for the ``scripts/check.*`` environment validation.

The timeout is validated before pytest starts, so these tests invoke the real
script with an invalid value and finish immediately. ``AIONSHOME_PYTHON`` points
at a path that does not exist: without this guard the pre-fix ``check.sh`` would
accept ``0`` and fall through to running the whole suite.
"""

import os
import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
CHECK_SH = REPO_ROOT / "scripts" / "check.sh"


@pytest.mark.parametrize("value", ["0", "-1", "abc"])
def test_posix_check_rejects_non_positive_or_non_numeric_timeout(tmp_path, value):
    sh = shutil.which("sh")
    if not sh:
        pytest.skip("POSIX sh is not available")

    env = dict(os.environ)
    env["AIONSHOME_TEST_TIMEOUT_SECONDS"] = value
    env["AIONSHOME_PYTHON"] = str(tmp_path / "missing-python")

    result = subprocess.run(
        [sh, str(CHECK_SH)],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert result.returncode == 2, result.stdout + result.stderr
    assert "AIONSHOME_TEST_TIMEOUT_SECONDS must be a positive integer" in result.stderr


@pytest.mark.parametrize("value", ["0", "-1", "abc"])
def test_posix_check_rejects_non_positive_or_non_numeric_budget(tmp_path, value):
    sh = shutil.which("sh")
    if not sh:
        pytest.skip("POSIX sh is not available")

    env = dict(os.environ)
    env["AIONSHOME_TEST_BUDGET_SECONDS"] = value
    env["AIONSHOME_PYTHON"] = str(tmp_path / "missing-python")

    result = subprocess.run(
        [sh, str(CHECK_SH)],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert result.returncode == 2, result.stdout + result.stderr
    assert "AIONSHOME_TEST_BUDGET_SECONDS must be a positive integer" in result.stderr
