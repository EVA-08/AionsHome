"""Contract and pure-logic tests for ``scripts/模型列表工具.bat`` (#143).

The batch file is a self-contained Windows Tkinter tool with embedded Python
source after ``:python_source``.  Tests load that embedded source without
creating a Tk window, then exercise validation, request shaping, response
filtering and redirect rejection against loopback HTTP servers.  GUI rendering
and clipboard behavior remain on the Windows manual checklist.
"""

from __future__ import annotations

import json
import re
import threading
import types
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
TOOL_PATH = REPO_ROOT / "scripts" / "模型列表工具.bat"
SOURCE_MARKER = "\n:python_source\n"


def _load_tool_module() -> types.ModuleType:
    raw = TOOL_PATH.read_text(encoding="utf-8")
    assert SOURCE_MARKER in raw
    source = raw.split(SOURCE_MARKER, 1)[1]
    module = types.ModuleType("model_list_tool_under_test")
    module.__file__ = str(TOOL_PATH)
    exec(compile(source, str(TOOL_PATH), "exec"), module.__dict__)
    return module


class _Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.server.requests.append(
            {
                "path": self.path,
                "authorization": self.headers.get("Authorization"),
                "accept": self.headers.get("Accept"),
            }
        )
        status, headers, body = self.server.responder(self.path)
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(status)
        for name, value in headers.items():
            self.send_header(name, value)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format, *args):  # noqa: A002 - stdlib signature
        pass


@contextmanager
def _serve(responder):
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    server.daemon_threads = True
    server.requests = []
    server.responder = responder
    thread = threading.Thread(
        target=lambda: server.serve_forever(poll_interval=0.05), daemon=True
    )
    thread.start()
    try:
        host, port = server.server_address
        yield server, f"http://{host}:{port}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def _json_response(payload):
    return 200, {"Content-Type": "application/json"}, json.dumps(payload)


def test_fetch_model_ids_queries_models_path_and_returns_unique_ids():
    tool = _load_tool_module()
    payload = {
        "data": [
            {"id": "gpt-6.3-astra"},
            {"id": "gpt-6.2-sol"},
            {"id": "gpt-6.3-astra"},
            {"id": "   "},
            {},
            {"id": 7},
            "not-a-mapping",
        ]
    }
    received_paths = []

    def responder(path):
        received_paths.append(path)
        return _json_response(payload)

    with _serve(responder) as (server, base_url):
        expected = ["gpt-6.3-astra", "gpt-6.2-sol"]
        assert tool.fetch_model_ids(base_url, "sk-test-key") == expected
        assert tool.fetch_model_ids(base_url + "/v1", "sk-test-key") == expected
        assert tool.fetch_model_ids(base_url + "/v1/models/", "sk-test-key") == expected
        assert tool.fetch_model_ids(base_url + "/custom/openai", "sk-test-key") == expected

    assert received_paths == [
        "/v1/models",
        "/v1/models",
        "/v1/models",
        "/custom/openai/models",
    ]
    assert server.requests == [
        {
            "path": path,
            "authorization": "Bearer sk-test-key",
            "accept": "application/json",
        }
        for path in received_paths
    ]


@pytest.mark.parametrize(
    "address",
    [
        "",
        "   ",
        "ftp://example.com/v1",
        "https://",
        "https://user:pass@example.com/v1",
        "file:///tmp/models.json",
    ],
)
def test_fetch_model_ids_rejects_invalid_urls(address):
    tool = _load_tool_module()
    with pytest.raises(ValueError, match="接口地址"):
        tool.fetch_model_ids(address, "sk-test-key")


@pytest.mark.parametrize(
    "api_key",
    ["", "   ", "key with space", "sk-test\nnext", "sk-密钥"],
)
def test_fetch_model_ids_rejects_invalid_api_keys(api_key):
    tool = _load_tool_module()
    with pytest.raises(ValueError, match="API Key"):
        tool.fetch_model_ids("https://example.invalid/v1", api_key)


def test_fetch_model_ids_does_not_follow_cross_site_redirect():
    tool = _load_tool_module()
    with _serve(
        lambda path: _json_response({"data": [{"id": "redirect-target-model"}]})
    ) as (target_server, target_url):
        with _serve(
            lambda path: (302, {"Location": target_url + "/v1/models"}, "")
        ) as (source_server, source_url):
            with pytest.raises(ValueError) as excinfo:
                tool.fetch_model_ids(source_url, "sk-test-key")

            assert "找不到模型列表（HTTP 302）" in str(excinfo.value)
            assert len(source_server.requests) == 1
            assert source_server.requests[0]["authorization"] == "Bearer sk-test-key"

    assert target_server.requests == []


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        (401, "鉴权失败（HTTP 401）"),
        (403, "鉴权失败（HTTP 403）"),
        (404, "找不到模型列表（HTTP 404）"),
        (500, "查询失败（HTTP 500）"),
    ],
)
def test_fetch_model_ids_maps_http_error_statuses(status, expected):
    tool = _load_tool_module()
    with _serve(lambda path: (status, {"Content-Type": "application/json"}, "{}")) as (
        _server,
        base_url,
    ):
        with pytest.raises(ValueError) as excinfo:
            tool.fetch_model_ids(base_url, "sk-test-key")

    assert expected in str(excinfo.value)


def test_fetch_model_ids_rejects_non_json_and_non_openai_payloads():
    tool = _load_tool_module()
    responses = iter(
        [
            (200, {"Content-Type": "application/json"}, "not json"),
            _json_response({"models": [{"id": "gpt-6.2-sol"}]}),
            _json_response({"data": "not-a-list"}),
        ]
    )
    with _serve(lambda path: next(responses)) as (_server, base_url):
        with pytest.raises(ValueError) as malformed:
            tool.fetch_model_ids(base_url, "sk-test-key")
        assert "接口没有返回 JSON" in str(malformed.value)

        with pytest.raises(ValueError) as wrong_shape:
            tool.fetch_model_ids(base_url, "sk-test-key")
        assert "格式不符合 OpenAI 模型列表格式" in str(wrong_shape.value)

        with pytest.raises(ValueError) as data_not_list:
            tool.fetch_model_ids(base_url, "sk-test-key")
        assert "格式不符合 OpenAI 模型列表格式" in str(data_not_list.value)


def test_model_list_tool_is_standalone_without_embedded_secrets_or_local_paths():
    raw = TOOL_PATH.read_text(encoding="utf-8")
    source = raw.split(SOURCE_MARKER, 1)[1]

    assert "@echo off" in raw
    assert "import tkinter" in source
    assert "def fetch_model_ids(" in source
    assert "class ModelListWindow" in source
    for forbidden in (
        r"\b[A-Za-z]:\\",
        r"/Users/",
        r"/home/",
        r"AppData",
        r"sk-[A-Za-z0-9_-]{8,}",
    ):
        assert re.search(forbidden, raw) is None, forbidden
