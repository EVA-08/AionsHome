"""One-time legacy import seam tests (#39).

Everything runs against an explicit ``tmp_path`` data root. No network, no
subprocess, no live data directory.
"""

from __future__ import annotations

import importlib.util
import json
import sqlite3
from pathlib import Path

import pytest

import config_store
import legacy_settings_import


def _write_json(path: Path, payload) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")


def _read_json(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


def _snapshot(root: Path) -> dict[str, bytes]:
    return {
        path.relative_to(root).as_posix(): path.read_bytes()
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }


def _plan_json(plan) -> str:
    return json.dumps(plan, ensure_ascii=False, default=str)


@pytest.fixture(autouse=True)
def _isolate_openclaw_home(monkeypatch, tmp_path):
    """Never let the import tests read the developer's real ~/.openclaw."""
    monkeypatch.setenv("OPENCLAW_HOME", str(tmp_path / "missing-openclaw"))


# ── dry-run / settings.json split ────────────────────────────────────────────
def test_dry_run_builds_plan_without_creating_or_modifying_files(tmp_path):
    _write_json(
        tmp_path / "settings.json",
        {"gemini_key": "GEMINI-SECRET-0123456789", "temperature": 0.5},
    )
    before = _snapshot(tmp_path)

    plan = legacy_settings_import.build_plan(tmp_path)

    assert plan["sources"] == ["settings.json"]
    assert _snapshot(tmp_path) == before
    assert not (tmp_path / "config.json").exists()
    assert not (tmp_path / "secrets.json").exists()


def test_settings_split_into_config_and_secrets(tmp_path):
    _write_json(
        tmp_path / "settings.json",
        {
            "gemini_key": "GEMINI-SECRET-0123456789",
            "temperature": 0.5,
            "video_call_enabled": False,
            "ai_prompt_capabilities": {"pat": True},
            "sentinel_base_url": "https://sentinel.invalid/v1",
        },
    )

    plan = legacy_settings_import.build_plan(tmp_path)

    assert plan["config"]["core"]["temperature"] == 0.5
    assert plan["config"]["core"]["video_call_enabled"] is False
    assert plan["config"]["core"]["capabilities"] == {"pat": True}
    assert plan["config"]["models"]["sentinel"]["base_url"] == "https://sentinel.invalid/v1"
    assert plan["secrets"]["gemini_key"] == "GEMINI-SECRET-0123456789"
    assert "gemini_key" not in _plan_json(plan["config"])
    assert "temperature" not in _plan_json(plan["secrets"])
    assert plan["unmapped"] == []
    assert plan["conflicts"] == []


def test_wechat_runtime_state_is_reported_and_split_switches_are_derived(tmp_path):
    runtime_keys = {
        "wechat_last_route": {"source_type": "aion_private", "source_id": "conv-1"},
        "wechat_bridge_bindings": {"aion_private:conv-1": {"source_id": "conv-1"}},
        "wechat_bridge_pending_bindings": {"ABC": {"code": "ABC"}},
        "wechat_bridge_pending_images": {"bot:peer": {"images": []}},
        "wechat_bridge_last_send": {"ok": True},
        "wechat_mode_sessions": {"[]": {"enabled": True}},
    }
    _write_json(
        tmp_path / "settings.json",
        {
            "wechat_bridge_enabled": True,
            "wechat_bridge_transport": "openclaw",
            "wechat_bridge_openclaw_home": "C:/openclaw",
            **runtime_keys,
        },
    )

    plan = legacy_settings_import.build_plan(tmp_path)
    wechat = plan["config"]["integrations"]["wechat"]

    assert wechat["enabled"] is True
    assert wechat["transport"] == "openclaw"
    assert wechat["openclaw_enabled"] is True
    assert wechat["webhook_enabled"] is False
    for key in runtime_keys:
        assert {
            "source": "settings.json",
            "key": key,
            "reason": "runtime_state",
        } in plan["unmapped"]
    config_text = _plan_json(plan["config"])
    for key in runtime_keys:
        assert key not in config_text


def test_legacy_image_triple_becomes_default_preset(tmp_path):
    _write_json(
        tmp_path / "settings.json",
        {
            "image_gen_base_url": "https://img.invalid/v1",
            "image_gen_model": "img-model",
            "image_gen_api_key": "IMG-SECRET-0123456789",
            "image_gen_provider": "existing",
        },
    )

    plan = legacy_settings_import.build_plan(tmp_path)

    assert plan["config"]["models"]["image_presets"] == [
        {
            "id": "default",
            "name": "img-model",
            "base_url": "https://img.invalid/v1",
            "model": "img-model",
        }
    ]
    assert plan["config"]["models"]["image_active_preset_id"] == "default"
    assert (
        plan["secrets"]["image_gen_api_presets.default.api_key"]
        == "IMG-SECRET-0123456789"
    )
    # The legacy triple is collapsed, not double-written.
    assert "image_base_url" not in plan["config"]["models"]
    assert "image_model" not in plan["config"]["models"]
    assert "image_gen_api_key" not in plan["secrets"]
    assert "IMG-SECRET-0123456789" not in _plan_json(plan["config"])


def test_existing_image_preset_is_not_replaced_by_legacy_triple(tmp_path):
    _write_json(
        tmp_path / "settings.json",
        {
            "image_gen_api_presets": [
                {
                    "id": "p1",
                    "name": "Preset",
                    "base_url": "https://preset.invalid/v1",
                    "model": "preset-model",
                    "api_key": "PRESET-SECRET-0123456789",
                }
            ],
            "image_gen_active_preset_id": "p1",
            "image_gen_base_url": "https://legacy.invalid/v1",
            "image_gen_model": "legacy-model",
            "image_gen_api_key": "LEGACY-SECRET-0123456789",
        },
    )

    plan = legacy_settings_import.build_plan(tmp_path)

    assert plan["config"]["models"]["image_presets"][0]["id"] == "p1"
    assert plan["config"]["models"]["image_active_preset_id"] == "p1"
    assert plan["secrets"]["image_gen_api_presets.p1.api_key"] == "PRESET-SECRET-0123456789"
    # No synthesized "default" preset.
    assert [p["id"] for p in plan["config"]["models"]["image_presets"]] == ["p1"]
    # Leftover legacy fields are reported instead of written.
    unmapped_keys = {
        item["key"] for item in plan["unmapped"]
        if item["source"] == "settings.json"
    }
    assert {
        "image_gen_base_url",
        "image_gen_model",
        "image_gen_api_key",
    } <= unmapped_keys
    assert "LEGACY-SECRET-0123456789" not in _plan_json(plan["secrets"])
    assert "image_base_url" not in plan["config"]["models"]
    assert "image_model" not in plan["config"]["models"]


# ── location ─────────────────────────────────────────────────────────────────
def test_location_mapping_splits_key_and_configuration(tmp_path):
    _write_json(
        tmp_path / "location_config.json",
        {
            "amap_key": "AMAP-SECRET-0123456789",
            "home_lng": 120.1,
            "home_lat": 30.2,
            "home_threshold": 500,
            "heartbeat_outdoor_min": 10,
            "heartbeat_home_min": 15,
            "poi_types": {"餐饮美食": "050000"},
            "poi_radius": 2000,
            "movement_threshold": 300,
            "enabled": True,
            "quiet_hours_enabled": True,
            "quiet_hours_start": "23:00",
            "quiet_hours_end": "07:00",
            "mystery_knob": "unused",
        },
    )

    plan = legacy_settings_import.build_plan(tmp_path)
    location = plan["config"]["integrations"]["location"]

    assert location == {
        "enabled": True,
        "home": {"lng": 120.1, "lat": 30.2},
        "thresholds": {
            "home_threshold": 500,
            "movement_threshold": 300,
            "heartbeat_outdoor_min": 10,
            "heartbeat_home_min": 15,
        },
        "poi": {"types": {"餐饮美食": "050000"}, "radius": 2000},
        "quiet_hours": {"enabled": True, "start": "23:00", "end": "07:00"},
    }
    assert plan["secrets"]["integrations.location.amap_key"] == "AMAP-SECRET-0123456789"
    assert {"source": "location_config.json", "key": "mystery_knob"} in plan["unmapped"]
    assert "AMAP-SECRET-0123456789" not in _plan_json(plan["config"])


# ── xhs ──────────────────────────────────────────────────────────────────────
def test_xhs_mapping_splits_cookie_and_cadence(tmp_path):
    _write_json(
        tmp_path / "xhs_lite_config.json",
        {
            "enabled": True,
            "auto_enabled": True,
            "allow_write_comments": False,
            "cookie": "XHS-COOKIE-0123456789",
            "min_auto_roam_interval_minutes": 45,
            "max_auto_roams_per_day": 5,
            "read_delay_min_seconds": 3.0,
            "browser_no_proxy": False,
            "target_user_id": "user-1",
            "target_nickname": "nick",
            "target_profile_url": "https://xhs.invalid/user-1",
            "target_xsec_token": "XHS-XSEC-SECRET-0123456789",
            "logged_in_user_id": "me",
            "actors": {"aion": {"enabled": False}},
        },
    )

    plan = legacy_settings_import.build_plan(tmp_path)
    xhs = plan["config"]["integrations"]["xhs"]

    assert xhs["enabled"] is True
    assert xhs["auto_enabled"] is True
    assert xhs["allow_write_comments"] is False
    assert xhs["min_auto_roam_interval_minutes"] == 45
    assert xhs["max_auto_roams_per_day"] == 5
    assert xhs["read_delay_min_seconds"] == 3.0
    assert xhs["no_proxy"] is False
    assert xhs["actors"] == {"aion": {"enabled": False}}
    assert xhs["targets"] == [
        {
            "user_id": "user-1",
            "nickname": "nick",
            "profile_url": "https://xhs.invalid/user-1",
        }
    ]
    assert plan["secrets"]["integrations.xhs.cookie"] == "XHS-COOKIE-0123456789"
    assert (
        plan["secrets"]["integrations.xhs.target_xsec_token"]
        == "XHS-XSEC-SECRET-0123456789"
    )
    unmapped_keys = {item["key"] for item in plan["unmapped"]}
    # Only runtime account state remains outside config/secrets.
    assert {"logged_in_user_id"} <= unmapped_keys
    assert "target_xsec_token" not in unmapped_keys
    assert "XHS-XSEC-SECRET-0123456789" not in _plan_json(plan["unmapped"])
    assert "XHS-XSEC-SECRET-0123456789" not in _plan_json(plan["config"])
    assert "XHS-XSEC-SECRET-0123456789" not in _plan_json(xhs)


# ── home assistant ───────────────────────────────────────────────────────────
def test_home_assistant_mapping_and_events_switch(tmp_path):
    _write_json(
        tmp_path / "home_assistant_mcp.json",
        {
            "ha_url": "http://homeassistant.invalid:8123/",
            "ha_token": "HA-TOKEN-0123456789",
            "dry_run": False,
            "allowed_domains": "light, switch",
            "mystery": 1,
        },
    )
    _write_json(
        tmp_path / "home_assistant_events.json",
        {"enabled": True, "entities": [{"entity_id": "sensor.temp"}], "cooldown_seconds": 60},
    )

    plan = legacy_settings_import.build_plan(tmp_path)
    ha = plan["config"]["integrations"]["home_assistant"]

    assert ha["url"] == "http://homeassistant.invalid:8123"
    assert ha["dry_run"] is False
    assert ha["allowed_domains"] == ["light", "switch"]
    assert ha["events_enabled"] is True
    # Domain data (entities/cooldown) stays in its own file.
    assert "entities" not in _plan_json(plan["config"])
    assert plan["secrets"]["integrations.home_assistant.token"] == "HA-TOKEN-0123456789"
    assert {"source": "home_assistant_mcp.json", "key": "mystery"} in plan["unmapped"]


# ── MCP servers ──────────────────────────────────────────────────────────────
def test_mcp_server_list_splits_auth_headers_into_secrets(tmp_path):
    _write_json(
        tmp_path / "mcp_servers.json",
        {
            "servers": [
                {
                    "name": "AI town",
                    "type": "http",
                    "url": "https://mcp.invalid/chatroom",
                    "enabled": True,
                    "headers": {
                        "Authorization": "Bearer MCP-SECRET-0123456789",
                        "X-Trace-Id": "trace-1",
                    },
                }
            ]
        },
    )

    plan = legacy_settings_import.build_plan(tmp_path)
    servers = plan["config"]["integrations"]["mcp"]["servers"]

    assert servers == [
        {
            "id": "AI_town",
            "name": "AI town",
            "type": "http",
            "url": "https://mcp.invalid/chatroom",
            "enabled": True,
            "headers": {"X-Trace-Id": "trace-1"},
        }
    ]
    assert (
        plan["secrets"]["integrations.mcp.servers.AI_town.headers.Authorization"]
        == "Bearer MCP-SECRET-0123456789"
    )
    assert "MCP-SECRET-0123456789" not in _plan_json(plan["config"])


# ── QQ ───────────────────────────────────────────────────────────────────────
def test_qq_credentials_map_ids_to_config_and_secret_to_secrets(tmp_path):
    _write_json(
        tmp_path / "qq_social" / "credentials.json",
        {
            "aion": {"app_id": "10001", "secret": "QQ-AION-SECRET-0123456789"},
            "connor": {"app_id": "10002", "secret": "QQ-CONNOR-SECRET-0123456789"},
        },
    )

    plan = legacy_settings_import.build_plan(tmp_path)

    assert plan["config"]["integrations"]["qq"]["app_ids"] == {
        "aion": "10001",
        "connor": "10002",
    }
    # Every actor keeps its own secret; no lossy conflict.
    assert (
        plan["secrets"]["integrations.qq.app_ids.aion.app_secret"]
        == "QQ-AION-SECRET-0123456789"
    )
    assert (
        plan["secrets"]["integrations.qq.app_ids.connor.app_secret"]
        == "QQ-CONNOR-SECRET-0123456789"
    )
    assert plan["conflicts"] == []
    assert "QQ-AION-SECRET-0123456789" not in _plan_json(plan["config"])
    assert "QQ-CONNOR-SECRET-0123456789" not in _plan_json(plan["config"])
    assert "QQ-AION-SECRET-0123456789" not in _plan_json(plan["unmapped"])
    assert "QQ-CONNOR-SECRET-0123456789" not in _plan_json(plan["unmapped"])


def test_each_qq_actor_secret_round_trips_through_the_store(tmp_path):
    _write_json(
        tmp_path / "qq_social" / "credentials.json",
        {
            "aion": {"app_id": "10001", "secret": "QQ-AION-SECRET-0123456789"},
            "connor": {"app_id": "10002", "secret": "QQ-CONNOR-SECRET-0123456789"},
        },
    )

    plan = legacy_settings_import.build_plan(tmp_path)
    legacy_settings_import.apply_plan(plan, tmp_path)

    state = config_store.load_state(tmp_path)
    assert state.get_secret("integrations.qq.app_ids.aion.app_secret") == (
        "QQ-AION-SECRET-0123456789"
    )
    assert state.get_secret("integrations.qq.app_ids.connor.app_secret") == (
        "QQ-CONNOR-SECRET-0123456789"
    )
    assert state.config["integrations"]["qq"]["app_ids"] == {
        "aion": "10001",
        "connor": "10002",
    }


# ── OpenClaw ─────────────────────────────────────────────────────────────────
def test_openclaw_records_home_and_account_ids_but_never_tokens(tmp_path):
    home = tmp_path / "openclaw"
    accounts = home / "openclaw-weixin" / "accounts"
    _write_json(
        accounts / "acct-1.json",
        {"accountId": "acct-1", "token": "OPENCLAW-TOKEN-0123456789"},
    )
    _write_json(accounts / "accounts.json", {"ignored": True})
    _write_json(
        accounts / "acct-1.context-tokens.json",
        {"user": "OPENCLAW-CONTEXT-TOKEN-0123456789"},
    )
    data_dir = tmp_path / "data"

    plan = legacy_settings_import.build_plan(data_dir, openclaw_home=home)
    wechat = plan["config"]["integrations"]["wechat"]

    assert wechat["openclaw_home"] == str(home)
    assert wechat["openclaw_account_ids"] == ["acct-1"]
    rendered = _plan_json(plan)
    assert "OPENCLAW-TOKEN-0123456789" not in rendered
    assert "OPENCLAW-CONTEXT-TOKEN-0123456789" not in rendered
    assert plan["sources"] == ["openclaw"]


# ── misc domain knobs ────────────────────────────────────────────────────────
def test_explicit_info_integration_switches_are_preserved(tmp_path):
    _write_json(
        tmp_path / "settings.json",
        {
            "luckin_mcp_enabled": True,
            "luckin_mcp_token": "LUCKIN-TOKEN-0123456789",
            "luckin_default_longitude": "116.4",
            "luckin_default_latitude": "39.9",
        },
    )
    _write_json(
        tmp_path / "fund_config.json",
        {"enabled": True, "tendency": "稳健"},
    )
    conn = sqlite3.connect(tmp_path / "taobao.sqlite3")
    try:
        conn.execute(
            "CREATE TABLE settings (id INTEGER PRIMARY KEY, value TEXT NOT NULL)"
        )
        conn.execute(
            "INSERT INTO settings (id, value) VALUES (1, ?)",
            (json.dumps({"transport": "http", "url": "http://127.0.0.1:3654/mcp",
                         "autonomy_enabled": True}),),
        )
        conn.commit()
    finally:
        conn.close()

    plan = legacy_settings_import.build_plan(tmp_path)

    assert plan["config"]["integrations"]["luckin"]["enabled"] is True
    assert plan["secrets"]["luckin_mcp_token"] == "LUCKIN-TOKEN-0123456789"
    assert plan["config"]["integrations"]["fund"] == {
        "enabled": True,
        "tendency": "稳健",
    }
    assert plan["config"]["integrations"]["taobao"]["enabled"] is True


def test_provider_evidence_enables_the_matching_optional_integration(tmp_path):
    _write_json(
        tmp_path / "settings.json",
        {
            "elevenlabs_tts_key": "ELEVEN-SECRET-0123456789",
            "elevenlabs_aion_voice_id": "voice_A",
            "minimax_tts_key": "MINIMAX-SECRET-0123456789",
            "minimax_tts_model": "speech-2.6-turbo",
            "asr_provider": "dashscope",
            "asr_base_url": "wss://dashscope.invalid",
            "asr_model": "paraformer-realtime-v2",
            "asr_api_key": "DASHSCOPE-SECRET-0123456789",
            "image_gen_provider": "codex",
            "song_gen_enabled": True,
            "gemini_key": "GEMINI-SECRET-0123456789",
            "ai_prompt_capabilities": {"expressive_voice": True},
        },
    )

    plan = legacy_settings_import.build_plan(tmp_path)
    integrations = plan["config"]["integrations"]

    assert integrations["elevenlabs"]["enabled"] is True
    assert integrations["elevenlabs"]["expressive_voice_enabled"] is True
    assert integrations["minimax_tts"]["enabled"] is True
    assert integrations["dashscope_asr"]["enabled"] is True
    assert integrations["codex_image"]["enabled"] is True
    assert integrations["lyria_song"]["enabled"] is True
    assert "flowwall_image" not in integrations


def test_qq_credentials_enable_the_qq_integration(tmp_path):
    _write_json(
        tmp_path / "qq_social" / "credentials.json",
        {"aion": {"app_id": "10001", "secret": "QQ-SECRET-0123456789"}},
    )

    plan = legacy_settings_import.build_plan(tmp_path)

    assert plan["config"]["integrations"]["qq"]["enabled"] is True


def test_fund_and_taobao_connection_settings_are_migrated(tmp_path):
    _write_json(
        tmp_path / "fund_config.json",
        {"enabled": False, "tendency": "稳健", "unknown": 1},
    )
    conn = sqlite3.connect(tmp_path / "taobao.sqlite3")
    try:
        conn.execute(
            "CREATE TABLE settings (id INTEGER PRIMARY KEY, value TEXT NOT NULL)"
        )
        conn.execute(
            "INSERT INTO settings (id, value) VALUES (1, ?)",
            (
                json.dumps(
                    {
                        "transport": "http",
                        "url": "http://127.0.0.1:3654/mcp",
                        "autonomy_enabled": False,
                    }
                ),
            ),
        )
        conn.commit()
    finally:
        conn.close()

    plan = legacy_settings_import.build_plan(tmp_path)

    assert plan["config"]["integrations"]["fund"] == {
        "enabled": False,
        "tendency": "稳健",
    }
    assert plan["config"]["integrations"]["taobao"] == {
        "enabled": False,
        "transport": "http",
        "url": "http://127.0.0.1:3654/mcp",
    }
    assert {"source": "fund_config.json", "key": "unknown"} in plan["unmapped"]


# ── unmapped / conflicts ─────────────────────────────────────────────────────
def test_unknown_settings_and_openclaw_conflict_are_reported_without_values(tmp_path):
    _write_json(
        tmp_path / "settings.json",
        {
            "mystery_setting": "MYSTERY-VALUE-0123456789",
            "wechat_bridge_openclaw_home": "C:/settings-openclaw",
        },
    )
    home = tmp_path / "other-openclaw"
    (home / "openclaw-weixin" / "accounts").mkdir(parents=True)
    _write_json(
        home / "openclaw-weixin" / "accounts" / "acct-1.json",
        {"accountId": "acct-1", "token": "TOKEN"},
    )

    plan = legacy_settings_import.build_plan(tmp_path, openclaw_home=home)

    assert {"source": "settings.json", "key": "mystery_setting"} in plan["unmapped"]
    assert {
        "target": "config.integrations.wechat.openclaw_home",
        "sources": ["settings.json", "openclaw"],
    } in plan["conflicts"]
    # First source wins; the conflict is surfaced instead of silently replaced.
    assert (
        plan["config"]["integrations"]["wechat"]["openclaw_home"]
        == "C:/settings-openclaw"
    )
    rendered = _plan_json(plan["unmapped"]) + _plan_json(plan["conflicts"])
    assert "MYSTERY-VALUE-0123456789" not in rendered


# ── apply behaviour ──────────────────────────────────────────────────────────
def _seed_settings(tmp_path: Path) -> None:
    _write_json(
        tmp_path / "settings.json",
        {
            "gemini_key": "GEMINI-SECRET-0123456789",
            "temperature": 0.5,
            "image_gen_base_url": "https://img.invalid/v1",
            "image_gen_model": "img-model",
            "image_gen_api_key": "IMG-SECRET-0123456789",
        },
    )


def test_apply_writes_config_and_secrets_and_leaves_sources_alone(tmp_path):
    _seed_settings(tmp_path)
    before = _snapshot(tmp_path)
    plan = legacy_settings_import.build_plan(tmp_path)

    result = legacy_settings_import.apply_plan(
        plan, tmp_path, timestamp="20260101-000000-000000"
    )

    assert (tmp_path / "config.json").exists()
    assert (tmp_path / "secrets.json").exists()
    # The legacy source is never rewritten; no legacy shadow file is created.
    assert _snapshot(tmp_path)["settings.json"] == before["settings.json"]
    assert result["backups"] == []

    config_raw = _read_json(tmp_path / "config.json")
    secrets_raw = _read_json(tmp_path / "secrets.json")
    assert config_raw["schema_version"] == 1
    assert config_raw["core"]["temperature"] == 0.5
    assert config_raw["models"]["image_presets"][0]["id"] == "default"
    assert "GEMINI-SECRET-0123456789" not in json.dumps(config_raw)
    assert "IMG-SECRET-0123456789" not in json.dumps(config_raw)
    assert secrets_raw["secrets"]["gemini_key"] == "GEMINI-SECRET-0123456789"
    assert (
        secrets_raw["secrets"]["image_gen_api_presets.default.api_key"]
        == "IMG-SECRET-0123456789"
    )

    # The store can load the imported pair without reading the legacy file.
    state = config_store.load_state(tmp_path, environ={})
    assert state.legacy is False
    assert state.get_secret("gemini_key", environ={}) == "GEMINI-SECRET-0123456789"
    assert state.config["core"]["temperature"] == 0.5


def test_apply_never_modifies_any_source_file(tmp_path):
    _write_json(tmp_path / "settings.json", {"gemini_key": "GEMINI-SECRET-0123456789"})
    _write_json(tmp_path / "location_config.json", {"amap_key": "AMAP-SECRET-0123456789"})
    _write_json(tmp_path / "xhs_lite_config.json", {"cookie": "XHS-COOKIE-0123456789"})
    _write_json(
        tmp_path / "home_assistant_mcp.json",
        {"ha_url": "http://ha.invalid", "ha_token": "HA-TOKEN-0123456789"},
    )
    _write_json(tmp_path / "mcp_servers.json", {"servers": []})
    _write_json(
        tmp_path / "qq_social" / "credentials.json",
        {"aion": {"app_id": "1", "secret": "QQ-SECRET-0123456789"}},
    )
    _write_json(tmp_path / "fund_config.json", {"enabled": True})
    conn = sqlite3.connect(tmp_path / "taobao.sqlite3")
    try:
        conn.execute("CREATE TABLE settings (id INTEGER PRIMARY KEY, value TEXT NOT NULL)")
        conn.execute(
            "INSERT INTO settings (id, value) VALUES (1, ?)",
            (json.dumps({"transport": "native_bridge", "url": ""}),),
        )
        conn.commit()
    finally:
        conn.close()

    before = _snapshot(tmp_path)
    plan = legacy_settings_import.build_plan(tmp_path)
    legacy_settings_before = before.get("settings.json")

    legacy_settings_import.apply_plan(
        plan, tmp_path, timestamp="20260101-000000-000000"
    )

    after = _snapshot(tmp_path)
    for name, payload in before.items():
        assert after[name] == payload, name
    assert legacy_settings_before == after["settings.json"]


def test_apply_refuses_existing_targets_without_force(tmp_path):
    _seed_settings(tmp_path)
    existing_config = b'{"schema_version": 1, "core": {"temperature": 0.1}}'
    (tmp_path / "config.json").write_bytes(existing_config)
    plan = legacy_settings_import.build_plan(tmp_path)

    with pytest.raises(legacy_settings_import.ImportTargetExistsError) as excinfo:
        legacy_settings_import.apply_plan(plan, tmp_path)

    assert "config.json" in str(excinfo.value)
    assert (tmp_path / "config.json").read_bytes() == existing_config
    assert not (tmp_path / "secrets.json").exists()


def test_apply_force_backs_up_then_replaces_and_is_stable(tmp_path):
    _seed_settings(tmp_path)
    existing_config = b'{"schema_version": 1, "core": {"temperature": 0.1}}'
    existing_secrets = b'{"schema_version": 1, "secrets": {}}'
    (tmp_path / "config.json").write_bytes(existing_config)
    (tmp_path / "secrets.json").write_bytes(existing_secrets)
    plan = legacy_settings_import.build_plan(tmp_path)

    result = legacy_settings_import.apply_plan(
        plan, tmp_path, force=True, timestamp="20260101-000000-000000"
    )

    config_backup = tmp_path / "config.json.bak-20260101-000000-000000"
    secrets_backup = tmp_path / "secrets.json.bak-20260101-000000-000000"
    assert config_backup.read_bytes() == existing_config
    assert secrets_backup.read_bytes() == existing_secrets
    assert result["backups"] == [str(config_backup), str(secrets_backup)]

    first_config = (tmp_path / "config.json").read_bytes()
    first_secrets = (tmp_path / "secrets.json").read_bytes()
    legacy_bytes = (tmp_path / "settings.json").read_bytes()

    result2 = legacy_settings_import.apply_plan(
        plan, tmp_path, force=True, timestamp="20260102-000000-000000"
    )

    assert (tmp_path / "config.json").read_bytes() == first_config
    assert (tmp_path / "secrets.json").read_bytes() == first_secrets
    assert (tmp_path / "settings.json").read_bytes() == legacy_bytes
    assert (tmp_path / "config.json.bak-20260102-000000-000000").exists()
    assert result2["backups"]
    assert "GEMINI-SECRET-0123456789" not in (tmp_path / "config.json").read_text(
        encoding="utf-8"
    )


# ── CLI ──────────────────────────────────────────────────────────────────────
def _cli_module():
    script = Path(__file__).resolve().parents[1] / "scripts" / "import_legacy_settings.py"
    spec = importlib.util.spec_from_file_location("legacy_import_cli", script)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_cli_dry_run_is_default_and_writes_nothing(tmp_path, capsys):
    _seed_settings(tmp_path)
    before = _snapshot(tmp_path)
    cli = _cli_module()

    status = cli.main(["--data-dir", str(tmp_path), "--json"])

    assert status == 0
    assert _snapshot(tmp_path) == before
    payload = json.loads(capsys.readouterr().out)
    assert payload["applied"] is False
    assert payload["sources"] == ["settings.json"]
    assert "GEMINI-SECRET-0123456789" not in json.dumps(payload, ensure_ascii=False)


def test_cli_apply_writes_both_files_in_process(tmp_path, capsys):
    _seed_settings(tmp_path)
    cli = _cli_module()

    status = cli.main(["--data-dir", str(tmp_path), "--apply", "--json"])

    assert status == 0
    assert (tmp_path / "config.json").exists()
    assert (tmp_path / "secrets.json").exists()
    payload = json.loads(capsys.readouterr().out)
    assert payload["applied"] is True
    assert "GEMINI-SECRET-0123456789" not in json.dumps(payload, ensure_ascii=False)


def test_cli_apply_refuses_existing_targets_without_force(tmp_path, capsys):
    _seed_settings(tmp_path)
    (tmp_path / "config.json").write_bytes(b'{"schema_version": 1}')
    cli = _cli_module()

    status = cli.main(["--data-dir", str(tmp_path), "--apply", "--json"])

    assert status == 2
    assert (tmp_path / "config.json").read_bytes() == b'{"schema_version": 1}'
    assert not (tmp_path / "secrets.json").exists()
    captured = capsys.readouterr()
    assert "config.json" in (captured.err + captured.out)
