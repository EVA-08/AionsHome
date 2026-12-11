"""The checked-in ``config.example.json`` must match the runtime schema (#48).

The example ships with the repository, so it is validated by the default suite:
copying it to ``data/config.json`` must never fail schema validation, and it
must never grow a secret field or a credential-shaped value.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

import config_store


EXAMPLE_PATH = Path(__file__).resolve().with_name("config.example.json")

_SECRET_KEY_SUFFIXES = (
    "_key",
    "_api_key",
    "_token",
    "_secret",
    "_cookie",
    "_password",
)
_SECRET_VALUE_PREFIXES = ("sk-", "AIza", "ghp_", "xoxb-", "Bearer ")


def _walk(node, path: tuple[str, ...] = ()):
    """Yield ``(path, value)`` for every mapping entry in ``node``."""
    if isinstance(node, dict):
        for key, value in node.items():
            child_path = path + (str(key),)
            yield child_path, value
            yield from _walk(value, child_path)
    elif isinstance(node, list):
        for index, value in enumerate(node):
            yield from _walk(value, path + (str(index),))


@pytest.mark.unit
def test_config_example_validates_against_the_store_schema():
    raw = json.loads(EXAMPLE_PATH.read_text(encoding="utf-8"))

    assert raw["schema_version"] == config_store.SCHEMA_VERSION == 1
    model = config_store.ConfigFileModel.model_validate(raw)
    assert model.schema_version == config_store.SCHEMA_VERSION


@pytest.mark.unit
def test_config_example_contains_no_secret_names_or_values():
    raw = json.loads(EXAMPLE_PATH.read_text(encoding="utf-8"))

    for path, value in _walk(raw):
        dotted = ".".join(path)
        key = path[-1]
        assert key != "api_key", f"{EXAMPLE_PATH.name}:{dotted}: 示例不得包含 api_key"
        assert not config_store.is_known_secret_name(dotted), (
            f"{EXAMPLE_PATH.name}:{dotted}: 示例不得包含已知密钥名"
        )
        assert not key.endswith(_SECRET_KEY_SUFFIXES), (
            f"{EXAMPLE_PATH.name}:{dotted}: 示例不得包含密钥形字段名"
        )
        if isinstance(value, str):
            assert not value.strip().startswith(_SECRET_VALUE_PREFIXES), (
                f"{EXAMPLE_PATH.name}:{dotted}: 示例不得包含密钥形值"
            )
