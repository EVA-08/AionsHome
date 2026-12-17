"""Grok-only migration: operator default and visible-catalog filtering.

These tests are offline and do not build a real config store. They patch the
composed catalog inputs so the new operator switches are exercised in
isolation.
"""

from __future__ import annotations

import asyncio
from contextlib import ExitStack
from unittest.mock import patch

import config

GROK_ROUTE = {
    "id": "grok",
    "name": "xAI Grok",
    "base_url": "https://api.x.ai/v1",
    "models": [{"key": "Grok-4.7", "model": "grok-4.7", "vision": True}],
}

BUILTINS = {
    "Builtin-Gemini": {"provider": "gemini", "model": "gemini-x", "vision": True},
    "Builtin-Codex": {"provider": "codex_cli", "model": "gpt-x", "vision": True},
}


def _isolated(settings: dict):
    stack = ExitStack()
    stack.enter_context(patch.object(config, "SETTINGS", settings))
    stack.enter_context(patch.object(config, "BUILTIN_MODELS", BUILTINS))
    stack.enter_context(patch.object(config, "_antigravity_routes", return_value={}))
    stack.enter_context(patch.object(config, "get_secret", return_value=""))
    stack.enter_context(
        patch.object(
            config,
            "config_snapshot",
            return_value={
                "models": {"defaults": settings.get("models_defaults", {})}
            },
        )
    )
    return stack


def test_default_model_key_honors_configured_chat_default():
    settings = {
        "models_defaults": {"chat": "Grok-4.7"},
        "custom_model_routes": [GROK_ROUTE],
    }
    with _isolated(settings):
        assert config.default_model_key() == "Grok-4.7"


def test_visible_providers_hides_other_providers():
    settings = {
        "models_visible_providers": ["custom_openai"],
        "custom_model_routes": [GROK_ROUTE],
    }
    with _isolated(settings):
        entries = config.model_catalog_entries()
        assert "Grok-4.7" in entries
        assert "Builtin-Gemini" not in entries
        assert "Builtin-Codex" not in entries


def test_empty_visible_providers_keeps_every_model():
    settings = {"custom_model_routes": [GROK_ROUTE]}
    with _isolated(settings):
        entries = config.model_catalog_entries()
        assert "Grok-4.7" in entries
        assert "Builtin-Gemini" in entries
        assert "Builtin-Codex" in entries


def test_registry_does_not_readd_hidden_gemini_mirror():
    from providers import build_registry

    registry = build_registry(
        {},
        lambda _name: "",
        models={"Grok-4.7": {"provider": "custom_openai", "model": "grok-4.7"}},
    )
    keys = set(registry.catalog.model_keys())
    assert "Grok-4.7" in keys
    assert "官3.8h" not in keys


def test_codex_astra_registers_audio_route_and_respects_visible_providers():
    def catalog_with(visible_providers):
        settings = {
            "models_visible_providers": visible_providers,
            "custom_model_routes": [],
        }
        stack = ExitStack()
        stack.enter_context(patch.object(config, "SETTINGS", settings))
        stack.enter_context(patch.object(config, "_antigravity_routes", return_value={}))
        stack.enter_context(patch.object(config, "get_secret", return_value=""))
        stack.enter_context(
            patch.object(
                config,
                "config_snapshot",
                return_value={"models": {"defaults": settings.get("models_defaults", {})}},
            )
        )
        with stack:
            return config.model_catalog_entries()

    entry = {
        "provider": "codex_cli",
        "model": "gpt-6.3-astra",
        "vision": True,
        "audio": True,
        "transport_mode": "safe_live",
    }
    assert config.BUILTIN_MODELS["Codex-6.3-Astra"] == entry

    allowed = catalog_with(["codex_cli"])
    assert allowed["Codex-6.3-Astra"] == entry

    from providers import ModelCatalog

    info = ModelCatalog(allowed, include_builtins=False).get("Codex-6.3-Astra")
    assert info is not None
    assert info.capabilities == ("chat", "vision", "audio")

    grok_only = catalog_with(["custom_openai"])
    assert "Codex-6.3-Astra" not in grok_only


def test_book_connor_availability_uses_catalog_not_codex_js():
    import routes.book as book_api
    from services import connor as connor_service

    async def _run():
        with (
            patch.object(book_api, "_read_connor_persona", return_value="persona"),
            patch.object(
                book_api,
                "model_catalog_entries",
                return_value={"Grok-4.7": {"provider": "custom_openai"}},
            ),
            patch.object(
                connor_service, "_resolve_connor_model", return_value="Grok-4.7"
            ),
        ):
            assert await book_api._is_connor_available() is True

        with (
            patch.object(book_api, "_read_connor_persona", return_value="persona"),
            patch.object(book_api, "model_catalog_entries", return_value={}),
            patch.object(
                connor_service, "_resolve_connor_model", return_value="Grok-4.7"
            ),
        ):
            assert await book_api._is_connor_available() is False

    asyncio.run(_run())
