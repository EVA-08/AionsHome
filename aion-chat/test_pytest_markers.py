"""Contract tests for the pytest marker configuration in ``pytest.ini``.

These tests run pytest in a subprocess against a throwaway probe module, so they
exercise the real command-line selection rules (``addopts`` and a CLI ``-m``)
without importing any project code or depending on ``conftest.py``.
"""

import os
import subprocess
import sys
from pathlib import Path

APP_DIR = Path(__file__).resolve().parent
PYTEST_INI = APP_DIR / "pytest.ini"

PROBE_MODULE = """\
import pytest


def test_plain():
    pass


@pytest.mark.unit
def test_unit():
    pass


@pytest.mark.integration
def test_integration():
    pass


@pytest.mark.requires_cli
def test_requires_cli():
    pass


@pytest.mark.requires_network
def test_requires_network():
    pass


@pytest.mark.requires_playwright
def test_requires_playwright():
    pass


@pytest.mark.slow
def test_slow():
    pass


@pytest.mark.smoke
def test_smoke():
    pass
"""


def _collected_test_names(tmp_path, *extra_args):
    probe = tmp_path / "test_marker_probe.py"
    probe.write_text(PROBE_MODULE, encoding="utf-8")
    env = dict(os.environ)
    # The probe must be hermetic: inherited pytest/session variables would make
    # the child pytest load the project conftest or a stale data root.
    for name in ("PYTEST_ADDOPTS", "PYTEST_CURRENT_TEST", "PYTEST_DEBUG_TEMPROOT",
                 "AIONSHOME_DATA_DIR"):
        env.pop(name, None)
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-c",
            str(PYTEST_INI),
            "--collect-only",
            "-q",
            "-p",
            "no:cacheprovider",
            *extra_args,
            str(probe),
        ],
        cwd=str(tmp_path),
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    # `--collect-only -q` prints one node id per line. The probe lives outside
    # the ini's rootdir, so pytest prints the bare ``::test_name`` suffix.
    return {
        line.strip().rsplit("::", 1)[-1]
        for line in result.stdout.splitlines()
        if "::" in line and not line.strip().startswith("=")
    }


def test_default_selection_excludes_external_and_smoke_markers(tmp_path):
    collected = _collected_test_names(tmp_path)

    assert collected == {"test_plain", "test_unit", "test_integration"}


def test_cli_smoke_selection_overrides_default_and_runs_only_smoke(tmp_path):
    collected = _collected_test_names(tmp_path, "-m", "smoke")

    assert collected == {"test_smoke"}
