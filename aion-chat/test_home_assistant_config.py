"""Home Assistant control/events config lives in the store (#44).

These tests are offline: the event listener's network loop is replaced, and
the MCP bridge only exercises the local config/dry-run/disabled branches.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import config
import home_assistant_events as events_module
from mcp_servers import home_assistant_server as server_module


def _write_json(path: Path, payload: dict) -> None:
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")


def _read_bytes(path: Path) -> bytes | None:
    return path.read_bytes() if path.exists() else None


def _seed_home_assistant(
    *,
    url: str = "http://ha.invalid:8123",
    token: str = "HA-TOKEN-0123456789",
    control: bool = False,
    events: bool = False,
    dry_run: bool = True,
    allowed_domains: list[str] | None = None,
) -> None:
    config.update_integration(
        "home_assistant",
        {
            "url": url,
            "dry_run": dry_run,
            "allowed_domains": allowed_domains or [],
            "control_enabled": control,
            "events_enabled": events,
        },
    )
    if token:
        config.set_secret("integrations.home_assistant.token", token)


def _event_config_path() -> Path:
    return Path(events_module.EVENT_CONFIG_PATH)


def _legacy_ha_path() -> Path:
    return Path(config.DATA_DIR) / "home_assistant_mcp.json"


def _run_listener_start(monkeypatch, *, entities: bool = True) -> bool:
    if entities:
        _write_json(
            _event_config_path(),
            {"entities": [{"entity_id": "binary_sensor.room", "area": "客厅"}]},
        )
    listener = events_module.HomeAssistantEventListener()

    async def fake_run() -> None:
        return None

    monkeypatch.setattr(listener, "_run", fake_run)

    async def go() -> bool:
        listener.start()
        started = listener._task is not None
        await listener.stop()
        return started

    return asyncio.run(go())


def test_listener_switch_comes_from_config_not_the_legacy_enabled_flag(
    isolated_data_dir, monkeypatch
):
    _seed_home_assistant(control=True, events=False)
    legacy = _legacy_ha_path()
    _write_json(
        legacy,
        {"ha_url": "http://legacy.invalid:8123", "ha_token": "LEGACY-TOKEN"},
    )
    before = _read_bytes(legacy)
    # Even a legacy events file with enabled=true must not start the listener
    # when the integration switch is off.
    _write_json(
        _event_config_path(),
        {"enabled": True, "entities": [{"entity_id": "binary_sensor.room"}]},
    )

    assert _run_listener_start(monkeypatch) is False
    assert _read_bytes(legacy) == before


def test_events_listener_is_independent_from_control_switch(
    isolated_data_dir, monkeypatch
):
    _seed_home_assistant(control=False, events=True)

    assert _run_listener_start(monkeypatch) is True


def test_events_listener_requires_url_and_token_url_via_env(
    isolated_data_dir, monkeypatch
):
    _seed_home_assistant(events=True, url="", token="")
    monkeypatch.setenv("HA_URL", "http://env.invalid:8123/")
    monkeypatch.setenv("HA_TOKEN", "ENV-TOKEN-0123456789")

    assert _run_listener_start(monkeypatch) is True


def test_events_listener_does_not_read_legacy_ha_config(
    isolated_data_dir, monkeypatch
):
    _seed_home_assistant(events=True, url="", token="")
    _write_json(
        _legacy_ha_path(),
        {"ha_url": "http://legacy.invalid:8123", "ha_token": "LEGACY-TOKEN"},
    )

    assert _run_listener_start(monkeypatch) is False


def test_events_listener_never_writes_the_legacy_ha_file(
    isolated_data_dir, monkeypatch
):
    _seed_home_assistant(events=True)

    assert _run_listener_start(monkeypatch) is True
    assert not _legacy_ha_path().exists()


def test_mcp_server_reads_store_and_honours_control_and_dry_run(isolated_data_dir):
    _seed_home_assistant(
        control=True,
        dry_run=True,
        allowed_domains=["light"],
    )

    cfg = server_module._load_config()

    assert cfg["ha_url"] == "http://ha.invalid:8123"
    assert cfg["ha_token"] == "HA-TOKEN-0123456789"
    assert cfg["dry_run"] is True
    assert cfg["allowed_domains"] == ["light"]
    assert cfg["control_enabled"] is True

    result = asyncio.run(
        server_module._ha_post("/api/services/light/turn_on", {})
    )
    assert result["ok"] is True
    assert result["dry_run"] is True


def test_mcp_server_rejects_service_calls_when_control_is_disabled(isolated_data_dir):
    _seed_home_assistant(
        control=False,
        dry_run=False,
        allowed_domains=["light"],
    )

    result = asyncio.run(
        server_module._ha_post("/api/services/light/turn_on", {})
    )

    assert result["ok"] is False
    assert "control" in result["message"].lower() or "控制" in result["message"]


def test_mcp_server_ignores_and_preserves_legacy_json_config(isolated_data_dir):
    _seed_home_assistant(control=True, url="", token="")
    legacy = _legacy_ha_path()
    _write_json(
        legacy,
        {
            "ha_url": "http://legacy.invalid:8123",
            "ha_token": "LEGACY-TOKEN",
            "dry_run": False,
            "allowed_domains": ["legacy"],
        },
    )
    before = _read_bytes(legacy)

    cfg = server_module._load_config()

    assert cfg["ha_url"] == ""
    assert cfg["ha_token"] == ""
    assert cfg["dry_run"] is True
    assert cfg["allowed_domains"] == []
    assert _read_bytes(legacy) == before


def test_mcp_server_does_not_create_the_legacy_config_file(isolated_data_dir):
    _seed_home_assistant(control=True)

    server_module._load_config()

    assert not _legacy_ha_path().exists()


def test_mcp_server_setup_status_hides_the_token_and_exposes_control(
    isolated_data_dir,
):
    _seed_home_assistant(control=True)

    status = server_module.get_setup_status()

    assert status["has_token"] is True
    assert status["control_enabled"] is True
    assert "HA-TOKEN-0123456789" not in json.dumps(status, ensure_ascii=False)
    assert "config_path" not in status
