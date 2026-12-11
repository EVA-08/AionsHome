"""Settings secret masking and PUT three-state (ticket #20).

All assertions run at the HTTP boundary or against the one shared mask helper,
so they describe observable response shape and storage semantics rather than
implementation details.
"""

from __future__ import annotations

import json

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
)


def expected_mask(value: str) -> str:
    """Spec mask for values of length >= 8 (independent restatement)."""
    return value[:4] + "*" * (len(value) - 8) + value[-4:]


def seed_values() -> dict:
    return {
        "gemini_key": TOP_SECRET,
        # Short secret: mask must hide it, never echo plaintext.
        "siliconflow_key": SHORT_SECRET,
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
def pinned_settings(app_client, monkeypatch) -> dict:
    """Seed known secrets into the settings dicts the endpoint modules read.

    ``isolated_data_dir`` rebinds modules imported before it runs; modules
    imported later (here: the app imports ``routes.settings``/``image_gen``)
    keep whichever dict they first imported. Point every settings consumer at
    the same seeded dict so HTTP handlers, helpers and assertions agree.
    """
    import config
    import image_gen
    from routes import settings as settings_routes

    values = seed_values()
    for module in (config, image_gen, settings_routes):
        monkeypatch.setattr(module, "SETTINGS", values)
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


def test_get_settings_hides_every_secret_shape(pinned_settings, app_client):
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
        "image_gen_api_key",
    ):
        assert field not in body

    assert body["gemini_key_masked"] == expected_mask(TOP_SECRET)
    assert body["siliconflow_key_masked"] == "****"
    assert body["asr_api_key_masked"] == expected_mask(ASR_SECRET)
    assert body["elevenlabs_tts_key_masked"] == expected_mask(ELEVEN_SECRET)
    assert body["luckin_mcp_token_masked"] == expected_mask(LUCKIN_SECRET)
    # Active preset key is exposed only through the masked top-level field.
    assert body["image_gen_api_key_masked"] == expected_mask(IMAGE_SECRET)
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


def test_put_three_state_keeps_absent_and_null_writes_and_clears(
    pinned_settings, app_client
):
    import config

    # Absent field: keep.
    response = app_client.put("/api/settings", json={})
    assert response.status_code == 200
    assert response.json()["ok"] is True
    assert config.SETTINGS["gemini_key"] == TOP_SECRET
    _assert_no_plaintext(response.json())

    # Explicit null: keep.
    response = app_client.put("/api/settings", json={"gemini_key": None})
    assert response.status_code == 200
    assert config.SETTINGS["gemini_key"] == TOP_SECRET

    # Non-empty string: write.
    replacement = "REPLACEMENT_GEMINI_SECRET_0987654321"
    response = app_client.put("/api/settings", json={"gemini_key": replacement})
    assert response.status_code == 200
    assert config.SETTINGS["gemini_key"] == replacement
    assert replacement not in json.dumps(response.json(), ensure_ascii=False)

    # Empty string: clear.
    response = app_client.put("/api/settings", json={"gemini_key": ""})
    assert response.status_code == 200
    assert config.SETTINGS["gemini_key"] == ""


def test_nested_image_presets_merge_by_id_and_hydrate_stored_keys(
    pinned_settings, app_client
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
    stored = _presets_by_id(config.SETTINGS["image_gen_api_presets"])
    assert stored["img1"]["api_key"] == IMAGE_SECRET
    assert stored["img2"]["api_key"] == updated_key

    body = response.json()
    _assert_no_plaintext(body)
    returned = _presets_by_id(body["image_gen_api_presets"])
    assert "api_key" not in returned["img1"]
    assert returned["img1"]["api_key_masked"] == expected_mask(IMAGE_SECRET)
    assert returned["img2"]["api_key_masked"] == expected_mask(updated_key)


def test_new_image_preset_without_key_is_rejected(pinned_settings, app_client):
    import config

    before = _presets_by_id(config.SETTINGS["image_gen_api_presets"])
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
    after = _presets_by_id(config.SETTINGS["image_gen_api_presets"])
    assert after["img1"]["api_key"] == before["img1"]["api_key"]
    assert "brand-new" not in after


def test_clearing_existing_image_preset_key_is_rejected(pinned_settings, app_client):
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

    assert response.status_code == 400
    stored = _presets_by_id(config.SETTINGS["image_gen_api_presets"])
    assert stored["img1"]["api_key"] == IMAGE_SECRET


def test_custom_route_hydrates_absent_key_and_allows_empty_key(
    pinned_settings, app_client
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
        routes = _routes_by_id(config.SETTINGS["custom_model_routes"])
        assert routes["route1"]["api_key"] == ROUTE_SECRET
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
        routes = _routes_by_id(config.SETTINGS["custom_model_routes"])
        assert routes["route1"]["api_key"] == ""
    finally:
        config.MODELS.clear()
        config.MODELS.update(models_before)


def test_put_settings_temperature_and_worldbook_responses_hide_secrets(
    pinned_settings, app_client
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
