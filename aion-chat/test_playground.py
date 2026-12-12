import json
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

import config
from routes import playground as routes


CUSTOM_ROUTE = {
    "provider": "custom_openai",
    "model": "relay-model",
    "vision": False,
    "audio": False,
    "base_url": "https://relay.example/v1",
    "api_key": "route-secret",
    "route_id": "route-1",
    "route_name": "我的线路",
}

GEMINI_ROUTE = {
    "provider": "gemini",
    "model": "gemini-3.8-flash",
    "vision": True,
    "audio": True,
}

TOOL_LOOKUP = {
    "type": "function",
    "function": {
        "name": "lookup",
        "description": "Look something up",
        "parameters": {"type": "object", "properties": {"q": {"type": "string"}}},
    },
}

TOOL_CALL_RESPONSE = {
    "choices": [{
        "message": {
            "content": None,
            "tool_calls": [{
                "id": "call_1",
                "type": "function",
                "function": {"name": "lookup", "arguments": '{"q": "cat"}'},
            }],
        },
    }],
}

FINAL_TEXT_RESPONSE = {"choices": [{"message": {"content": "final answer"}}]}


class FakeResponse:
    def __init__(self, payload, status_code=200):
        self.status_code = status_code
        self._body = json.dumps(payload).encode("utf-8")

    async def aread(self):
        return self._body


class FakeAsyncClient:
    def __init__(self, responses):
        self.responses = responses
        self.calls = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def post(self, url, json=None, headers=None, **kwargs):
        self.calls.append({"url": url, "json": json, "headers": dict(headers or {})})
        if not self.responses:
            raise AssertionError("unexpected extra HTTP call")
        return self.responses.pop(0)


def _factory(responses):
    clients = []

    def make(*args, **kwargs):
        client = FakeAsyncClient(responses)
        clients.append(client)
        return client

    make.clients = clients
    return make


class FakeDb:
    async def execute(self, *args, **kwargs):
        return None

    async def commit(self):
        return None


class FakeDbContext:
    async def __aenter__(self):
        return FakeDb()

    async def __aexit__(self, *args):
        return False


class PlaygroundHttpTests(unittest.TestCase):
    def _post(self, payload, responses, models):
        factory = _factory(responses)
        manager = routes.mcp_manager
        app = FastAPI()
        app.include_router(routes.router)
        with patch.object(routes, "model_config", side_effect=lambda key: models.get(key)), \
                patch.object(routes, "resolve_model_key", side_effect=lambda key: key), \
                patch.object(routes, "visible_models", return_value=iter(models.items())), \
                patch("providers.http.httpx.AsyncClient", new=factory), \
                patch.object(manager, "is_connected", return_value=True), \
                patch.object(manager, "get_tools_for_ai", return_value=[TOOL_LOOKUP]), \
                patch.object(manager, "call_tool", new=AsyncMock(return_value=[{"text": "tool output"}])), \
                patch.object(routes, "_get_recent_chat", new=AsyncMock(return_value=[])), \
                patch.object(routes, "_get_recent_memories", new=AsyncMock(return_value=[])), \
                patch.object(routes, "load_worldbook", return_value={"ai_name": "A", "user_name": "U"}), \
                patch.object(routes, "get_db", lambda: FakeDbContext()):
            response = TestClient(app).post("/api/playground/run", json=payload)
        return response, factory

    def test_tool_call_then_final_text_hits_selected_custom_route(self):
        response, factory = self._post(
            {"server": "demo", "instruction": "go look", "model": "我的线路"},
            [FakeResponse(TOOL_CALL_RESPONSE), FakeResponse(FINAL_TEXT_RESPONSE)],
            {"我的线路": CUSTOM_ROUTE, "官3.8h": GEMINI_ROUTE},
        )

        self.assertEqual(response.status_code, 200)
        body = response.text
        self.assertIn("event: tool_call", body)
        self.assertIn("event: tool_result", body)
        self.assertIn("event: text", body)
        self.assertIn("final answer", body)
        self.assertIn("event: done", body)

        calls = [client.calls[0] for client in factory.clients]
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0]["url"], "https://relay.example/v1/chat/completions")
        self.assertEqual(calls[0]["headers"]["Authorization"], "Bearer route-secret")
        self.assertEqual(calls[0]["json"]["model"], "relay-model")
        self.assertEqual(calls[0]["json"]["tools"], [TOOL_LOOKUP])
        self.assertEqual(calls[1]["url"], "https://relay.example/v1/chat/completions")
        self.assertEqual(calls[1]["headers"]["Authorization"], "Bearer route-secret")
        self.assertEqual(calls[1]["json"]["messages"][-1]["role"], "tool")
        self.assertIn("tool output", calls[1]["json"]["messages"][-1]["content"])
        self.assertFalse(any("aipro.love" in call["url"] for call in calls))

    def test_missing_model_defaults_to_visible_openai_compatible_route(self):
        response, factory = self._post(
            {"server": "demo", "instruction": "go look"},
            [FakeResponse(FINAL_TEXT_RESPONSE)],
            {"官3.8h": GEMINI_ROUTE, "我的线路": CUSTOM_ROUTE},
        )

        self.assertEqual(response.status_code, 200)
        calls = [client.calls[0] for client in factory.clients]
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["url"], "https://relay.example/v1/chat/completions")
        self.assertEqual(calls[0]["headers"]["Authorization"], "Bearer route-secret")
        self.assertIn("final answer", response.text)

    def test_no_openai_compatible_route_returns_clear_configuration_error(self):
        response, factory = self._post(
            {"server": "demo", "instruction": "go look"},
            [],
            {"官3.8h": GEMINI_ROUTE},
        )

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertFalse(payload["ok"])
        self.assertIn("OpenAI 兼容", payload["error"])
        self.assertNotIn("aipro", json.dumps(payload, ensure_ascii=False).lower())
        self.assertEqual(factory.clients, [])

    def test_selected_non_compatible_route_returns_clear_configuration_error(self):
        response, factory = self._post(
            {"server": "demo", "instruction": "go look", "model": "官3.8h"},
            [],
            {"官3.8h": GEMINI_ROUTE, "我的线路": CUSTOM_ROUTE},
        )

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertFalse(payload["ok"])
        self.assertIn("OpenAI 兼容", payload["error"])
        self.assertEqual(factory.clients, [])


def test_playground_server_crud_persists_in_config_not_the_legacy_file(
    app_client, isolated_data_dir
):
    root = Path(isolated_data_dir)

    added = app_client.post(
        "/api/playground/servers/add",
        json={"name": "Demo", "type": "http", "url": "https://demo.invalid/mcp"},
    )
    assert added.json()["ok"] is True

    config_raw = json.loads((root / "config.json").read_text(encoding="utf-8"))
    servers = config_raw["integrations"]["mcp"]["servers"]
    assert [server["name"] for server in servers] == ["Demo"]
    assert servers[0]["id"] == "Demo"
    assert not (root / "mcp_servers.json").exists()

    listed = app_client.get("/api/playground/servers").json()["servers"]
    assert [server["name"] for server in listed] == ["Demo"]

    removed = app_client.post(
        "/api/playground/servers/remove", json={"server": "Demo"}
    )
    assert removed.json()["ok"] is True

    config_raw = json.loads((root / "config.json").read_text(encoding="utf-8"))
    remaining = (
        config_raw.get("integrations", {}).get("mcp", {}).get("servers", [])
    )
    assert remaining == []


if __name__ == "__main__":
    unittest.main()
