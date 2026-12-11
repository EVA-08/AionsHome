"""MCP server list lives in config; auth headers live in secrets (#44)."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from unittest.mock import AsyncMock

import config
from mcp_client import MCPManager


def _read(path: Path) -> dict:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def _servers(root: Path) -> list[dict]:
    raw = _read(root / "config.json")
    return (
        raw.get("integrations", {}).get("mcp", {}).get("servers", [])
    )


def _secrets(root: Path) -> dict[str, str]:
    return _read(root / "secrets.json")["secrets"]


def test_list_servers_reads_config_and_autocreates_nothing(isolated_data_dir):
    manager = MCPManager()
    root = Path(isolated_data_dir)

    assert manager.list_servers() == []
    assert not (root / "mcp_servers.json").exists()
    assert not (root / "config.json").exists()


def test_add_server_persists_in_config_not_the_legacy_file(isolated_data_dir):
    manager = MCPManager()
    root = Path(isolated_data_dir)

    created = manager.add_server(
        "Demo", "http", "https://demo.invalid/mcp"
    )

    assert created["id"] == "Demo"
    assert _servers(root) == [
        {
            "id": "Demo",
            "name": "Demo",
            "type": "http",
            "url": "https://demo.invalid/mcp",
            "headers": {},
            "enabled": True,
        }
    ]
    assert not (root / "mcp_servers.json").exists()
    assert [server["name"] for server in manager.list_servers()] == ["Demo"]


def test_upsert_splits_auth_headers_into_secrets(isolated_data_dir):
    manager = MCPManager()
    root = Path(isolated_data_dir)

    created = manager.upsert_server(
        "AI town",
        "http",
        "https://mcp.invalid/chatroom",
        headers={"Authorization": "Bearer MCP-SECRET-0123456789", "X-Trace-Id": "trace"},
    )

    assert created["id"] == "AI_town"
    stored = _servers(root)[0]
    assert stored["headers"] == {"X-Trace-Id": "trace"}
    secrets = _secrets(root)
    assert (
        secrets["integrations.mcp.servers.AI_town.headers.Authorization"]
        == "Bearer MCP-SECRET-0123456789"
    )
    assert "MCP-SECRET-0123456789" not in json.dumps(
        _read(root / "config.json"), ensure_ascii=False
    )
    assert not (root / "mcp_servers.json").exists()


def test_connect_hydrates_secret_headers_from_the_store(
    isolated_data_dir, monkeypatch
):
    manager = MCPManager()
    manager.upsert_server(
        "AI town",
        "http",
        "https://mcp.invalid/chatroom",
        headers={
            "Authorization": "Bearer MCP-SECRET-0123456789",
            "Cookie": "session=cookie-secret",
            "X-Trace-Id": "trace",
        },
    )
    connect_http = AsyncMock(return_value=[])
    monkeypatch.setattr(manager, "_connect_http", connect_http)

    asyncio.run(manager.connect("AI town"))

    passed = connect_http.await_args.args[1]
    assert passed["headers"]["Authorization"] == "Bearer MCP-SECRET-0123456789"
    assert passed["headers"]["Cookie"] == "session=cookie-secret"
    assert passed["headers"]["X-Trace-Id"] == "trace"


def test_upsert_keeps_the_server_id_stable_and_replaces_stale_headers(
    isolated_data_dir,
):
    manager = MCPManager()
    root = Path(isolated_data_dir)

    first = manager.upsert_server(
        "AI town",
        "http",
        "https://mcp.invalid/a",
        headers={"Authorization": "Bearer OLD", "Cookie": "stale=1"},
    )
    second = manager.upsert_server(
        "AI town",
        "http",
        "https://mcp.invalid/b",
        headers={"Authorization": "Bearer NEW"},
    )

    assert first["id"] == second["id"] == "AI_town"
    assert len(_servers(root)) == 1
    secrets = _secrets(root)
    assert (
        secrets["integrations.mcp.servers.AI_town.headers.Authorization"]
        == "Bearer NEW"
    )
    assert "integrations.mcp.servers.AI_town.headers.Cookie" not in secrets


def test_remove_server_clears_its_secret_headers(isolated_data_dir):
    manager = MCPManager()
    root = Path(isolated_data_dir)
    manager.upsert_server(
        "AI town",
        "http",
        "https://mcp.invalid/chatroom",
        headers={"Authorization": "Bearer REMOVE-ME"},
    )

    asyncio.run(manager.remove_server("AI town"))

    assert _servers(root) == []
    assert "integrations.mcp.servers.AI_town.headers.Authorization" not in _secrets(
        root
    )


def test_servers_without_an_id_derive_one_and_hydrate_secrets(
    isolated_data_dir, monkeypatch
):
    config.update_integration(
        "mcp",
        {
            "servers": [
                {
                    "name": "AI town",
                    "type": "http",
                    "url": "https://mcp.invalid/chatroom",
                    "headers": {},
                }
            ]
        },
    )
    config.set_secret(
        "integrations.mcp.servers.AI_town.headers.Authorization",
        "Bearer DERIVED",
    )
    manager = MCPManager()
    connect_http = AsyncMock(return_value=[])
    monkeypatch.setattr(manager, "_connect_http", connect_http)

    asyncio.run(manager.connect("AI town"))

    passed = connect_http.await_args.args[1]
    assert passed["id"] == "AI_town"
    assert passed["headers"]["Authorization"] == "Bearer DERIVED"


def test_runtime_does_not_read_the_legacy_mcp_file(isolated_data_dir):
    root = Path(isolated_data_dir)
    (root / "mcp_servers.json").write_text(
        json.dumps(
            {
                "servers": [
                    {
                        "name": "Legacy town",
                        "type": "http",
                        "url": "https://legacy.invalid/mcp",
                        "enabled": True,
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    manager = MCPManager()

    assert manager.list_servers() == []
