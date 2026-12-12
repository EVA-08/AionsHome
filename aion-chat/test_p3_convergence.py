"""P3-T11 convergence: one readiness source, Catalog-backed models, defaults.

Everything here is offline.  Registry statuses are driven through the single
``build_registry`` seam with injected probes/secrets; the endpoint tests use the
isolated data-dir and app-client fixtures.
"""

from __future__ import annotations

import asyncio
import json

import pytest

from providers import (
    AuthError,
    BadRequestError,
    ChatRequest,
    CollectingUsageSink,
    ConfigError,
    ModelCatalog,
    ProviderRegistry,
    RateLimitError,
    TextChunk,
    TimeoutError as ProviderTimeoutError,
    UpstreamError,
    build_registry,
)
from providers.errors import CancelledError as ProviderCancelledError


EXPECTED_STATUS_PAIRS = [
    ("gemini", "chat"),
    ("vertex", "chat"),
    ("custom_openai", "chat"),
    ("codex_cli", "chat"),
    ("antigravity_acp", "chat"),
    ("siliconflow", "tts"),
    ("edge", "tts"),
    ("minimax", "tts"),
    ("elevenlabs", "tts"),
    ("openai", "asr"),
    ("dashscope", "asr"),
    ("gemini", "image"),
    ("openai_api", "image"),
    ("codex", "image"),
    ("flowai", "image"),
    ("gemini", "embedding"),
    ("custom_openai", "embedding"),
    ("tavily", "search"),
]

NOTHING_PROBES = {
    "which": lambda _name: None,
    "find_spec": lambda _name: None,
    "path_is_file": lambda _path: False,
    "path_is_dir": lambda _path: False,
    "codex_script": lambda: "",
    "acp_permissions": lambda: False,
}

# Isolate Vertex's own credential checks from the google-auth dependency group.
GOOGLE_INSTALLED_PROBES = {
    **NOTHING_PROBES,
    "find_spec": lambda name: object() if name == "google.auth" else None,
}


def _statuses(registry, capability):
    return {
        status.provider: status
        for status in registry.statuses()
        if status.capability == capability
    }


def _catalog_app_registry(**overrides):
    return build_registry(
        {}, lambda _name: "", probes=GOOGLE_INSTALLED_PROBES, **overrides
    )


def test_statuses_cover_every_provider_of_every_capability():
    registry = _catalog_app_registry()
    pairs = [(status.provider, status.capability) for status in registry.statuses()]
    assert pairs == EXPECTED_STATUS_PAIRS
    assert all(status.enabled in (True, False) for status in registry.statuses())


def test_status_reasons_are_explainable_and_secret_free():
    registry = _catalog_app_registry()
    chat = _statuses(registry, "chat")
    tts = _statuses(registry, "tts")
    asr = _statuses(registry, "asr")
    image = _statuses(registry, "image")
    embedding = _statuses(registry, "embedding")
    search = _statuses(registry, "search")

    # off / missing key / missing CLI / missing file / not configured are distinct.
    assert tts["minimax"].enabled is False
    assert tts["minimax"].reason == "未开启"
    assert chat["gemini"].reason == "缺少 Gemini 密钥"
    assert chat["vertex"].reason == "未配置 Vertex 凭证路径"
    assert chat["codex_cli"].reason == "缺少 Codex CLI"
    assert chat["antigravity_acp"].reason == "未找到本地命令：agy"
    assert chat["custom_openai"].reason == "未配置自定义线路"
    assert asr["dashscope"].reason == "未开启"
    assert asr["openai"].reason == "缺少语音转文字 API Key"
    assert image["openai_api"].reason == "未配置生图预设"
    assert image["codex"].reason == "未开启"
    assert embedding["custom_openai"].reason == "未配置嵌入模型地址"
    assert search["tavily"].reason == "缺少Tavily API Key"
    assert all(status.ready is False for status in registry.statuses())

    # A configured-but-missing file reports the file, not the path.
    vertex = build_registry(
        {"models": {"vertex_credentials_path": "C:/missing/vertex.json"}},
        lambda _name: "",
        probes=GOOGLE_INSTALLED_PROBES,
    )
    assert _statuses(vertex, "chat")["vertex"].reason == "缺少 Vertex 凭证文件"


def _ready_registry():
    secrets = {
        "gemini_key": "GEMINI-SECRET",
        "asr_api_key": "ASR-SECRET",
        "siliconflow_key": "SILICON-SECRET",
        "minimax_tts_key": "MINIMAX-SECRET",
        "elevenlabs_tts_key": "ELEVEN-SECRET",
        "embedding_api_key": "EMBED-SECRET",
        "tavily_api_key": "TAVILY-SECRET",
        "custom_model_routes.route1.api_key": "ROUTE-SECRET",
        "image_gen_api_presets.preset1.api_key": "IMAGE-SECRET",
    }
    snapshot = {
        "integrations": {
            "dashscope_asr": {"enabled": True},
            "minimax_tts": {"enabled": True},
            "elevenlabs": {"enabled": True, "expressive_voice_enabled": True},
            "codex_image": {"enabled": True},
            "flowwall_image": {"enabled": True},
            "tavily": {"enabled": True},
        },
        "models": {
            "vertex_credentials_path": "C:/credentials/vertex.json",
            "image_presets": [
                {"id": "preset1", "base_url": "https://img.invalid/v1", "model": "img"}
            ],
            "image_active_preset_id": "preset1",
            "embedding": {"base_url": "https://embed.invalid/v1"},
        },
    }
    models = {
        "Route-A": {
            "provider": "custom_openai",
            "model": "route-a",
            "base_url": "https://relay.invalid/v1",
            "route_id": "route1",
            "route_name": "Relay",
        }
    }
    probes = {
        "which": lambda _name: "C:/bin/node",
        "find_spec": lambda _name: object(),
        "path_is_file": lambda _path: True,
        "path_is_dir": lambda _path: True,
        "codex_script": lambda: "C:/codex.js",
        "acp_permissions": lambda: True,
    }
    return build_registry(
        snapshot,
        lambda name: secrets.get(name, ""),
        models=models,
        probes=probes,
    )


def test_every_provider_is_ready_when_requirements_are_present():
    registry = _ready_registry()
    statuses = registry.statuses()
    assert all(status.ready for status in statuses), [
        (status.provider, status.capability, status.reason)
        for status in statuses
        if not status.ready
    ]
    assert all(status.reason == "" for status in statuses)


def test_integration_overlays_reuse_exact_integration_semantics():
    registry = _ready_registry()
    overlays = registry.integration_statuses()
    assert set(overlays) == {
        "dashscope_asr",
        "minimax_tts",
        "elevenlabs",
        "expressive_voice",
        "codex_image",
        "flowwall_image",
        "tavily",
    }
    assert all(status.ready for status in overlays.values())

    disabled = _catalog_app_registry()
    assert disabled.integration_statuses()["codex_image"].reason == "未开启"
    assert (
        disabled.integration_statuses()["flowwall_image"].reason == "未开启"
    )


# ── Model Catalog endpoint ───────────────────────────────────────────────────
def test_models_endpoint_renders_catalog_and_preserves_contract(app_client):
    import config

    config.apply_settings(
        {
            "custom_model_routes": [
                {
                    "id": "relay1",
                    "name": "Relay One",
                    "base_url": "https://relay.invalid/v1",
                    "api_key": "ROUTE-SECRET",
                    "models": [{"key": "Relay-A", "model": "relay-a"}],
                }
            ]
        }
    )
    config.reload_settings()

    response = app_client.get("/api/models")
    assert response.status_code == 200
    rows = response.json()

    catalog = ModelCatalog(config.model_catalog_entries())
    expected = [info.key for info in catalog.iter_entries() if not info.disabled]
    expected = sorted(
        expected,
        key=lambda key: 1 if catalog.get(key).provider == "custom_openai" else 0,
    )
    assert [row["key"] for row in rows] == expected

    fields = {
        "key",
        "provider",
        "custom",
        "route_name",
        "transport_mode",
        "supports_safe_live",
    }
    assert all(set(row) == fields for row in rows)
    relay = next(row for row in rows if row["key"] == "Relay-A")
    assert relay["provider"] == "custom_openai"
    assert relay["custom"] is True
    assert relay["route_name"] == "Relay One"
    assert relay["transport_mode"] == "safe_live"
    assert relay["supports_safe_live"] is True
    # relay-model-last ordering
    assert rows[-1]["provider"] == "custom_openai"


def test_settings_integrations_overlay_registry_and_keep_out_of_scope(
    app_client,
):
    import config

    config.apply_settings({"minimax_tts_key": "MINIMAX-SECRET"})
    config.update_integration("minimax_tts", {"enabled": True})
    config.update_integration("dashscope_asr", {"enabled": True})

    integrations = app_client.get("/api/settings").json()["integrations"]

    assert integrations["minimax_tts"] == {
        "enabled": True,
        "ready": True,
        "reason": "",
    }
    assert integrations["dashscope_asr"]["enabled"] is True
    assert integrations["dashscope_asr"]["reason"] == "缺少语音转文字 API Key"
    assert integrations["codex_image"]["reason"] == "未开启"
    assert integrations["expressive_voice"]["reason"] == "未开启"
    # Out-of-scope integrations still come from integration_registry.
    assert "qq" in integrations and "lyria_song" in integrations
    assert integrations["lyria_song"]["reason"] == "未开启"


# ── models.defaults / models.fallbacks ──────────────────────────────────────
def test_models_defaults_round_trip_and_empty_is_absent_safe(isolated_data_dir):
    import config

    root = isolated_data_dir
    (root / "config.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "models": {
                    "defaults": {"chat": "官neon", "image": "gemini"},
                    "fallbacks": {
                        "chat": ["官3.8h", "官neon"],
                        "image": ["codex", "gemini"],
                    },
                },
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    config.reload_settings()

    snapshot = config.config_snapshot()
    assert snapshot["models"]["defaults"]["chat"] == "官neon"
    assert snapshot["models"]["fallbacks"]["image"] == ["codex", "gemini"]
    assert config.configured_default("chat") == "官neon"
    assert config.configured_fallbacks("chat") == ("官3.8h", "官neon")
    assert config.resolve_model_key("") == "官neon"

    # Any later settings save must not drop hand-edited nested values.
    config.apply_settings({"temperature": 0.5})
    snapshot = config.config_snapshot()
    assert snapshot["models"]["defaults"]["image"] == "gemini"
    assert snapshot["models"]["fallbacks"]["chat"] == ["官3.8h", "官neon"]

    # Clearing them restores the pre-T11 behavior: no implicit change.
    config.apply_settings({"models_defaults": {}, "models_fallbacks": {}})
    assert config.configured_default("chat") == ""
    assert config.configured_fallbacks("chat") == ()
    assert config.resolve_model_key("") == config.default_model_key()


def test_registry_defaults_honor_models_defaults():
    snapshot = {
        "models": {
            "defaults": {"chat": "Route-B", "image": "gemini", "embedding": "custom_openai"},
            "embedding": {"base_url": "https://embed.invalid/v1"},
        }
    }
    catalog = ModelCatalog(
        {
            "Route-A": {"provider": "p1", "model": "a"},
            "Route-B": {"provider": "p2", "model": "b"},
        }
    )
    registry = ProviderRegistry(
        catalog=catalog,
        get_secret=lambda _name: "",
        adapters={},
        config_snapshot=snapshot,
    )
    assert registry.default_chat_model() == "Route-B"
    assert registry.default_for("chat") == "Route-B"
    assert registry.default_for("image") == "gemini"
    assert registry.default_for("embedding") == "custom_openai"
    assert registry.default_for("tts") == "siliconflow"


# ── explicit fallback ───────────────────────────────────────────────────────
class _Adapter:
    provider_id = ""

    def __init__(self, provider_id, events):
        self.provider_id = provider_id
        self.events = events
        self.calls = 0
        self.models = []

    async def stream(self, request):
        self.calls += 1
        self.models.append(request.model)
        for event in self.events:
            if isinstance(event, BaseException):
                raise event
            yield event


class _FallbackRegistry:
    def __init__(self, first_events, second_events, *, errors=None):
        self.first = _Adapter("p1", first_events)
        self.second = _Adapter("p2", second_events)
        self.sink = CollectingUsageSink()
        self.registry = ProviderRegistry(
            catalog=ModelCatalog(
                {
                    "Route-A": {"provider": "p1", "model": "model-a"},
                    "Route-B": {"provider": "p2", "model": "model-b"},
                }
            ),
            get_secret=lambda _name: "",
            adapters={"p1": self.first, "p2": self.second},
            config_snapshot={
                "models": {
                    "fallbacks": {"chat": ["Route-B"]},
                    "defaults": {"chat": "Route-A"},
                }
            },
            usage_sink=self.sink,
        )


async def _collect(iterator):
    return [item async for item in iterator]


def _request():
    return ChatRequest(model="", messages=(), model_key="")


def test_fallback_retries_config_auth_rate_timeout_upstream():
    async def run(error):
        fixtures = _FallbackRegistry([error], [TextChunk("ok")])
        chunks = await _collect(
            fixtures.registry.stream_chat_with_fallback(_request())
        )
        assert chunks == [TextChunk("ok")]
        assert fixtures.first.calls == 1
        assert fixtures.second.calls == 1
        assert [record.outcome for record in fixtures.sink.records] == [
            "error",
            "success",
        ]

    for error in (
        ConfigError("未就绪", provider="p1", capability="chat"),
        AuthError("鉴权失败", provider="p1", capability="chat"),
        RateLimitError("限流", provider="p1", capability="chat"),
        ProviderTimeoutError("超时", provider="p1", capability="chat"),
        UpstreamError("上游失败", provider="p1", capability="chat"),
    ):
        asyncio.run(run(error))


def test_fallback_never_retries_cancel_or_bad_request():
    for error in (
        ProviderCancelledError("取消", provider="p1", capability="chat"),
        BadRequestError("参数无效", provider="p1", capability="chat"),
    ):
        fixtures = _FallbackRegistry([error], [TextChunk("should-not-run")])

        async def run():
            with pytest.raises(type(error)):
                await _collect(
                    fixtures.registry.stream_chat_with_fallback(_request())
                )

        asyncio.run(run())
        assert fixtures.first.calls == 1
        assert fixtures.second.calls == 0
        assert len(fixtures.sink.records) == 1


def test_fallback_stops_after_visible_chunk_and_names_attempts():
    fixtures = _FallbackRegistry(
        [TextChunk("partial"), UpstreamError("断流", provider="p1", capability="chat")],
        [TextChunk("second")],
    )

    async def run():
        seen = []
        with pytest.raises(UpstreamError) as caught:
            async for chunk in fixtures.registry.stream_chat_with_fallback(_request()):
                seen.append(chunk)
        assert seen == [TextChunk("partial")]
        assert fixtures.second.calls == 0
        assert caught.value.provider == "p1"
        assert fixtures.second.calls == 0
        assert len(fixtures.sink.records) == 1

    asyncio.run(run())


def test_fallback_exhaustion_names_every_attempt_without_secrets():
    fixtures = _FallbackRegistry(
        [UpstreamError("第一段失败", provider="p1", capability="chat")],
        [UpstreamError("第二段失败", provider="p2", capability="chat")],
    )

    async def run():
        with pytest.raises(UpstreamError) as caught:
            await _collect(fixtures.registry.stream_chat_with_fallback(_request()))
        message = str(caught.value)
        assert "p1" in message and "p2" in message
        assert "SECRET" not in message
        assert [record.provider for record in fixtures.sink.records] == ["p1", "p2"]

    asyncio.run(run())


def test_call_with_fallback_uses_explicit_order_only():
    calls = []

    async def factory(name):
        calls.append(name)
        raise ConfigError("未就绪", provider=name, capability="image")

    registry = ProviderRegistry(
        catalog=ModelCatalog(),
        get_secret=lambda _name: "",
        adapters={},
        config_snapshot={"models": {"fallbacks": {"image": ["flowai", "gemini"]}}},
    )
    with pytest.raises(ConfigError) as caught:
        asyncio.run(registry.call_with_fallback("image", factory, primary="codex"))
    assert calls == ["codex", "flowai", "gemini"]
    # Explicit fallbacks only: no provider outside the configured list was tried.
    message = str(caught.value)
    assert "codex" in message and "flowai" in message and "gemini" in message
