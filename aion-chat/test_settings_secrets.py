"""Settings API contract for the new config store (#38).

All assertions run at the HTTP boundary or against the shared mask helper, so
they describe observable response shape and storage semantics rather than
implementation details.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest


TOP_SECRET = "TOPLEVEL_SECRET_ABCDEFGHIJ"
SHORT_SECRET = "zq1"
IMAGE_SECRET = "IMAGE_PRESET_SECRET_1234567890"
IMAGE_SECRET_TWO = "IMAGE_PRESET_SECRET_TWO_1234567890"
ROUTE_SECRET = "ROUTE_SECRET_1234567890"
ASR_SECRET = "ASR_SECRET_1234567890"
ELEVEN_SECRET = "ELEVEN_SECRET_1234567890"
LUCKIN_SECRET = "LUCKIN_SECRET_1234567890"
# Exactly 8 characters: first4 + last4 would reproduce the raw value.
EIGHT_SECRET = "8CHARSEC"
ENV_TAVILY_SECRET = "ENV_TAVILY_SECRET_1234567890"

ALL_IMPLANTED = (
    TOP_SECRET,
    SHORT_SECRET,
    EIGHT_SECRET,
    IMAGE_SECRET,
    IMAGE_SECRET_TWO,
    ROUTE_SECRET,
    ASR_SECRET,
    ELEVEN_SECRET,
    LUCKIN_SECRET,
    ENV_TAVILY_SECRET,
)


def expected_mask(value: str) -> str:
    """Spec mask for values of length >= 8 (independent restatement)."""
    return value[:4] + "*" * (len(value) - 8) + value[-4:]


def seed_values() -> dict:
    return {
        "gemini_key": TOP_SECRET,
        # Short secret: mask must hide it, never echo plaintext.
        "siliconflow_key": SHORT_SECRET,
        "asr_base_url": "https://asr.invalid/v1",
        "asr_model": "asr-model",
        "asr_api_key": ASR_SECRET,
        "elevenlabs_tts_key": ELEVEN_SECRET,
        "luckin_mcp_token": LUCKIN_SECRET,
        "tavily_api_key": EIGHT_SECRET,
        "image_gen_provider": "existing",
        "image_gen_api_presets": [
            {
                "id": "img1",
                "name": "Img One",
                "base_url": "https://img-one.invalid/v1",
                "api_key": IMAGE_SECRET,
                "model": "image-model-one",
            },
            {
                "id": "img2",
                "name": "Img Two",
                "base_url": "https://img-two.invalid/v1",
                "api_key": IMAGE_SECRET_TWO,
                "model": "image-model-two",
            },
        ],
        "image_gen_active_preset_id": "img1",
        "custom_model_routes": [
            {
                "id": "route1",
                "name": "Route One",
                "base_url": "https://route-one.invalid/v1",
                "api_key": ROUTE_SECRET,
                "models": [{"key": "Unit Route Model", "model": "unit-route-model"}],
            }
        ],
    }


@pytest.fixture
def store_settings(isolated_data_dir):
    """Seed the real store (config.json/secrets.json) for one test."""
    import config

    values = seed_values()
    config.apply_settings(values)
    config.reload_settings()
    return values


def _presets_by_id(presets):
    return {item["id"]: item for item in presets}


def _routes_by_id(routes):
    return {item["id"]: item for item in routes}


def _assert_no_plaintext(payload, raws=ALL_IMPLANTED) -> str:
    text = json.dumps(payload, ensure_ascii=False)
    for raw in raws:
        assert raw not in text, raw
    return text


def _read_bytes(root: Path, name: str) -> bytes:
    path = Path(root) / name
    return path.read_bytes() if path.exists() else b""


def test_mask_secret_rules():
    from settings_serialization import mask_secret

    assert mask_secret("") == ""
    assert mask_secret(None) == ""
    assert mask_secret("short") == "****"
    assert mask_secret("1234567") == "****"
    # Exactly 8 would be first4 + zero stars + last4 without this guard.
    assert mask_secret("12345678") == "****"
    assert mask_secret(EIGHT_SECRET) == "****"
    assert mask_secret("123456789") == "1234*6789"
    assert mask_secret(TOP_SECRET) == expected_mask(TOP_SECRET)


def test_secret_fields_derive_from_the_store_model():
    import config_store
    import settings_serialization

    assert tuple(settings_serialization.SECRET_FIELDS) == tuple(
        config_store.TOP_LEVEL_SECRET_NAMES
    )


def test_get_settings_hides_every_secret_shape(store_settings, app_client):
    response = app_client.get("/api/settings")
    assert response.status_code == 200
    body = response.json()

    _assert_no_plaintext(body)

    # Top-level secrets are replaced by their masked names.
    for field in (
        "gemini_key",
        "siliconflow_key",
        "asr_api_key",
        "elevenlabs_tts_key",
        "luckin_mcp_token",
    ):
        assert field not in body

    # The retired image triple is gone from the flat response entirely.
    for legacy_field in (
        "image_gen_base_url",
        "image_gen_api_key",
        "image_gen_model",
        "image_gen_api_key_masked",
    ):
        assert legacy_field not in body

    assert body["gemini_key_masked"] == expected_mask(TOP_SECRET)
    assert body["siliconflow_key_masked"] == "****"
    assert body["asr_api_key_masked"] == expected_mask(ASR_SECRET)
    assert body["elevenlabs_tts_key_masked"] == expected_mask(ELEVEN_SECRET)
    assert body["luckin_mcp_token_masked"] == expected_mask(LUCKIN_SECRET)
    # A secret of exactly 8 characters still gets a fixed mask, never itself.
    assert body["tavily_api_key_masked"] == "****"
    assert EIGHT_SECRET not in json.dumps(body, ensure_ascii=False)
    # Absent secrets still get a mask field, and it is empty.
    assert body["gemini_free_key_masked"] == ""

    presets = _presets_by_id(body["image_gen_api_presets"])
    assert "api_key" not in presets["img1"]
    assert presets["img1"]["api_key_masked"] == expected_mask(IMAGE_SECRET)
    assert "api_key" not in presets["img2"]
    assert presets["img2"]["api_key_masked"] == expected_mask(IMAGE_SECRET_TWO)

    routes = _routes_by_id(body["custom_model_routes"])
    assert "api_key" not in routes["route1"]
    assert routes["route1"]["api_key_masked"] == expected_mask(ROUTE_SECRET)

    # New metadata for the settings page: configured/source state.
    assert body["config_schema_version"] == 1
    assert body["legacy_import_detected"] is False
    assert body["secrets_configured"]["gemini_key"] is True
    assert body["secrets_configured"]["gemini_free_key"] is False
    assert body["secret_sources"]["gemini_key"] == "file"
    assert body["secret_sources"]["tavily_api_key"] == "file"
    assert body["secret_sources"]["gemini_free_key"] == "none"


def test_get_settings_reports_integration_readiness_without_secrets(
    store_settings, app_client
):
    import config

    root = Path(config.DATA_DIR)
    raw_config = {
        "schema_version": 1,
        "integrations": {
            "location": {"enabled": True},
            "home_assistant": {"control_enabled": True},
        },
    }
    (root / "config.json").write_text(
        json.dumps(raw_config, ensure_ascii=False), encoding="utf-8"
    )
    config.load_settings()

    response = app_client.get("/api/settings")
    assert response.status_code == 200
    body = response.json()

    integrations = body["integrations"]
    assert isinstance(integrations, dict)
    # The disabled-by-default switch and both shared-integration halves exist.
    for integration_id in (
        "minimax_tts",
        "home_assistant_control",
        "home_assistant_events",
        "wechat_webhook",
        "wechat_openclaw",
        "lounge_mcp",
        "lounge_receptions",
        "ipwho_is",
    ):
        assert integration_id in integrations
    for status in integrations.values():
        assert set(status) == {"enabled", "ready", "reason"}
        assert isinstance(status["enabled"], bool)
        assert isinstance(status["ready"], bool)
        assert isinstance(status["reason"], str)

    assert integrations["minimax_tts"] == {
        "enabled": False,
        "ready": False,
        "reason": "未开启",
    }
    assert integrations["location"] == {
        "enabled": True,
        "ready": False,
        "reason": "缺少高德 API Key",
    }
    assert integrations["home_assistant_control"] == {
        "enabled": True,
        "ready": False,
        "reason": "缺少配置：Home Assistant 地址",
    }
    # The seeded Tavily key is present and tavily is enabled by default.
    assert integrations["tavily"] == {
        "enabled": True,
        "ready": True,
        "reason": "",
    }

    # Recursive response scan: neither seeded secret value may appear anywhere.
    _assert_no_plaintext(body)


def test_get_settings_marks_env_sources_without_leaking_values(
    store_settings, app_client, monkeypatch
):
    monkeypatch.setenv("TAVILY_API_KEY", ENV_TAVILY_SECRET)

    body = app_client.get("/api/settings").json()

    _assert_no_plaintext(body)
    assert body["secrets_configured"]["tavily_api_key"] is True
    assert body["secret_sources"]["tavily_api_key"] == "env"
    assert body["tavily_api_key_masked"] == expected_mask(ENV_TAVILY_SECRET)


def test_legacy_import_detected_only_when_config_json_is_missing(
    app_client, isolated_data_dir
):
    import config

    # Detection is existence-only: the runtime never reads these values.
    (Path(isolated_data_dir) / "settings.json").write_text(
        json.dumps({"gemini_key": "DETECTION-ONLY-0123456789"}),
        encoding="utf-8",
    )
    body = app_client.get("/api/settings").json()
    assert body["legacy_import_detected"] is True

    config.apply_settings({})
    body = app_client.get("/api/settings").json()
    assert body["legacy_import_detected"] is False


def test_put_three_state_keeps_absent_and_null_writes_and_clears(
    store_settings, app_client
):
    import config

    # Absent field: keep.
    response = app_client.put("/api/settings", json={})
    assert response.status_code == 200
    assert response.json()["ok"] is True
    assert config.get_secret("gemini_key") == TOP_SECRET
    _assert_no_plaintext(response.json())

    # Explicit null: keep.
    response = app_client.put("/api/settings", json={"gemini_key": None})
    assert response.status_code == 200
    assert config.get_secret("gemini_key") == TOP_SECRET

    # Non-empty string: write.
    replacement = "REPLACEMENT_GEMINI_SECRET_0987654321"
    response = app_client.put("/api/settings", json={"gemini_key": replacement})
    assert response.status_code == 200
    assert config.get_secret("gemini_key") == replacement
    assert replacement not in json.dumps(response.json(), ensure_ascii=False)

    # Empty string: clear.
    response = app_client.put("/api/settings", json={"gemini_key": ""})
    assert response.status_code == 200
    assert config.get_secret("gemini_key") == ""


def test_nested_image_presets_merge_by_id_and_hydrate_stored_keys(
    store_settings, app_client
):
    import config

    updated_key = "UPDATED_IMAGE_SECRET_5678901234"
    response = app_client.put(
        "/api/settings",
        json={
            "image_gen_api_presets": [
                {
                    "id": "img1",
                    "name": "Img One",
                    "base_url": "https://img-one.invalid/v1",
                    "model": "image-model-one",
                    # api_key omitted: stored key must be hydrated, and an
                    # echoed api_key_masked must never be treated as a key.
                    "api_key_masked": expected_mask(IMAGE_SECRET),
                },
                {
                    "id": "img2",
                    "name": "Img Two",
                    "base_url": "https://img-two.invalid/v1",
                    "model": "image-model-two",
                    "api_key": updated_key,
                },
            ],
            "image_gen_active_preset_id": "img1",
        },
    )

    assert response.status_code == 200
    assert config.get_secret("image_gen_api_presets.img1.api_key") == IMAGE_SECRET
    assert (
        config.get_secret("image_gen_api_presets.img2.api_key") == updated_key
    )

    body = response.json()
    _assert_no_plaintext(body)
    returned = _presets_by_id(body["image_gen_api_presets"])
    assert "api_key" not in returned["img1"]
    assert returned["img1"]["api_key_masked"] == expected_mask(IMAGE_SECRET)
    assert returned["img2"]["api_key_masked"] == expected_mask(updated_key)

    # The mask echoed by the client was never persisted as the key.
    disk = Path(config.DATA_DIR)
    assert expected_mask(IMAGE_SECRET).encode() not in _read_bytes(disk, "secrets.json")
    assert IMAGE_SECRET.encode() in _read_bytes(disk, "secrets.json")


def test_new_image_preset_without_key_is_rejected_without_writing(
    store_settings, app_client
):
    import config

    root = Path(config.DATA_DIR)
    config_before = _read_bytes(root, "config.json")
    secrets_before = _read_bytes(root, "secrets.json")

    response = app_client.put(
        "/api/settings",
        json={
            "image_gen_api_presets": [
                {
                    "id": "brand-new",
                    "name": "Brand New",
                    "base_url": "https://brand-new.invalid/v1",
                    "model": "brand-new-model",
                }
            ],
            "image_gen_active_preset_id": "brand-new",
        },
    )

    assert response.status_code == 400
    assert config.get_secret("image_gen_api_presets.brand-new.api_key") == ""
    assert _read_bytes(root, "config.json") == config_before
    assert _read_bytes(root, "secrets.json") == secrets_before


def test_clearing_existing_image_preset_key_is_allowed(store_settings, app_client):
    import config

    response = app_client.put(
        "/api/settings",
        json={
            "image_gen_api_presets": [
                {
                    "id": "img1",
                    "name": "Img One",
                    "base_url": "https://img-one.invalid/v1",
                    "api_key": "",
                    "model": "image-model-one",
                }
            ],
            "image_gen_active_preset_id": "img1",
        },
    )

    assert response.status_code == 200
    assert config.get_secret("image_gen_api_presets.img1.api_key") == ""


def test_legacy_image_fields_are_rejected_by_put(store_settings, app_client):
    import config

    root = Path(config.DATA_DIR)
    config_before = _read_bytes(root, "config.json")
    secrets_before = _read_bytes(root, "secrets.json")

    for field, value in (
        ("image_gen_base_url", "https://legacy.invalid/v1"),
        ("image_gen_api_key", "LEGACY-IMAGE-SECRET-0123456789"),
        ("image_gen_model", "legacy-model"),
    ):
        response = app_client.put("/api/settings", json={field: value})
        assert response.status_code == 400, field

    assert _read_bytes(root, "config.json") == config_before
    assert _read_bytes(root, "secrets.json") == secrets_before


def test_custom_route_hydrates_absent_key_and_allows_empty_key(
    store_settings, app_client
):
    import config

    models_before = dict(config.MODELS)
    try:
        # Absent key: stored key is hydrated.
        response = app_client.put(
            "/api/settings",
            json={
                "custom_model_routes": [
                    {
                        "id": "route1",
                        "name": "Route One",
                        "base_url": "https://route-one.invalid/v1",
                        "models": [
                            {"key": "Unit Route Model", "model": "unit-route-model"}
                        ],
                    }
                ]
            },
        )
        assert response.status_code == 200
        assert config.get_secret("custom_model_routes.route1.api_key") == ROUTE_SECRET
        _assert_no_plaintext(response.json())

        # Explicit empty string: clearing a custom-route key is allowed.
        response = app_client.put(
            "/api/settings",
            json={
                "custom_model_routes": [
                    {
                        "id": "route1",
                        "name": "Route One",
                        "base_url": "https://route-one.invalid/v1",
                        "api_key": "",
                        "models": [
                            {"key": "Unit Route Model", "model": "unit-route-model"}
                        ],
                    }
                ]
            },
        )
        assert response.status_code == 200
        assert config.get_secret("custom_model_routes.route1.api_key") == ""
    finally:
        config.MODELS.clear()
        config.MODELS.update(models_before)


def test_new_custom_route_without_key_is_rejected(store_settings, app_client):
    import config

    response = app_client.put(
        "/api/settings",
        json={
            "custom_model_routes": [
                {
                    "id": "brand-new-route",
                    "name": "Brand New",
                    "base_url": "https://brand-new.invalid/v1",
                    "models": [{"key": "Brand Model", "model": "brand-model"}],
                }
            ]
        },
    )

    assert response.status_code == 400
    assert config.get_secret("custom_model_routes.brand-new-route.api_key") == ""


def test_stored_files_never_contain_legacy_image_fields(store_settings, app_client):
    import config

    app_client.put("/api/settings", json={"image_gen_provider": "existing"})

    root = Path(config.DATA_DIR)
    serialized = (
        _read_bytes(root, "config.json") + _read_bytes(root, "secrets.json")
    ).decode("utf-8")
    for legacy_field in (
        "image_base_url",
        "image_gen_base_url",
        "image_gen_api_key",
        "image_gen_model",
    ):
        assert legacy_field not in serialized
    assert IMAGE_SECRET in serialized


def test_clear_secrets_clears_values_and_rejects_unknown_names(
    store_settings, app_client
):
    import config

    response = app_client.put(
        "/api/settings", json={"clear_secrets": ["gemini_key"]}
    )
    assert response.status_code == 200
    assert config.get_secret("gemini_key") == ""

    body = app_client.get("/api/settings").json()
    assert body["secrets_configured"]["gemini_key"] is False
    assert body["secret_sources"]["gemini_key"] == "none"
    assert body["gemini_key_masked"] == ""

    root = Path(config.DATA_DIR)
    config_before = _read_bytes(root, "config.json")
    secrets_before = _read_bytes(root, "secrets.json")

    response = app_client.put(
        "/api/settings", json={"clear_secrets": ["no_such_secret"]}
    )
    assert response.status_code == 400
    assert _read_bytes(root, "config.json") == config_before
    assert _read_bytes(root, "secrets.json") == secrets_before


def test_clearing_an_env_provided_secret_keeps_the_env_source(
    store_settings, app_client, monkeypatch
):
    import config

    monkeypatch.setenv("TAVILY_API_KEY", ENV_TAVILY_SECRET)

    response = app_client.put(
        "/api/settings", json={"clear_secrets": ["tavily_api_key"]}
    )
    assert response.status_code == 200
    assert config.get_secret("tavily_api_key") == ENV_TAVILY_SECRET

    body = app_client.get("/api/settings").json()
    _assert_no_plaintext(body)
    assert body["secrets_configured"]["tavily_api_key"] is True
    assert body["secret_sources"]["tavily_api_key"] == "env"

    # Clearing removed the file value; only the environment still supplies it.
    monkeypatch.delenv("TAVILY_API_KEY")
    assert config.get_secret("tavily_api_key") == ""


def test_put_persists_and_clears_a_dotted_integration_secret(
    store_settings, app_client
):
    import config

    secret = "HA-DOTTED-SECRET-0123456789"
    response = app_client.put(
        "/api/settings",
        json={"integrations.home_assistant.token": secret},
    )
    assert response.status_code == 200
    _assert_no_plaintext(response.json(), raws=(secret,))
    assert config.get_secret("integrations.home_assistant.token") == secret

    root = Path(config.DATA_DIR)
    disk = json.loads(_read_bytes(root, "secrets.json"))["secrets"]
    assert disk["integrations.home_assistant.token"] == secret
    assert secret not in _read_bytes(root, "config.json").decode("utf-8")

    response = app_client.put(
        "/api/settings",
        json={"clear_secrets": ["integrations.home_assistant.token"]},
    )
    assert response.status_code == 200
    assert config.get_secret("integrations.home_assistant.token") == ""
    disk = json.loads(_read_bytes(root, "secrets.json"))["secrets"]
    assert "integrations.home_assistant.token" not in disk


def test_put_persists_and_clears_a_dotted_mcp_header_secret(
    store_settings, app_client
):
    import config

    name = "integrations.mcp.servers.ai.headers.X-Api-Key"
    secret = "MCP-HEADER-SECRET-0123456789"
    response = app_client.put("/api/settings", json={name: secret})
    assert response.status_code == 200
    assert config.get_secret(name) == secret

    response = app_client.put("/api/settings", json={"clear_secrets": [name]})
    assert response.status_code == 200
    assert config.get_secret(name) == ""


def test_put_adapter_credentials_enable_the_matching_integrations(
    store_settings, app_client
):
    import config

    response = app_client.put(
        "/api/settings",
        json={
            "elevenlabs_tts_key": "ELEVEN-ENABLE-0123456789",
            "elevenlabs_aion_voice_id": "voice_A",
            "minimax_tts_key": "MINIMAX-ENABLE-0123456789",
            "minimax_tts_model": "speech-2.6-turbo",
            "asr_provider": "dashscope",
            "asr_base_url": "wss://dashscope.invalid",
            "asr_api_key": "DASHSCOPE-ENABLE-0123456789",
            "asr_model": "paraformer-realtime-v2",
            "image_gen_provider": "codex",
        },
    )
    assert response.status_code == 200

    assert config.get_integration("elevenlabs")["enabled"] is True
    assert config.get_integration("minimax_tts")["enabled"] is True
    assert config.get_integration("dashscope_asr")["enabled"] is True
    assert config.get_integration("codex_image")["enabled"] is True
    # A different provider does not turn the other adapter on.
    assert config.get_integration("flowwall_image")["enabled"] is False

    response = app_client.put(
        "/api/settings", json={"image_gen_provider": "flowai"}
    )
    assert response.status_code == 200
    assert config.get_integration("flowwall_image")["enabled"] is True

    # The Gemini key is also the Lyria key, so configuring it enables Lyria.
    response = app_client.put(
        "/api/settings", json={"gemini_key": "GEMINI-LYRIA-0123456789"}
    )
    assert response.status_code == 200
    assert config.get_integration("lyria_song")["enabled"] is True


def test_capability_expressive_voice_mirrors_the_integration_switch(
    store_settings, app_client
):
    import config

    assert (
        config.get_integration("elevenlabs")["expressive_voice_enabled"] is False
    )
    response = app_client.put(
        "/api/capabilities/expressive_voice", json={"enabled": True}
    )
    assert response.status_code == 200
    assert (
        config.get_integration("elevenlabs")["expressive_voice_enabled"] is True
    )

    response = app_client.put(
        "/api/capabilities/expressive_voice", json={"enabled": False}
    )
    assert response.status_code == 200
    assert (
        config.get_integration("elevenlabs")["expressive_voice_enabled"] is False
    )


def test_validation_failure_leaves_disk_and_memory_unchanged(
    store_settings, app_client
):
    import config

    root = Path(config.DATA_DIR)
    config_before = _read_bytes(root, "config.json")
    secrets_before = _read_bytes(root, "secrets.json")
    replacement = "SHOULD_NOT_PERSIST_SECRET_1234567890"

    response = app_client.put(
        "/api/settings",
        json={"gemini_key": replacement, "elevenlabs_tts_model": "unsupported"},
    )

    assert response.status_code == 400
    assert config.get_secret("gemini_key") == TOP_SECRET
    assert _read_bytes(root, "config.json") == config_before
    assert _read_bytes(root, "secrets.json") == secrets_before


def test_unknown_config_field_is_rejected_with_400(store_settings, app_client):
    response = app_client.put("/api/settings", json={"no_such_field": 1})
    assert response.status_code == 400


def test_info_integration_settings_persist_through_the_store(
    store_settings, app_client
):
    import config

    tavily_key = "NEW_TAVILY_SECRET_0123456789"
    luckin_token = "NEW_LUCKIN_TOKEN_0123456789"
    netease_cookie = "NEW_NETEASE_COOKIE_0123456789"

    response = app_client.put(
        "/api/settings",
        json={
            "luckin_mcp_enabled": True,
            "luckin_mcp_token": luckin_token,
            "luckin_default_longitude": "116.4",
            "luckin_default_latitude": "39.9",
            "tavily_api_key": tavily_key,
            "netease_music_u": netease_cookie,
        },
    )

    assert response.status_code == 200
    _assert_no_plaintext(
        response.json(), raws=(tavily_key, luckin_token, netease_cookie)
    )

    assert config.get_integration("luckin")["enabled"] is True
    assert config.get_integration("luckin")["longitude"] == "116.4"
    assert config.get_secret("luckin_mcp_token") == luckin_token
    assert config.get_secret("tavily_api_key") == tavily_key
    assert config.get_secret("netease_music_u") == netease_cookie

    root = Path(config.DATA_DIR)
    config_raw = json.loads(_read_bytes(root, "config.json"))
    secrets_raw = json.loads(_read_bytes(root, "secrets.json"))["secrets"]
    assert config_raw["integrations"]["luckin"]["enabled"] is True
    assert secrets_raw["tavily_api_key"] == tavily_key
    assert secrets_raw["luckin_mcp_token"] == luckin_token
    assert secrets_raw["netease_music_u"] == netease_cookie


def test_core_endpoints_persist_through_the_store(store_settings, app_client):
    import config

    response = app_client.put(
        "/api/settings/temperature", json={"temperature": 0.55}
    )
    assert response.status_code == 200
    assert response.json()["ok"] is True
    assert config.config_snapshot()["core"]["temperature"] == 0.55

    response = app_client.put(
        "/api/settings/video-call", json={"enabled": False}
    )
    assert response.status_code == 200
    assert response.json() == {"ok": True, "video_call_enabled": False}
    assert config.config_snapshot()["core"]["video_call_enabled"] is False

    response = app_client.put("/api/settings/pet", json={"enabled": True})
    assert response.status_code == 200
    assert response.json() == {"ok": True, "pet_enabled": True}
    assert config.config_snapshot()["core"]["pet_enabled"] is True

    response = app_client.put(
        "/api/settings/health-share", json={"enabled": True}
    )
    assert response.status_code == 200
    assert response.json() == {"ok": True, "health_share_enabled": True}
    assert config.config_snapshot()["core"]["health_share_enabled"] is True

    response = app_client.put(
        "/api/settings/image-gen", json={"enabled": True}
    )
    assert response.status_code == 200
    assert response.json() == {"ok": True, "image_gen_enabled": True}
    assert config.config_snapshot()["core"]["image_gen_enabled"] is True

    response = app_client.put(
        "/api/settings/song-gen", json={"enabled": True}
    )
    assert response.status_code == 200
    assert response.json() == {"ok": True, "song_gen_enabled": True}
    assert config.config_snapshot()["core"]["song_gen_enabled"] is True

    layout = {"version": 2, "positions": {"app.weather": 3}}
    response = app_client.put("/api/home/layout", json=layout)
    assert response.status_code == 200
    assert response.json() == {"ok": True, "layout": layout}
    assert config.config_snapshot()["core"]["home_layout"] == layout

    disk = json.loads((Path(config.DATA_DIR) / "config.json").read_text("utf-8"))
    assert disk["core"]["temperature"] == 0.55
    assert disk["core"]["video_call_enabled"] is False
    assert disk["core"]["pet_enabled"] is True
    assert disk["core"]["health_share_enabled"] is True
    assert disk["core"]["image_gen_enabled"] is True
    assert disk["core"]["song_gen_enabled"] is True
    # config.json stores overrides only, so a default version is not repeated.
    assert disk["core"]["home_layout"]["positions"] == layout["positions"]


def test_capability_and_background_writes_land_in_config_json(
    isolated_data_dir, app_client
):
    import config

    assert app_client.put(
        "/api/capabilities/pat", json={"enabled": False}
    ).status_code == 200
    assert app_client.put(
        "/api/capabilities/image_gen", json={"enabled": True}
    ).status_code == 200
    assert app_client.put(
        "/api/activity/config", json={"activity_tracking_enabled": True}
    ).status_code == 200
    assert app_client.put(
        "/api/proactive-companionship/aion", json={"enabled": True}
    ).status_code == 200

    disk = json.loads(
        (Path(isolated_data_dir) / "config.json").read_text(encoding="utf-8")
    )
    assert disk["core"]["capabilities"]["pat"] is False
    assert disk["core"]["image_gen_enabled"] is True
    assert disk["core"]["activity_tracking_enabled"] is True
    assert disk["core"]["proactive_companionship"]["aion_enabled"] is True


def test_taobao_settings_omitting_autonomy_preserves_the_switch(
    app_client, isolated_data_dir
):
    import config

    config.update_integration("taobao", {"enabled": True})
    response = app_client.put(
        "/api/taobao/settings",
        json={"transport": "native_bridge", "url": ""},
    )
    assert response.status_code == 200
    assert config.get_integration("taobao")["enabled"] is True

    disabled = app_client.put(
        "/api/taobao/settings",
        json={"transport": "native_bridge", "url": "", "autonomy_enabled": False},
    )
    assert disabled.status_code == 200
    assert config.get_integration("taobao")["enabled"] is False


def test_put_settings_temperature_and_worldbook_responses_hide_secrets(
    store_settings, app_client
):
    calls = (
        ("/api/settings", {}),
        ("/api/settings/temperature", {"temperature": 0.5}),
        ("/api/worldbook", {}),
    )
    for url, payload in calls:
        response = app_client.put(url, json=payload)
        assert response.status_code == 200, url
        body = response.json()
        _assert_no_plaintext(body)
        presets = body.get("image_gen_api_presets") or []
        assert presets, url
        for preset in presets:
            assert "api_key" not in preset
            assert preset["api_key_masked"]
