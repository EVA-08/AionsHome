"""Offline configuration behaviour for the #42 information/life integrations.

Each test runs at the public seams: the ``config`` facade, the consumer
module's public helpers, or the HTTP boundary. Nothing here touches the
network, a legacy file as a live source, or a real MCP/CLI process.
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
def _restore_store_state(monkeypatch):
    """``load_settings`` swaps the global snapshot; restore it after each test."""
    import config

    monkeypatch.setattr(config, "_STORE_STATE", config._STORE_STATE)


def _write_config(root: Path, integrations: dict) -> None:
    (Path(root) / "config.json").write_text(
        json.dumps({"schema_version": 1, "integrations": integrations}),
        encoding="utf-8",
    )


def _reload(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import config

    # ``load_settings`` replaces the store snapshot; record the previous one so
    # this test cannot leak a disabled integration into later tests.
    monkeypatch.setattr(config, "_STORE_STATE", config._STORE_STATE)
    config.reload_settings()


def test_integration_defaults_match_ticket_42(isolated_data_dir):
    import config

    expected = {
        "tavily": True,
        "netease": True,
        "ipwho_is": True,
        "luckin": False,
        "fund": False,
        "taobao": False,
    }
    for name, enabled in expected.items():
        assert config.get_integration(name)["enabled"] is enabled, name


def test_configured_integrations_are_read_through_the_facade(
    isolated_data_dir, monkeypatch
):
    import config

    _write_config(
        isolated_data_dir,
        {
            "tavily": {"enabled": False},
            "fund": {"enabled": True, "tendency": "稳健"},
            "taobao": {
                "enabled": True,
                "transport": "http",
                "url": "http://127.0.0.1:3654/mcp",
                "cli": {"node": "C:/custom/node.exe", "script": "C:/custom/cli.js"},
            },
            "luckin": {
                "enabled": True,
                "longitude": "116.4",
                "latitude": "39.9",
                "shop_keyword": "写字楼",
            },
        },
    )
    _reload(isolated_data_dir, monkeypatch)

    assert config.get_integration("tavily") == {"enabled": False}
    assert config.get_integration("fund") == {
        "enabled": True,
        "tendency": "稳健",
    }
    assert config.get_integration("taobao")["cli"] == {
        "node": "C:/custom/node.exe",
        "script": "C:/custom/cli.js",
    }
    assert config.get_integration("luckin")["shop_keyword"] == "写字楼"
    # Unchanged integrations keep their code defaults.
    assert config.get_integration("netease") == {"enabled": True}
    assert config.get_integration("ipwho_is") == {"enabled": True}


def test_tavily_uses_the_secret_accessor_and_respects_enabled(
    isolated_data_dir, monkeypatch
):
    import config
    import web_search

    monkeypatch.delenv("TAVILY_API_KEY", raising=False)
    config.apply_settings({"tavily_api_key": "TAVILY-KEY-0123456789"})
    assert web_search.tavily_api_key() == "TAVILY-KEY-0123456789"
    assert web_search.is_web_search_available() is True

    # Environment still resolves through the shared allowlist, not a duplicate
    # fallback inside web_search.
    monkeypatch.setenv("TAVILY_API_KEY", "ENV-TAVILY-0123456789")
    assert web_search.tavily_api_key() == "ENV-TAVILY-0123456789"
    monkeypatch.delenv("TAVILY_API_KEY")

    config.update_integration("tavily", {"enabled": False})
    assert web_search.is_web_search_available() is False

    from capabilities import capability_available

    available, reason = capability_available("web_search")
    assert available is False
    assert reason


def test_netease_readiness_does_not_require_an_account_cookie(isolated_data_dir):
    import importlib.util

    import integration_registry

    status = integration_registry.integration_statuses()["netease"]
    assert status["enabled"] is True
    assert "MUSIC_U" not in status["reason"]
    if importlib.util.find_spec("pyncm") is not None:
        assert status["ready"] is True
        assert status["reason"] == ""


def test_netease_switch_controls_login_and_music_capability(isolated_data_dir):
    import config
    import music

    calls: list[str] = []
    music.LoginViaCookie = lambda **kwargs: calls.append("cookie")
    music.LoginViaAnonymousAccount = lambda: calls.append("anonymous")
    music.GetSearchResult = lambda *args, **kwargs: {"result": {"songs": []}}
    music._inited = False
    music._last_login_time = 0.0

    config.apply_settings({"netease_music_u": "MUSIC-U-COOKIE"})
    config.update_integration("netease", {"enabled": False})
    try:
        assert music.is_music_available() is False
        assert music.search_songs("歌") == []
        assert calls == []

        config.update_integration("netease", {"enabled": True})
        assert music.is_music_available() is True
        assert music.search_songs("歌") == []
        # The configured cookie is read through get_secret and used once.
        assert calls == ["cookie"]

        from capabilities import capability_available

        config.update_integration("netease", {"enabled": False})
        available, reason = capability_available("music")
        assert available is False
        assert reason
    finally:
        music._inited = False
        music._last_login_time = 0.0


def test_luckin_reads_enabled_token_and_coordinates(isolated_data_dir):
    import config
    import luckin

    config.apply_settings(
        {
            "luckin_mcp_enabled": True,
            "luckin_mcp_token": "LUCKIN-TOKEN-0123456789",
            "luckin_default_longitude": "116.4",
            "luckin_default_latitude": "39.9",
            "luckin_default_shop_keyword": "写字楼",
        }
    )
    assert luckin.is_luckin_enabled() is True
    assert luckin._luckin_token() == "LUCKIN-TOKEN-0123456789"
    assert luckin._resolve_coordinates() == (116.4, 39.9)

    config.apply_settings({"luckin_mcp_enabled": False})
    assert luckin.is_luckin_enabled() is False


def test_fund_defaults_off_and_ignores_legacy_file(isolated_data_dir, monkeypatch):
    import config
    import fund

    (Path(isolated_data_dir) / "fund_config.json").write_text(
        json.dumps({"enabled": True, "tendency": "激进"}),
        encoding="utf-8",
    )
    _reload(isolated_data_dir, monkeypatch)
    assert fund.load_fund_config() == {"enabled": False, "tendency": ""}

    config.update_integration("fund", {"enabled": True, "tendency": "稳健"})
    assert fund.load_fund_config() == {"enabled": True, "tendency": "稳健"}


def test_taobao_settings_come_from_config_not_the_legacy_sqlite(
    isolated_data_dir, monkeypatch
):
    import config
    import taobao_shopping

    path = Path(isolated_data_dir) / "taobao.sqlite3"
    connection = sqlite3.connect(path)
    try:
        connection.execute(
            "CREATE TABLE settings (id INTEGER PRIMARY KEY, value TEXT NOT NULL)"
        )
        connection.execute(
            "INSERT INTO settings (id, value) VALUES (1, ?)",
            (
                json.dumps(
                    {
                        "transport": "http",
                        "url": "http://127.0.0.1:1111/mcp",
                        "autonomy_enabled": True,
                    }
                ),
            ),
        )
        connection.commit()
    finally:
        connection.close()

    _reload(isolated_data_dir, monkeypatch)
    store = taobao_shopping.TaobaoStore(path)
    assert asyncio.run(store.settings()) == {
        "enabled": False,
        "transport": "native_bridge",
        "url": "",
        "autonomy_enabled": False,
        "cli": {},
    }

    config.update_integration(
        "taobao",
        {
            "enabled": True,
            "transport": "http",
            "url": "http://127.0.0.1:3654/mcp",
        },
    )
    settings = asyncio.run(store.settings())
    assert settings["autonomy_enabled"] is True
    assert settings["transport"] == "http"
    assert settings["url"] == "http://127.0.0.1:3654/mcp"


def test_taobao_autonomy_is_off_by_default(isolated_data_dir, monkeypatch):
    import taobao_shopping

    async def run() -> None:
        store = taobao_shopping.TaobaoStore(Path(isolated_data_dir) / "taobao.sqlite3")
        await store.init()
        with pytest.raises(RuntimeError):
            await taobao_shopping.autonomous_roam("aion")

    _reload(isolated_data_dir, monkeypatch)
    asyncio.run(run())


def test_ipwho_is_switch_defaults_on_and_is_read_from_config(tmp_path):
    import config_store

    default = config_store.load_state(tmp_path, environ={})
    assert default.effective_config(environ={})["integrations"]["ipwho_is"][
        "enabled"
    ] is True

    configured = config_store.write_state(
        tmp_path,
        {"integrations": {"ipwho_is": {"enabled": False}}},
        {},
        environ={},
    )
    assert configured.effective_config(environ={})["integrations"]["ipwho_is"][
        "enabled"
    ] is False
