"""Packaging contract: runtime imports live in core dependencies, not extras."""

import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _pyproject() -> dict:
    return tomllib.loads((ROOT / "pyproject.toml").read_text("utf-8"))


def test_httpx_is_a_core_dependency():
    dependencies = _pyproject()["project"]["dependencies"]
    assert any(
        dependency.lower().startswith("httpx") for dependency in dependencies
    )


def test_httpx_is_not_duplicated_in_test_extras():
    extras = _pyproject()["project"]["optional-dependencies"]
    for name in ("test", "dev"):
        assert not any(
            dependency.lower().startswith("httpx")
            for dependency in extras[name]
        ), name
