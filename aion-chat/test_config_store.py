"""Store-seam tests for config.json / secrets.json (#37).

These exercise the internal storage engine directly with an explicit data root
and environment mapping (the seam agreed for P2). They never touch the live
``aion-chat/data`` directory, the network, or any external CLI.
"""

from __future__ import annotations

import json
import os
import stat
import threading

import pytest


def _write_json(path, payload):
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")


def _read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def test_empty_root_uses_code_defaults(tmp_path):
    import config_store

    state = config_store.load_state(tmp_path, environ={})

    assert state.config["core"]["video_call_enabled"] is True
    assert state.config["core"]["image_gen_enabled"] is False
    assert state.config["integrations"]["tavily"]["enabled"] is True
    assert state.config["integrations"]["location"]["enabled"] is False
    assert state.config["models"]["custom_routes"] == []
    assert state.config["models"]["sentinel"]["route"] == "original"

    # Defaults live only in code: nothing is materialised on disk, and the
    # flat compatibility view carries no defaults.
    assert state.to_flat_settings() == {}
    assert state.get_secret("gemini_key", environ={}) == ""
    assert not (tmp_path / "config.json").exists()
    assert not (tmp_path / "secrets.json").exists()


def test_legacy_image_fields_are_dropped_from_stored_files(tmp_path):
    """Stored legacy image fields are retired on load, not validated or kept."""
    import config_store

    _write_json(
        tmp_path / "config.json",
        {
            "schema_version": 1,
            "models": {
                "image_base_url": "https://legacy.invalid/v1",
                "image_model": "legacy-model",
                "image_active_preset_id": "p1",
                "image_presets": [
                    {
                        "id": "p1",
                        "name": "P1",
                        "base_url": "https://img.invalid/v1",
                        "model": "img-model",
                    }
                ],
            },
        },
    )
    _write_json(
        tmp_path / "secrets.json",
        {
            "schema_version": 1,
            "secrets": {
                "gemini_key": "GEMINI-SECRET-0123456789",
                "image_gen_api_key": "LEGACY-IMAGE-SECRET-0123456789",
                "image_gen_api_presets.p1.api_key": "PRESET-SECRET-0123456789",
            },
        },
    )

    state = config_store.load_state(tmp_path, environ={})

    assert "image_base_url" not in state.config["models"]
    assert "image_model" not in state.config["models"]
    assert state.get_secret("image_gen_api_key", environ={}) == ""
    assert (
        state.get_secret("image_gen_api_presets.p1.api_key", environ={})
        == "PRESET-SECRET-0123456789"
    )

    # The next write persists the cleaned shape.
    config_store.update_config(tmp_path, {"temperature": 0.4}, environ={})
    config_raw = _read_json(tmp_path / "config.json")
    secrets_raw = _read_json(tmp_path / "secrets.json")
    assert "image_base_url" not in config_raw["models"]
    assert "image_model" not in config_raw["models"]
    assert "image_gen_api_key" not in secrets_raw["secrets"]


def test_old_config_scrubs_removed_runtime_and_image_fields(tmp_path):
    """A pre-T10 file still loads; unknown fields elsewhere stay rejected."""
    import config_store

    _write_json(
        tmp_path / "config.json",
        {
            "schema_version": 1,
            "core": {
                "temperature": 0.6,
                "idle_autonomy": {
                    "enabled": True,
                    "next_delay_minutes": 12,
                    "last_actor": "aion",
                },
            },
            "models": {
                "image_gen_base_url": "https://legacy.invalid/v1",
                "image_gen_model": "legacy-model",
                "image_gen_api_key": "legacy-secret",
            },
        },
    )
    _write_json(
        tmp_path / "secrets.json",
        {"schema_version": 1, "secrets": {"image_gen_api_key": "legacy-secret"}},
    )

    state = config_store.load_state(tmp_path, environ={})

    assert state.config["core"]["temperature"] == 0.6
    idle = state.config["core"]["idle_autonomy"]
    assert "next_delay_minutes" not in idle
    assert "last_actor" not in idle
    assert state.get_secret("image_gen_api_key", environ={}) == ""
    # The next write persists the cleaned shape without resurrecting them.
    config_store.update_config(tmp_path, {"temperature": 0.7}, environ={})
    raw = _read_json(tmp_path / "config.json")
    assert "next_delay_minutes" not in raw["core"]["idle_autonomy"]
    serialized = json.dumps(raw, ensure_ascii=False)
    assert "next_delay_minutes" not in serialized
    assert "last_actor" not in serialized
    assert "image_gen_base_url" not in serialized
    assert "image_gen_api_key" not in serialized


def test_write_from_flat_never_persists_legacy_image_fields(tmp_path):
    import config_store

    config_store.write_from_flat(
        tmp_path,
        {
            "image_gen_base_url": "https://legacy.invalid/v1",
            "image_gen_api_key": "LEGACY-IMAGE-SECRET-0123456789",
            "image_gen_model": "legacy-model",
        },
        environ={},
    )

    config_raw = _read_json(tmp_path / "config.json")
    secrets_raw = _read_json(tmp_path / "secrets.json")
    serialized = json.dumps({"config": config_raw, "secrets": secrets_raw})
    assert "image_gen_base_url" not in serialized
    assert "image_gen_api_key" not in serialized
    assert "image_gen_model" not in serialized


def test_write_from_flat_splits_config_and_secrets(tmp_path):
    import config_store

    flat = {
        "gemini_key": "GEMINI-SECRET-0123456789",
        "temperature": 0.5,
        "video_call_enabled": False,
        "image_gen_provider": "existing",
        "image_gen_api_presets": [
            {
                "id": "p1",
                "name": "Preset",
                "base_url": "https://img.invalid/v1",
                "model": "img-model",
                "api_key": "PRESET-SECRET-0123456789",
            }
        ],
        "image_gen_active_preset_id": "p1",
        "custom_model_routes": [
            {
                "id": "route1",
                "name": "Route",
                "base_url": "https://route.invalid/v1",
                "api_key": "ROUTE-SECRET-0123456789",
                "models": [{"key": "M", "model": "m-1"}],
            }
        ],
        "asr_provider": "openai",
        "wechat_bridge_enabled": True,
        "wechat_bridge_webhook_token": "WEBHOOK-SECRET-0123456789",
    }

    state = config_store.write_from_flat(tmp_path, flat, environ={})
    config_raw = _read_json(tmp_path / "config.json")
    secrets_raw = _read_json(tmp_path / "secrets.json")
    config_text = json.dumps(config_raw, ensure_ascii=False)
    secrets_text = json.dumps(secrets_raw, ensure_ascii=False)

    assert config_raw["schema_version"] == 1
    assert secrets_raw["schema_version"] == 1

    # Secrets only in secrets.json, flat names only.
    for raw in (
        "GEMINI-SECRET-0123456789",
        "PRESET-SECRET-0123456789",
        "ROUTE-SECRET-0123456789",
        "WEBHOOK-SECRET-0123456789",
    ):
        assert raw not in config_text
        assert raw in secrets_text

    assert secrets_raw["secrets"]["gemini_key"] == "GEMINI-SECRET-0123456789"
    assert (
        secrets_raw["secrets"]["image_gen_api_presets.p1.api_key"]
        == "PRESET-SECRET-0123456789"
    )
    assert (
        secrets_raw["secrets"]["custom_model_routes.route1.api_key"]
        == "ROUTE-SECRET-0123456789"
    )
    assert (
        secrets_raw["secrets"]["wechat_bridge_webhook_token"]
        == "WEBHOOK-SECRET-0123456789"
    )

    # Non-secret values only in config.json, no secret-shaped fields leak in.
    assert config_raw["core"]["temperature"] == 0.5
    assert config_raw["core"]["video_call_enabled"] is False
    assert config_raw["integrations"]["wechat"]["enabled"] is True
    assert config_raw["models"]["image_active_preset_id"] == "p1"
    assert config_raw["models"]["image_presets"][0]["id"] == "p1"
    assert "api_key" not in config_raw["models"]["image_presets"][0]
    assert "api_key" not in config_raw["models"]["custom_routes"][0]

    # The flat compatibility view hydrates secrets back by stable name.
    flat_back = state.to_flat_settings()
    assert flat_back["gemini_key"] == "GEMINI-SECRET-0123456789"
    assert flat_back["temperature"] == 0.5
    assert flat_back["image_gen_api_presets"][0]["api_key"] == "PRESET-SECRET-0123456789"
    assert flat_back["custom_model_routes"][0]["api_key"] == "ROUTE-SECRET-0123456789"
    assert state.get_secret("gemini_key", environ={}) == "GEMINI-SECRET-0123456789"


def test_unknown_config_field_is_rejected_with_path(tmp_path):
    import config_store

    _write_json(
        tmp_path / "config.json",
        {"schema_version": 1, "core": {"temperature": 0.5, "no_such_field": 1}},
    )

    with pytest.raises(config_store.ConfigValidationError) as excinfo:
        config_store.load_state(tmp_path, environ={})

    message = str(excinfo.value)
    assert "core.no_such_field" in message
    assert "Extra inputs are not permitted" in message


def test_unknown_top_level_config_field_is_rejected(tmp_path):
    import config_store

    _write_json(tmp_path / "config.json", {"schema_version": 1, "surprise": {}})

    with pytest.raises(config_store.ConfigValidationError) as excinfo:
        config_store.load_state(tmp_path, environ={})

    assert "surprise" in str(excinfo.value)


def test_wrong_schema_version_is_rejected(tmp_path):
    import config_store

    _write_json(tmp_path / "config.json", {"schema_version": 2})
    with pytest.raises(config_store.ConfigValidationError) as excinfo:
        config_store.load_state(tmp_path, environ={})
    assert "schema_version" in str(excinfo.value)

    # A native file must carry schema_version explicitly.
    _write_json(tmp_path / "config.json", {"core": {"temperature": 0.2}})
    with pytest.raises(config_store.ConfigValidationError) as excinfo:
        config_store.load_state(tmp_path, environ={})
    assert "schema_version" in str(excinfo.value)


def test_unknown_secret_name_is_rejected_with_path(tmp_path):
    import config_store

    _write_json(tmp_path / "config.json", {"schema_version": 1})
    _write_json(
        tmp_path / "secrets.json",
        {"schema_version": 1, "secrets": {"not_a_secret": "x"}},
    )

    with pytest.raises(config_store.ConfigValidationError) as excinfo:
        config_store.load_state(tmp_path, environ={})

    assert "secrets.not_a_secret" in str(excinfo.value)


def test_invalid_value_is_rejected_without_touching_files(tmp_path):
    import config_store

    config_store.write_from_flat(
        tmp_path,
        {"gemini_key": "KEEP-ME-0123456789", "temperature": 0.4},
        environ={},
    )
    config_before = (tmp_path / "config.json").read_bytes()
    secrets_before = (tmp_path / "secrets.json").read_bytes()

    with pytest.raises(config_store.ConfigValidationError) as excinfo:
        config_store.update_config(tmp_path, {"temperature": "not-a-number"}, environ={})
    assert "core.temperature" in str(excinfo.value)

    # Secret values cannot be smuggled through the non-secret update API.
    with pytest.raises(config_store.ConfigValidationError):
        config_store.update_config(tmp_path, {"gemini_key": "nope"}, environ={})

    # Unknown flat names are rejected rather than silently dropped.
    with pytest.raises(config_store.ConfigValidationError) as excinfo:
        config_store.update_config(tmp_path, {"no_such_setting": 1}, environ={})
    assert "no_such_setting" in str(excinfo.value)

    assert (tmp_path / "config.json").read_bytes() == config_before
    assert (tmp_path / "secrets.json").read_bytes() == secrets_before


def test_atomic_write_rolls_back_when_replace_fails(tmp_path, monkeypatch):
    import config_store

    config_store.write_from_flat(
        tmp_path,
        {"gemini_key": "OLD-SECRET-0123456789", "temperature": 0.4},
        environ={},
    )
    config_before = (tmp_path / "config.json").read_bytes()
    secrets_before = (tmp_path / "secrets.json").read_bytes()

    real_replace = config_store.os.replace
    calls = {"count": 0}

    def flaky_replace(source, destination):
        calls["count"] += 1
        if calls["count"] == 2:
            raise OSError("simulated disk failure")
        return real_replace(source, destination)

    monkeypatch.setattr(config_store.os, "replace", flaky_replace)

    with pytest.raises(OSError):
        config_store.write_secret(
            tmp_path, "gemini_key", "NEW-SECRET-0123456789", environ={}
        )

    assert calls["count"] == 2
    assert (tmp_path / "config.json").read_bytes() == config_before
    assert (tmp_path / "secrets.json").read_bytes() == secrets_before
    assert not list(tmp_path.glob("*.tmp"))


def test_lock_timeout_raises_and_leaves_files_alone(tmp_path):
    import config_store

    config_store.write_from_flat(
        tmp_path, {"gemini_key": "KEEP-SECRET-0123456789"}, environ={}
    )
    before = {
        name: (tmp_path / name).read_bytes()
        for name in ("config.json", "secrets.json")
    }

    with config_store.locked(tmp_path, timeout=1):
        with pytest.raises(config_store.ConfigLockTimeout):
            config_store.write_secret(
                tmp_path, "gemini_key", "SHOULD-NOT-WRITE", environ={}, timeout=0.05
            )

    for name, payload in before.items():
        assert (tmp_path / name).read_bytes() == payload


def test_concurrent_secret_writes_are_serialized_without_loss(tmp_path):
    import config_store

    errors = []

    def worker(index: int) -> None:
        try:
            config_store.write_secret(
                tmp_path,
                f"integrations.qq.app_ids.actor{index}.app_secret",
                f"secret-{index}",
                environ={},
                timeout=10,
            )
        except Exception as exc:  # pragma: no cover - asserted below
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(index,)) for index in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=20)

    assert errors == []
    state = config_store.load_state(tmp_path, environ={})
    for index in range(8):
        assert (
            state.get_secret(
                f"integrations.qq.app_ids.actor{index}.app_secret", environ={}
            )
            == f"secret-{index}"
        )
    assert not list(tmp_path.glob("*.tmp"))


def test_env_allowlist_priority_and_no_write_back(tmp_path):
    import config_store

    environ = {
        "TAVILY_API_KEY": "ENV-TAVILY-0123456789",
        "HA_URL": "http://homeassistant.local:8123/",
        "HA_TOKEN": "ENV-HA-TOKEN-0123456789",
        "HA_DRY_RUN": "false",
        "CODEX_HOME": "/opt/codex",
        "OPENCLAW_HOME": "/opt/openclaw",
        "VERTEX_CREDENTIALS_PATH": "/opt/vertex.json",
    }
    state = config_store.write_from_flat(
        tmp_path,
        {
            "tavily_api_key": "FILE-TAVILY-0123456789",
            "gemini_key": "FILE-GEMINI-0123456789",
        },
        environ=environ,
    )

    # env > secrets.json
    assert state.get_secret("tavily_api_key", environ=environ) == "ENV-TAVILY-0123456789"
    assert state.get_secret("gemini_key", environ=environ) == "FILE-GEMINI-0123456789"
    assert (
        state.get_secret("integrations.home_assistant.token", environ=environ)
        == "ENV-HA-TOKEN-0123456789"
    )

    sources = state.secret_sources(environ=environ)
    assert sources["tavily_api_key"] == "env"
    assert sources["gemini_key"] == "file"
    assert sources["asr_api_key"] == "none"

    # Config env overlays the effective view only.
    effective = state.effective_config(environ=environ)
    assert effective["integrations"]["home_assistant"]["url"] == (
        "http://homeassistant.local:8123"
    )
    assert effective["integrations"]["home_assistant"]["dry_run"] is False
    assert effective["integrations"]["codex"]["home"] == "/opt/codex"
    assert effective["integrations"]["wechat"]["openclaw_home"] == "/opt/openclaw"
    assert effective["models"]["vertex_credentials_path"] == "/opt/vertex.json"

    # Env values are never written back to either file.
    disk_text = (tmp_path / "config.json").read_text(encoding="utf-8")
    disk_text += (tmp_path / "secrets.json").read_text(encoding="utf-8")
    for raw in environ.values():
        assert raw not in disk_text

    # Loading with env after an unrelated write still does not persist it.
    config_store.write_from_flat(tmp_path, {"temperature": 0.4}, environ=environ)
    assert "/opt/codex" not in (tmp_path / "config.json").read_text(encoding="utf-8")


def test_repr_never_contains_secret_values(tmp_path):
    import config_store

    state = config_store.write_from_flat(
        tmp_path, {"gemini_key": "REPR-SECRET-0123456789"}, environ={}
    )

    rendered = repr(state)
    assert "REPR-SECRET-0123456789" not in rendered
    assert "secrets=<1 configured>" in rendered


@pytest.mark.skipif(os.name == "nt", reason="POSIX file mode semantics")
def test_secrets_file_is_private_on_posix(tmp_path):
    import config_store

    config_store.write_from_flat(
        tmp_path, {"gemini_key": "POSIX-SECRET-0123456789"}, environ={}
    )
    mode = stat.S_IMODE((tmp_path / "secrets.json").stat().st_mode)
    assert mode == 0o600


def test_dotted_known_secret_updates_are_persisted_by_apply_settings(tmp_path):
    import config_store

    state = config_store.apply_settings(
        tmp_path,
        {
            "integrations.home_assistant.token": "HA-TOKEN-0123456789",
            "integrations.mcp.servers.ai.headers.Authorization": "MCP-AUTH-0123456789",
        },
        environ={},
    )

    assert (
        state.get_secret("integrations.home_assistant.token", environ={})
        == "HA-TOKEN-0123456789"
    )
    assert (
        state.get_secret(
            "integrations.mcp.servers.ai.headers.Authorization", environ={}
        )
        == "MCP-AUTH-0123456789"
    )
    raw = _read_json(tmp_path / "secrets.json")["secrets"]
    assert raw["integrations.home_assistant.token"] == "HA-TOKEN-0123456789"
    assert (
        raw["integrations.mcp.servers.ai.headers.Authorization"]
        == "MCP-AUTH-0123456789"
    )
    # Dotted secret names never leak into config.json.
    config_text = (tmp_path / "config.json").read_text(encoding="utf-8")
    assert "HA-TOKEN-0123456789" not in config_text
    assert "MCP-AUTH-0123456789" not in config_text

    state = config_store.apply_settings(
        tmp_path,
        {},
        clear_secrets=["integrations.home_assistant.token"],
        environ={},
    )
    assert state.get_secret("integrations.home_assistant.token", environ={}) == ""
    assert "integrations.home_assistant.token" not in _read_json(
        tmp_path / "secrets.json"
    )["secrets"]
    # The unrelated dotted secret is preserved by the clear.
    assert (
        state.get_secret(
            "integrations.mcp.servers.ai.headers.Authorization", environ={}
        )
        == "MCP-AUTH-0123456789"
    )


def test_orphaned_route_and_preset_secrets_are_dropped_and_named(tmp_path, caplog):
    import config_store

    route = {
        "id": "route-old",
        "name": "Old",
        "base_url": "https://route.invalid/v1",
        "api_key": "ROUTE-OLD-SECRET-0123456789",
        "models": [{"key": "Old Model", "model": "old-model"}],
    }
    preset = {
        "id": "preset-old",
        "name": "Old",
        "base_url": "https://preset.invalid/v1",
        "api_key": "PRESET-OLD-SECRET-0123456789",
        "model": "old-image",
    }
    config_store.apply_settings(
        tmp_path,
        {
            "custom_model_routes": [route],
            "image_gen_api_presets": [preset],
            "image_gen_active_preset_id": "preset-old",
        },
        environ={},
    )

    with caplog.at_level("INFO", logger="config_store"):
        state = config_store.apply_settings(
            tmp_path,
            {
                "custom_model_routes": [],
                "image_gen_api_presets": [],
                "image_gen_active_preset_id": "",
            },
            environ={},
        )

    secrets = _read_json(tmp_path / "secrets.json")["secrets"]
    assert "custom_model_routes.route-old.api_key" not in secrets
    assert "image_gen_api_presets.preset-old.api_key" not in secrets
    assert state.get_secret("custom_model_routes.route-old.api_key", environ={}) == ""
    log_text = caplog.text
    assert "custom_model_routes.route-old.api_key" in log_text
    assert "image_gen_api_presets.preset-old.api_key" in log_text
    assert "ROUTE-OLD-SECRET-0123456789" not in log_text
    assert "PRESET-OLD-SECRET-0123456789" not in log_text


def test_renamed_route_moves_the_secret_to_the_new_id(tmp_path):
    import config_store

    def route(route_id: str, key: str) -> dict:
        return {
            "id": route_id,
            "name": route_id,
            "base_url": "https://route.invalid/v1",
            "api_key": key,
            "models": [{"key": f"{route_id}-model", "model": f"{route_id}-model"}],
        }

    config_store.apply_settings(
        tmp_path, {"custom_model_routes": [route("old-id", "OLD-KEY-0123456789")]}, environ={}
    )
    state = config_store.apply_settings(
        tmp_path, {"custom_model_routes": [route("new-id", "NEW-KEY-0123456789")]}, environ={}
    )

    secrets = _read_json(tmp_path / "secrets.json")["secrets"]
    assert "custom_model_routes.old-id.api_key" not in secrets
    assert secrets["custom_model_routes.new-id.api_key"] == "NEW-KEY-0123456789"
    assert state.get_secret("custom_model_routes.old-id.api_key", environ={}) == ""


def test_secret_permission_helper_is_best_effort_and_never_blocks_saves(tmp_path, monkeypatch):
    import config_store

    state = config_store.write_secret(
        tmp_path, "gemini_key", "ACL-SECRET-0123456789", environ={}
    )
    assert state.get_secret("gemini_key", environ={}) == "ACL-SECRET-0123456789"
    assert (tmp_path / "secrets.json").exists()

    if os.name == "nt":
        def explode(_path):
            raise OSError("ACL helper unavailable")

        monkeypatch.setattr(config_store, "_apply_windows_acl", explode, raising=False)
    else:
        def explode(_path):
            raise OSError("chmod unavailable")

        monkeypatch.setattr(config_store.os, "chmod", explode)

    # Best effort: a failing ACL/chmod must not raise out of the helper.
    config_store._restrict_secret_permissions(tmp_path / "secrets.json")


def test_clear_secret_removes_file_value_but_env_still_wins(tmp_path):
    import config_store

    config_store.write_from_flat(
        tmp_path, {"tavily_api_key": "FILE-TAVILY-0123456789"}, environ={}
    )
    state = config_store.clear_secret(tmp_path, "tavily_api_key", environ={})
    assert state.get_secret("tavily_api_key", environ={}) == ""
    assert "tavily_api_key" not in _read_json(tmp_path / "secrets.json")["secrets"]

    state = config_store.clear_secret(
        tmp_path, "tavily_api_key", environ={"TAVILY_API_KEY": "ENV-TAVILY-XYZ"}
    )
    assert state.get_secret("tavily_api_key", environ={"TAVILY_API_KEY": "ENV-TAVILY-XYZ"}) == "ENV-TAVILY-XYZ"
    assert state.secret_sources(environ={"TAVILY_API_KEY": "ENV-TAVILY-XYZ"})[
        "tavily_api_key"
    ] == "env"

    with pytest.raises(config_store.ConfigValidationError) as excinfo:
        config_store.clear_secret(tmp_path, "nope_not_a_secret", environ={})
    assert "nope_not_a_secret" in str(excinfo.value)


def test_legacy_fallback_is_explicit_and_new_files_take_priority(tmp_path):
    import config_store

    legacy_path = tmp_path / "settings.json"
    _write_json(
        legacy_path,
        {"gemini_key": "LEGACY-GEMINI-0123456789", "temperature": 0.3},
    )
    # Runtime loads pass no legacy path and must not read settings.json.
    runtime_state = config_store.load_state(tmp_path, environ={})
    assert runtime_state.legacy is False
    assert runtime_state.to_flat_settings() == {}
    assert runtime_state.get_secret("gemini_key", environ={}) == ""

    # The one-time import/tests opt in explicitly.
    state = config_store.load_state(
        tmp_path, environ={}, legacy_settings_path=legacy_path
    )
    assert state.legacy is True
    assert state.get_secret("gemini_key", environ={}) == "LEGACY-GEMINI-0123456789"
    assert state.to_flat_settings() == {
        "gemini_key": "LEGACY-GEMINI-0123456789",
        "temperature": 0.3,
    }
    assert state.config["core"]["temperature"] == 0.3

    # Once a new file exists the legacy file is ignored completely.
    config_store.write_from_flat(
        tmp_path, {"gemini_key": "FILE-GEMINI-0123456789"}, environ={}
    )
    _write_json(
        tmp_path / "settings.json",
        {"gemini_key": "STALE-LEGACY-0123456789", "temperature": 0.9},
    )
    state = config_store.load_state(tmp_path, environ={})
    assert state.legacy is False
    assert state.get_secret("gemini_key", environ={}) == "FILE-GEMINI-0123456789"
    assert state.to_flat_settings().get("temperature") is None

    # A config.json alone also means the legacy file is no longer read.
    other = tmp_path / "other"
    other.mkdir()
    _write_json(other / "settings.json", {"gemini_key": "LEGACY-ONLY-0123456789"})
    _write_json(other / "config.json", {"schema_version": 1})
    state = config_store.load_state(other, environ={})
    assert state.get_secret("gemini_key", environ={}) == ""


def test_every_app_flat_setting_is_mapped():
    import config_store

    app_keys = {
        "activity_tracking_enabled",
        "ai_prompt_capabilities",
        "ankni_custom_phases",
        "asr_api_key",
        "asr_base_url",
        "asr_model",
        "asr_provider",
        "custom_model_routes",
        "edge_tts_favorites",
        "elevenlabs_aion_voice_id",
        "elevenlabs_connor_voice_id",
        "elevenlabs_tts_key",
        "elevenlabs_tts_model",
        "embedding_api_key",
        "embedding_base_url",
        "embedding_model",
        "flowai_image_model",
        "gemini_free_key",
        "gemini_key",
        "health_share_enabled",
        "home_layout",
        "idle_autonomy_actions",
        "idle_autonomy_enabled",
        "idle_autonomy_interval_max_minutes",
        "idle_autonomy_interval_min_minutes",
        "idle_autonomy_interval_minutes",
        "image_gen_active_preset_id",
        "image_gen_api_presets",
        "image_gen_enabled",
        "image_gen_provider",
        "kitchen_enabled",
        "luckin_default_latitude",
        "luckin_default_longitude",
        "luckin_default_shop_keyword",
        "luckin_mcp_enabled",
        "luckin_mcp_token",
        "main_memory_model",
        "memory_extraction_enabled",
        "memory_model",
        "memory_recall_backend",
        "minimax_aion_voice_id",
        "minimax_connor_voice_id",
        "minimax_tts_key",
        "minimax_tts_model",
        "model",
        "mood_status_default_hours",
        "netease_music_u",
        "openrouter_key",
        "pet_enabled",
        "proactive_companionship_aion_enabled",
        "proactive_companionship_connor_enabled",
        "sentinel_api_key",
        "sentinel_base_url",
        "sentinel_model",
        "sentinel_route",
        "siliconflow_key",
        "song_gen_enabled",
        "tavily_api_key",
        "temperature",
        "toy_profile",
        "video_call_enabled",
        "web_search_enabled",
        "wechat_bridge_context_stale_seconds",
        "wechat_bridge_enabled",
        "wechat_bridge_inbound_token",
        "wechat_bridge_openclaw_enabled",
        "wechat_bridge_openclaw_home",
        "wechat_bridge_transport",
        "wechat_bridge_webhook_enabled",
        "wechat_bridge_webhook_token",
        "wechat_bridge_webhook_url",
    }
    covered = set(config_store.SUPPORTED_CONFIG_KEYS) | set(
        config_store.SUPPORTED_SECRET_NAMES
    )
    assert app_keys <= covered


def test_unknown_legacy_keys_survive_the_shadow_write(tmp_path):
    import config_store

    legacy_path = tmp_path / "settings.json"
    config_store.write_from_flat(
        tmp_path,
        {"unrelated_setting": "keep-me", "temperature": 0.4},
        environ={},
        legacy_settings_path=legacy_path,
    )

    state = config_store.load_state(
        tmp_path, environ={}, legacy_settings_path=legacy_path
    )
    flat = state.to_flat_settings()

    assert flat["unrelated_setting"] == "keep-me"
    assert flat["temperature"] == 0.4
    # Unknown keys are not smuggled into the validated config file.
    assert "unrelated_setting" not in (tmp_path / "config.json").read_text(
        encoding="utf-8"
    )


def test_explicit_update_config_preserves_secrets_and_persists(tmp_path):
    import config_store

    config_store.write_secret(
        tmp_path, "gemini_key", "PRESERVED-0123456789", environ={}
    )
    state = config_store.update_config(
        tmp_path,
        {"temperature": 0.7, "sentinel_base_url": "https://s.invalid/v1"},
        environ={},
    )

    config_raw = _read_json(tmp_path / "config.json")
    assert config_raw["core"]["temperature"] == 0.7
    assert config_raw["models"]["sentinel"]["base_url"] == "https://s.invalid/v1"
    assert state.get_secret("gemini_key", environ={}) == "PRESERVED-0123456789"
    assert "gemini_key" not in json.dumps(config_raw, ensure_ascii=False)

    state = config_store.write_secret(
        tmp_path, "siliconflow_key", "EXPLICIT-0123456789", environ={}
    )
    assert state.get_secret("siliconflow_key", environ={}) == "EXPLICIT-0123456789"
    assert state.get_secret("gemini_key", environ={}) == "PRESERVED-0123456789"


def test_cross_domain_rules_still_reject_inconsistent_updates(tmp_path):
    import config_store

    # ASR needs all three of address/key/model once any of them is set.
    with pytest.raises(config_store.ConfigValidationError) as excinfo:
        config_store.update_config(tmp_path, {"asr_base_url": "https://asr.invalid"}, environ={})
    assert "integrations.asr" in str(excinfo.value)

    # An active image preset must exist.
    with pytest.raises(config_store.ConfigValidationError) as excinfo:
        config_store.update_config(
            tmp_path, {"image_gen_active_preset_id": "missing"}, environ={}
        )
    assert "image_active_preset_id" in str(excinfo.value)

    # A custom route needs at least one model.
    with pytest.raises(config_store.ConfigValidationError) as excinfo:
        config_store.update_config(
            tmp_path,
            {
                "custom_model_routes": [
                    {
                        "id": "empty",
                        "name": "Empty",
                        "base_url": "https://route.invalid/v1",
                        "models": [],
                    }
                ]
            },
            environ={},
        )
    assert "custom_routes.empty.models" in str(excinfo.value)


def test_config_file_stores_overrides_only_and_secrets_file_has_no_config(tmp_path):
    import config_store

    config_store.write_from_flat(
        tmp_path,
        {"gemini_key": "ONLY-SECRET-0123456789"},
        environ={},
    )

    config_raw = _read_json(tmp_path / "config.json")
    secrets_raw = _read_json(tmp_path / "secrets.json")

    # Defaults live in code: no core/integrations/models materialised.
    assert config_raw == {"schema_version": 1}
    assert secrets_raw["secrets"] == {"gemini_key": "ONLY-SECRET-0123456789"}
    assert "temperature" not in json.dumps(secrets_raw, ensure_ascii=False)


def test_shadow_write_preserves_store_only_nested_secrets(tmp_path):
    import config_store

    legacy_path = tmp_path / "settings.json"
    seeded = {
        "integrations.home_assistant.token": "HA-TOKEN-0123456789",
        "integrations.location.amap_key": "AMAP-KEY-0123456789",
        "integrations.xhs.cookie": "XHS-COOKIE-0123456789",
        "integrations.qq.app_secret": "QQ-SECRET-0123456789",
        "integrations.wechat.webhook_token": "WECHAT-WEBHOOK-0123456789",
        "integrations.mcp.servers.ai.headers.Authorization": "MCP-AUTH-0123456789",
    }
    for name, value in seeded.items():
        config_store.write_secret(tmp_path, name, value, environ={})
    config_store.write_secret(
        tmp_path, "siliconflow_key", "TOP-LEVEL-0123456789", environ={}
    )

    # A legacy-style shadow write with an unrelated flat dict must not erase
    # secrets that only the store knows about.
    state = config_store.write_from_flat(
        tmp_path,
        {"temperature": 0.4, "gemini_key": "NEW-GEMINI-0123456789"},
        environ={},
        legacy_settings_path=legacy_path,
    )

    for name, value in seeded.items():
        assert state.get_secret(name, environ={}) == value
    # Flat top-level secrets still overwrite, and omitted top-level secrets are
    # left untouched rather than silently dropped.
    assert state.get_secret("gemini_key", environ={}) == "NEW-GEMINI-0123456789"
    assert state.get_secret("siliconflow_key", environ={}) == "TOP-LEVEL-0123456789"

    # Explicit clear through the flat dict still clears.
    state = config_store.write_from_flat(
        tmp_path,
        {"gemini_key": ""},
        environ={},
        legacy_settings_path=legacy_path,
    )
    assert state.get_secret("gemini_key", environ={}) == ""
    assert state.get_secret("siliconflow_key", environ={}) == "TOP-LEVEL-0123456789"
    for name, value in seeded.items():
        assert state.get_secret(name, environ={}) == value
