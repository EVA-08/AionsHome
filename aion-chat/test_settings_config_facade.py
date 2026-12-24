"""Facade tests for the config/secrets split (#37 / #47).

``config`` is the public face: ``SETTINGS`` is a read-only, secret-free view,
``apply_settings`` writes both new files atomically, and the runtime never
reads the legacy ``settings.json``.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest


def _read(path: Path) -> dict:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def test_config_and_secrets_paths_derive_from_the_data_dir(isolated_data_dir):
    import config

    root = Path(isolated_data_dir).resolve()
    assert Path(config.CONFIG_PATH).resolve() == (root / "config.json").resolve()
    assert Path(config.SECRETS_PATH).resolve() == (root / "secrets.json").resolve()
    assert "CONFIG_PATH" in config.DATA_PATH_NAMES
    assert "SECRETS_PATH" in config.DATA_PATH_NAMES


def test_apply_settings_writes_both_files_and_no_legacy(isolated_data_dir):
    import config

    values = {
        "gemini_key": "FACADE-GEMINI-0123456789",
        "temperature": 0.44,
        "image_gen_api_presets": [
            {
                "id": "p1",
                "name": "P1",
                "base_url": "https://img.invalid/v1",
                "model": "m1",
                "api_key": "FACADE-PRESET-0123456789",
            }
        ],
        "image_gen_active_preset_id": "p1",
    }
    config.apply_settings(values)

    root = Path(isolated_data_dir)
    assert not (root / "settings.json").exists()
    config_raw = _read(root / "config.json")
    secrets_raw = _read(root / "secrets.json")

    assert config_raw["schema_version"] == 1
    assert config_raw["core"]["temperature"] == 0.44
    assert "gemini_key" not in config_raw
    assert "api_key" not in config_raw["models"]["image_presets"][0]
    assert secrets_raw["secrets"]["gemini_key"] == "FACADE-GEMINI-0123456789"
    assert (
        secrets_raw["secrets"]["image_gen_api_presets.p1.api_key"]
        == "FACADE-PRESET-0123456789"
    )


def test_load_settings_ignores_a_legacy_settings_file(isolated_data_dir):
    import config

    config.apply_settings({"gemini_key": "NEW-FILE-0123456789", "temperature": 0.25})
    Path(config.SETTINGS_PATH).write_text(
        json.dumps({"gemini_key": "STALE-LEGACY-0123456789", "temperature": 0.9}),
        encoding="utf-8",
    )

    loaded = config.load_settings()

    assert config.get_secret("gemini_key") == "NEW-FILE-0123456789"
    assert loaded["temperature"] == 0.25
    assert "gemini_key" not in loaded


def test_legacy_only_data_root_loads_code_defaults(isolated_data_dir):
    import config

    values = {"gemini_key": "LEGACY-ONLY-0123456789", "temperature": 0.31}
    Path(config.SETTINGS_PATH).write_text(json.dumps(values), encoding="utf-8")

    loaded = config.load_settings()

    assert loaded["temperature"] is None
    assert config.get_secret("gemini_key") == ""
    assert not Path(config.CONFIG_PATH).exists()
    assert not Path(config.SECRETS_PATH).exists()


def test_get_key_and_model_helpers_read_secrets_from_the_store(isolated_data_dir):
    import config

    values = {
        "gemini_key": "GEMINI-KEY-0123456789",
        "gemini_free_key": "GEMINI-FREE-0123456789",
        "sentinel_api_key": "SENTINEL-KEY-0123456789",
        "sentinel_base_url": "https://sentinel.invalid/v1",
        "sentinel_model": "sentinel-model",
        "embedding_api_key": "EMBED-API-KEY-0123456789",
        "embedding_base_url": "https://embed.invalid/v1",
        "embedding_model": "embed-model",
    }
    config.apply_settings(values)

    assert config.get_key("gemini") == "GEMINI-KEY-0123456789"
    assert config.get_key("gemini_free") == "GEMINI-FREE-0123456789"
    assert config.get_sentinel_config()["api_key"] == "SENTINEL-KEY-0123456789"
    assert config.get_embedding_config()["api_key"] == "EMBED-API-KEY-0123456789"


def test_custom_model_routes_hydrate_keys_only_from_the_secret_store(
    isolated_data_dir,
):
    import config

    route = {
        "id": "route1",
        "name": "Route",
        "base_url": "https://route.invalid/v1",
        "api_key": "ROUTE-SECRET-0123456789",
        "models": [{"key": "Unit Route Model", "model": "unit-route-model"}],
    }
    config.apply_settings({"custom_model_routes": [route]})

    # Runtime normalization ignores an inline snapshot key and resolves the
    # stored secret by stable route id instead.
    forged = {**route, "api_key": "FORGED-SNAPSHOT-KEY"}
    normalized = config.normalize_custom_model_routes([forged])
    assert normalized[0]["api_key"] == "ROUTE-SECRET-0123456789"

    # The settings write path keeps the submitted key (already validated).
    submitted = config.normalize_custom_model_routes(
        [forged], hydrate_keys=False
    )
    assert submitted[0]["api_key"] == "FORGED-SNAPSHOT-KEY"

    # The on-demand catalog exposes the secret-sourced key on the runtime model.
    # The shared view carries the route without any api_key.
    assert "api_key" not in config.SETTINGS["custom_model_routes"][0]
    runtime = config.model_config("Unit Route Model")
    assert runtime["api_key"] == "ROUTE-SECRET-0123456789"
    assert runtime["route_id"] == "route1"


def test_get_secret_honours_the_env_allowlist_without_writing_it_back(
    isolated_data_dir, monkeypatch
):
    import config

    config.apply_settings({"tavily_api_key": "FILE-TAVILY-0123456789"})
    monkeypatch.setenv("TAVILY_API_KEY", "ENV-TAVILY-0123456789")

    assert config.get_secret("tavily_api_key") == "ENV-TAVILY-0123456789"
    assert (
        "ENV-TAVILY-0123456789"
        not in Path(config.SECRETS_PATH).read_text(encoding="utf-8")
    )


def test_existing_put_endpoint_splits_secret_and_non_secret(app_client, isolated_data_dir):

    response = app_client.put(
        "/api/settings",
        json={
            "gemini_key": "HTTP-GEMINI-0123456789",
            "embedding_base_url": "https://embed.invalid/v1",
        },
    )
    assert response.status_code == 200
    temperature_response = app_client.put(
        "/api/settings/temperature", json={"temperature": 0.55}
    )
    assert temperature_response.status_code == 200

    root = Path(isolated_data_dir)
    config_raw = _read(root / "config.json")
    secrets_raw = _read(root / "secrets.json")

    assert config_raw["core"]["temperature"] == 0.55
    assert (
        config_raw["models"]["embedding"]["base_url"]
        == "https://embed.invalid/v1"
    )
    assert "gemini_key" not in json.dumps(config_raw, ensure_ascii=False)
    assert secrets_raw["secrets"]["gemini_key"] == "HTTP-GEMINI-0123456789"
    assert not (root / "settings.json").exists()


def test_wechat_bridge_tokens_land_in_secrets(app_client, isolated_data_dir):
    response = app_client.put(
        "/api/settings/wechat-bridge",
        json={
            "webhook_token": "WEBHOOK-TOKEN-0123456789",
            "inbound_token": "INBOUND-TOKEN-0123456789",
        },
    )
    assert response.status_code == 200

    root = Path(isolated_data_dir)
    config_text = (root / "config.json").read_text(encoding="utf-8")
    secrets_raw = _read(root / "secrets.json")

    assert "WEBHOOK-TOKEN-0123456789" not in config_text
    assert "INBOUND-TOKEN-0123456789" not in config_text
    assert secrets_raw["secrets"]["wechat_bridge_webhook_token"] == (
        "WEBHOOK-TOKEN-0123456789"
    )
    assert secrets_raw["secrets"]["wechat_bridge_inbound_token"] == (
        "INBOUND-TOKEN-0123456789"
    )


def test_config_snapshot_exposes_effective_non_secret_config(isolated_data_dir, monkeypatch):
    import config

    config.apply_settings(
        {"gemini_key": "SNAPSHOT-SECRET-0123456789", "temperature": 0.42}
    )
    monkeypatch.setenv("HA_URL", "http://homeassistant.local:8123/")

    snapshot = config.config_snapshot()

    assert snapshot["core"]["temperature"] == 0.42
    assert snapshot["integrations"]["home_assistant"]["url"] == (
        "http://homeassistant.local:8123"
    )
    serialized = json.dumps(snapshot, ensure_ascii=False)
    assert "gemini_key" not in serialized
    assert "SNAPSHOT-SECRET-0123456789" not in serialized

    # A caller mutating the returned dict cannot mutate the live snapshot.
    snapshot["core"]["temperature"] = 9.9
    assert config.config_snapshot()["core"]["temperature"] == 0.42


def test_settings_reads_are_detached_from_the_live_snapshot(isolated_data_dir):
    import config

    config.apply_settings(
        {
            "home_layout": {"version": 2, "positions": {"app.weather": 3}},
            "custom_model_routes": [
                {
                    "id": "route1",
                    "name": "Route",
                    "base_url": "https://route.invalid/v1",
                    "api_key": "ROUTE-SECRET-0123456789",
                    "models": [{"key": "Unit Route Model", "model": "unit-route-model"}],
                }
            ],
        }
    )

    layout = config.SETTINGS["home_layout"]
    layout["positions"]["app.weather"] = 99
    routes = config.SETTINGS["custom_model_routes"]
    routes[0]["name"] = "Mutated"
    copied = config.SETTINGS.copy()
    copied["home_layout"]["positions"]["app.weather"] = 42

    assert config.SETTINGS["home_layout"]["positions"]["app.weather"] == 3
    assert config.SETTINGS["custom_model_routes"][0]["name"] == "Route"
    assert config.config_snapshot()["core"]["home_layout"]["positions"] == {
        "app.weather": 3
    }


def test_expressive_capability_is_mirrored_into_the_integration_switch(
    isolated_data_dir,
):
    import config

    config.apply_settings(
        {"ai_prompt_capabilities": {"expressive_voice": True}}
    )
    assert (
        config.get_integration("elevenlabs")["expressive_voice_enabled"] is True
    )

    config.apply_settings(
        {"ai_prompt_capabilities": {"expressive_voice": False}}
    )
    assert (
        config.get_integration("elevenlabs")["expressive_voice_enabled"] is False
    )
    # An integration flag written without the capability key is preserved.
    config.apply_settings({"ai_prompt_capabilities": {}})
    config.update_integration(
        "elevenlabs", {"expressive_voice_enabled": True}
    )
    assert (
        config.get_integration("elevenlabs")["expressive_voice_enabled"] is True
    )


def test_get_and_update_integration_round_trip(isolated_data_dir):
    import config

    updated = config.update_integration(
        "location",
        {"enabled": True, "home": {"lng": 120.1, "lat": 30.2},
         "thresholds": {"home_threshold": 300}},
    )

    assert updated["enabled"] is True
    assert updated["home"] == {"lng": 120.1, "lat": 30.2}
    assert updated["thresholds"]["home_threshold"] == 300
    # Unmentioned nested maps stay at their (empty) model defaults.
    assert updated["quiet_hours"] == {}

    raw = _read(Path(isolated_data_dir) / "config.json")
    assert raw["integrations"]["location"]["enabled"] is True
    assert raw["integrations"]["location"]["home"] == {"lng": 120.1, "lat": 30.2}

    # A nested merge keeps the fields not mentioned in this update.
    config.update_integration("location", {"thresholds": {"movement_threshold": 900}})
    after = config.get_integration("location")
    assert after["thresholds"]["home_threshold"] == 300
    assert after["thresholds"]["movement_threshold"] == 900
    assert after["home"] == {"lng": 120.1, "lat": 30.2}


def test_update_integration_rejects_secrets_and_unknown_sections(isolated_data_dir):
    import config

    with pytest.raises(config.ConfigValidationError):
        config.update_integration("location", {"amap_key": "SECRET-0123456789"})
    with pytest.raises(config.ConfigValidationError):
        config.update_integration("xhs", {"cookie": "SECRET-0123456789"})
    with pytest.raises(config.ConfigValidationError):
        config.update_integration("xhs", {"target_xsec_token": "SECRET-0123456789"})
    with pytest.raises(config.ConfigValidationError):
        config.update_integration("not_a_section", {"enabled": True})

    config_path = Path(isolated_data_dir) / "config.json"
    config_text = config_path.read_text(encoding="utf-8") if config_path.exists() else ""
    assert "SECRET-0123456789" not in config_text


def test_update_integration_preserves_existing_secrets(isolated_data_dir):
    import config

    config.set_secret("integrations.location.amap_key", "AMAP-0123456789")
    config.update_integration("location", {"enabled": True})

    assert config.get_secret("integrations.location.amap_key") == "AMAP-0123456789"
    raw = _read(Path(isolated_data_dir) / "secrets.json")
    assert raw["secrets"]["integrations.location.amap_key"] == "AMAP-0123456789"


def test_wechat_runtime_state_persists_outside_config_json(isolated_data_dir):
    import config
    import wechat_runtime

    state = wechat_runtime.state()
    state["wechat_last_route"] = {
        "source_type": "aion_private",
        "source_id": "conv-runtime-1",
    }
    state["wechat_bridge_bindings"] = {
        "aion_private:conv-runtime-1": {"context_token": "CTX-0123456789"},
    }
    state["wechat_bridge_pending_bindings"] = {"ABC123": {"code": "ABC123"}}
    state["wechat_bridge_pending_images"] = {"bot-1:peer-1": {"images": ["/uploads/a.png"]}}
    state["wechat_bridge_last_send"] = {"ok": True}
    state["wechat_mode_sessions"] = {"[]": {"enabled": True}}
    wechat_runtime.save()
    # The OpenClaw runtime's persistence seam calls ``save(runtime_state)``;
    # the fallback persistence callable must tolerate the argument.
    wechat_runtime.save(state)

    assert Path(config.WECHAT_RUNTIME_PATH).exists()

    # A normal configuration save must not touch runtime state.
    config.apply_settings({"temperature": 0.42})

    config_text = Path(config.CONFIG_PATH).read_text(encoding="utf-8")
    for key in (
        "wechat_last_route",
        "wechat_bridge_bindings",
        "wechat_bridge_pending_bindings",
        "wechat_bridge_pending_images",
        "wechat_bridge_last_send",
        "wechat_mode_sessions",
    ):
        assert key not in config_text

    wechat_runtime.reload()
    persisted = wechat_runtime.state()
    assert persisted["wechat_last_route"]["source_id"] == "conv-runtime-1"
    assert persisted["wechat_bridge_bindings"]["aion_private:conv-runtime-1"][
        "context_token"
    ] == "CTX-0123456789"
    assert persisted["wechat_bridge_last_send"] == {"ok": True}


def test_wechat_bridge_endpoints_never_return_raw_tokens(app_client, isolated_data_dir):
    import config

    webhook_secret = "WEBHOOK-TOKEN-0123456789"
    inbound_secret = "INBOUND-TOKEN-0123456789"
    put = app_client.put(
        "/api/settings/wechat-bridge",
        json={
            "webhook_enabled": True,
            "webhook_url": "https://wechat.invalid/hook",
            "webhook_token": webhook_secret,
            "inbound_token": inbound_secret,
        },
    )
    get = app_client.get("/api/settings/wechat-bridge")

    assert put.status_code == 200
    assert get.status_code == 200
    for response in (put, get):
        assert webhook_secret not in response.text
        assert inbound_secret not in response.text

    body = get.json()
    assert body["wechat_bridge_webhook_enabled"] is True
    assert body["wechat_bridge_webhook_url"] == "https://wechat.invalid/hook"
    assert body["wechat_bridge_webhook_token_configured"] is True
    assert body["wechat_bridge_webhook_token_source"] == "file"
    assert body["wechat_bridge_webhook_token_masked"]
    assert body["wechat_bridge_inbound_token_configured"] is True
    assert body["wechat_bridge_inbound_token_source"] == "file"
    assert body["wechat_bridge_inbound_token_masked"]

    assert config.get_secret("wechat_bridge_webhook_token") == webhook_secret
    assert config.get_secret("wechat_bridge_inbound_token") == inbound_secret

    # Echoing the mask back must not overwrite the stored secret.
    masked = body["wechat_bridge_webhook_token_masked"]
    app_client.put(
        "/api/settings/wechat-bridge", json={"webhook_token": masked}
    )
    assert config.get_secret("wechat_bridge_webhook_token") == webhook_secret


def test_wechat_split_switches_report_independent_readiness(app_client, isolated_data_dir):
    import config
    import wechat_runtime

    config.apply_settings({"wechat_bridge_webhook_token": "WEBHOOK-TOKEN-0123456789"})
    openclaw_home = Path(isolated_data_dir) / "missing-openclaw"
    response = app_client.put(
        "/api/settings/wechat-bridge",
        json={
            "webhook_enabled": True,
            "openclaw_enabled": True,
            "webhook_url": "https://wechat.invalid/hook",
            "openclaw_home": str(openclaw_home),
        },
    )
    assert response.status_code == 200

    settings = app_client.get("/api/settings").json()
    webhook = settings["integrations"]["wechat_webhook"]
    openclaw = settings["integrations"]["wechat_openclaw"]
    assert webhook == {"enabled": True, "ready": True, "reason": ""}
    assert openclaw["enabled"] is True
    assert openclaw["ready"] is False
    assert openclaw["reason"] == "未找到目录：OpenClaw 目录"

    # Runtime state is not part of config.json and not returned as raw tokens.
    assert "wechat_last_route" not in Path(config.CONFIG_PATH).read_text(
        encoding="utf-8"
    )
    runtime_state = wechat_runtime.state()
    assert isinstance(runtime_state, dict)
    assert runtime_state is wechat_runtime.state()


def test_wechat_inbound_auth_reads_the_store_secret(app_client, isolated_data_dir):
    import config
    from fastapi import HTTPException
    from routes.wechat import _check_inbound_token

    # An empty token keeps the historical no-auth behaviour.
    _check_inbound_token(None)

    config.set_secret("wechat_bridge_inbound_token", "INBOUND-TOKEN-0123456789")
    _check_inbound_token("Bearer INBOUND-TOKEN-0123456789")
    with pytest.raises(HTTPException) as excinfo:
        _check_inbound_token("Bearer wrong")
    assert excinfo.value.status_code == 401


def test_secrets_configured_and_secret_sources(isolated_data_dir, monkeypatch):
    import config

    config.apply_settings(
        {
            "gemini_key": "CONFIGURED-GEMINI-0123456789",
            "tavily_api_key": "FILE-TAVILY-0123456789",
        }
    )
    monkeypatch.setenv("TAVILY_API_KEY", "ENV-TAVILY-0123456789")

    configured = config.secrets_configured()
    assert configured["gemini_key"] is True
    assert configured["tavily_api_key"] is True
    assert configured["asr_api_key"] is False
    assert all(isinstance(value, bool) for value in configured.values())

    sources = config.secret_sources()
    assert sources["gemini_key"] == "file"
    assert sources["tavily_api_key"] == "env"
    assert sources["asr_api_key"] == "none"
    assert all(source in {"env", "file", "none"} for source in sources.values())
