"""
MCP 连接管理器：管理多个 MCP Server 的连接生命周期
支持 Streamable HTTP（远程）和 stdio（本地进程）两种传输
"""

import asyncio
import copy
import importlib
import json, logging, os
from contextlib import AsyncExitStack, asynccontextmanager
from typing import Any

import anyio
import httpcore
import httpx

import config
import dependency_groups
from mcp_headers import is_secret_header, sanitize_server_id

logger = logging.getLogger("mcp_client")


class MCPToolProtocolError(RuntimeError):
    """The remote tool response cannot be interpreted as one JSON object."""


class MCPToolTransportError(RuntimeError):
    """The SDK call failed before a classifiable tool payload was returned."""


class MCPUnavailableError(RuntimeError):
    """The ``mcp`` dependency group is not installed."""


# SDK symbols are resolved at the call site, never at import time: the core app
# must import this module on a core-only installation. Tests keep patching the
# module attributes, so an explicit module global wins over the lazy import.
_MCP_SDK_SYMBOLS: dict[str, tuple[str, str]] = {
    "ClientSession": ("mcp", "ClientSession"),
    "MCPError": ("mcp", "MCPError"),
    "streamable_http_client": (
        "mcp.client.streamable_http",
        "streamable_http_client",
    ),
    "stdio_client": ("mcp.client.stdio", "stdio_client"),
    "StdioServerParameters": ("mcp.client.stdio", "StdioServerParameters"),
    "sse_client": ("mcp.client.sse", "sse_client"),
    "CONNECTION_CLOSED": ("mcp.types", "CONNECTION_CLOSED"),
}


def _mcp_group() -> dependency_groups.DependencyGroup:
    return dependency_groups.GROUPS_BY_ID["mcp"]


def mcp_unavailable_reason() -> str:
    """The shared Chinese dependency-group reason for a missing ``mcp``."""
    group = _mcp_group()
    missing = dependency_groups.missing_modules(group) or group.modules
    return dependency_groups.group_reason(group, missing)


def require_mcp() -> None:
    """Raise :class:`MCPUnavailableError` when the ``mcp`` package is absent."""
    if dependency_groups.missing_modules(_mcp_group()):
        raise MCPUnavailableError(mcp_unavailable_reason())


def _sdk(name: str) -> Any:
    """Return one SDK symbol, importing its module on first use."""
    override = globals().get(name)
    if override is not None:
        return override
    module_name, attribute = _MCP_SDK_SYMBOLS[name]
    try:
        module = importlib.import_module(module_name)
    except ImportError:
        raise MCPUnavailableError(mcp_unavailable_reason()) from None
    return getattr(module, attribute)


# Documented seam for tests and callers that replace an SDK symbol directly
# (``monkeypatch.setattr(mcp_client, "ClientSession", Fake)``).  A real module
# attribute keeps the override explicit; :func:`_sdk` falls through to the lazy
# import whenever the attribute is still ``None``.
for _symbol_name in _MCP_SDK_SYMBOLS:
    globals().setdefault(_symbol_name, None)
globals().pop("_symbol_name", None)


@asynccontextmanager
async def _http_transport(streamable_http_client, url: str, headers: dict):
    """Open the MCP 2.x Streamable HTTP transport with its own HTTP client.

    The 2.x transport no longer owns timeout/header options; callers pass a
    pre-built ``httpx2.AsyncClient``. Keep the client alive for as long as the
    transport context is open.
    """
    httpx2 = importlib.import_module("httpx2")
    async with httpx2.AsyncClient(
        headers=headers,
        timeout=httpx2.Timeout(30.0, read=300.0),
    ) as client:
        async with streamable_http_client(url=url, http_client=client) as streams:
            yield streams


_ANYIO_STREAM_ERRORS = (
    anyio.BrokenResourceError,
    anyio.ClosedResourceError,
    anyio.EndOfStream,
    anyio.IncompleteRead,
)
_HTTPX_TRANSIENT_TRANSPORT_ERRORS = (
    httpx.TimeoutException,
    httpx.NetworkError,
    httpx.ProxyError,
    httpx.RemoteProtocolError,
    httpx.CloseError,
)
_HTTPCORE_TRANSPORT_ERRORS = (
    httpcore.NetworkError,
    httpcore.TimeoutException,
    httpcore.ConnectionNotAvailable,
    httpcore.ProxyError,
    httpcore.RemoteProtocolError,
)

# MCP 2.x transports use httpx2/httpcore2. Those packages are transitive
# dependencies of the optional ``mcp`` group, so resolve them lazily and keep
# the core-only import path free of them.
_TRANSPORT_ERROR_NAMES: dict[str, tuple[str, ...]] = {
    "httpx2": (
        "TimeoutException",
        "NetworkError",
        "ProxyError",
        "RemoteProtocolError",
        "CloseError",
    ),
    "httpcore2": (
        "NetworkError",
        "TimeoutException",
        "ConnectionNotAvailable",
        "ProxyError",
        "RemoteProtocolError",
    ),
}


def _transport_error_types() -> tuple[type[BaseException], ...]:
    types: list[type[BaseException]] = [
        *_HTTPX_TRANSIENT_TRANSPORT_ERRORS,
        *_HTTPCORE_TRANSPORT_ERRORS,
    ]
    for module_name, names in _TRANSPORT_ERROR_NAMES.items():
        try:
            module = importlib.import_module(module_name)
        except ImportError:
            continue
        types.extend(
            getattr(module, name) for name in names if hasattr(module, name)
        )
    return tuple(types)


def _is_known_tool_transport_failure(error: Exception) -> bool:
    if isinstance(error, (TimeoutError,) + _transport_error_types()):
        return True
    if isinstance(error, _ANYIO_STREAM_ERRORS):
        return True
    if isinstance(error, _sdk("MCPError")):
        code = error.error.code
        message = error.error.message
        return code == _sdk("CONNECTION_CLOSED") and message == "Connection closed"
    if isinstance(error, ExceptionGroup):
        return bool(error.exceptions) and all(
            isinstance(child, Exception)
            and _is_known_tool_transport_failure(child)
            for child in error.exceptions
        )
    return False

# ── Config-backed server list (#44) ──────────────
# The list lives in ``integrations.mcp.servers`` (config.json). Auth-like
# header values live in secrets.json; the header names stay recoverable
# through ``config.secret_names`` so hydration never needs the values in
# config. No default server is auto-created and the legacy
# ``mcp_servers.json`` file is never read or written.
def _secret_header_prefix(server_id: str) -> str:
    return f"integrations.mcp.servers.{server_id}.headers."


def _stored_servers() -> list[dict]:
    """Raw config servers (only non-secret headers are stored there)."""
    raw = config.get_integration("mcp").get("servers") or []
    return [copy.deepcopy(item) for item in raw if isinstance(item, dict)]


def _hydrate_server(server: dict, used_ids: set[str], index: int) -> dict:
    """Reconcile id/name and splice secret headers back from get_secret."""
    server_id = str(server.get("id") or "").strip()
    if server_id:
        used_ids.add(server_id)
    else:
        server_id = sanitize_server_id(
            server.get("name") or f"server_{index}", index, used_ids
        )
        server["id"] = server_id
    if not str(server.get("name") or "").strip():
        server["name"] = server_id

    headers = server.get("headers")
    if not isinstance(headers, dict):
        headers = {}
    prefix = _secret_header_prefix(server_id)
    for name in config.secret_names(prefix):
        header_name = name[len(prefix):]
        value = config.get_secret(name)
        if value:
            headers[header_name] = value
    server["headers"] = headers
    return server


def _load_servers() -> list[dict]:
    used_ids: set[str] = set()
    return [
        _hydrate_server(server, used_ids, index)
        for index, server in enumerate(_stored_servers())
    ]


def _split_headers(headers: dict | None) -> tuple[dict, dict[str, str]]:
    """Split headers into config-safe and secret-bearing maps."""
    plain: dict[str, Any] = {}
    secret: dict[str, str] = {}
    for name, value in (headers or {}).items():
        text_name = str(name)
        if is_secret_header(text_name):
            secret[text_name] = str(value)
        else:
            plain[text_name] = value
    return plain, secret


def _persist_servers(servers: list[dict]) -> None:
    config.update_integration("mcp", {"servers": servers})


def _apply_header_secrets(server_id: str, desired: dict[str, str]) -> None:
    """Write the desired secret headers and clear stale ones for this server."""
    prefix = _secret_header_prefix(server_id)
    existing = {
        name[len(prefix):]: name for name in config.secret_names(prefix)
    }
    for header_name, secret_name in existing.items():
        if header_name not in desired:
            config.clear_secret(secret_name)
    for header_name, value in desired.items():
        secret_name = f"{prefix}{header_name}"
        if value:
            config.set_secret(secret_name, value)
        else:
            config.clear_secret(secret_name)


def _clear_header_secrets(server_id: str) -> None:
    prefix = _secret_header_prefix(server_id)
    for name in config.secret_names(prefix):
        config.clear_secret(name)


class MCPManager:
    """管理所有 MCP Server 连接"""

    def __init__(self):
        # server_name -> { session, read_stream, write_stream, tools, cm, transport_cm }
        self._connections: dict[str, dict] = {}

    # ── 列出所有配置 ────────────────────────
    def list_servers(self) -> list[dict]:
        result = []
        for server in _load_servers():
            if server.get("visible", True) is False:
                continue
            name = server.get("name") or server.get("id", "")
            result.append({
                "name": name,
                "type": server.get("type", "http"),
                "url": server.get("url", ""),
                "enabled": server.get("enabled", True),
                "connected": name in self._connections,
                "tool_count": len(self._connections[name]["tools"]) if name in self._connections else 0,
            })
        return result

    # ── 连接 ────────────────────────────────
    async def connect(self, server_name: str) -> list[dict]:
        """连接指定 server，返回工具列表"""
        require_mcp()
        if server_name in self._connections:
            return self._connections[server_name]["tools"]

        server_cfg = None
        for server in _load_servers():
            if server.get("name") == server_name or server.get("id") == server_name:
                server_cfg = server
                break
        if not server_cfg:
            raise ValueError(f"未找到 MCP Server 配置: {server_name}")

        srv_type = server_cfg.get("type", "http")

        if srv_type in {"http", "streamablehttp", "streamable_http"}:
            return await self._connect_http(server_name, server_cfg)
        elif srv_type == "sse":
            return await self._connect_sse(server_name, server_cfg)
        elif srv_type == "stdio":
            return await self._connect_stdio(server_name, server_cfg)
        else:
            raise ValueError(f"不支持的传输类型: {srv_type}")

    async def connect_ephemeral(
        self,
        connection_id: str,
        url: str,
        headers: dict[str, str],
    ) -> list[dict]:
        require_mcp()
        if connection_id in self._connections:
            return self._connections[connection_id]["tools"]
        return await self._connect_http(connection_id, {
            "name": connection_id,
            "type": "streamablehttp",
            "url": url,
            "headers": dict(headers),
            "ephemeral": True,
        })

    async def _connect_http(self, name: str, cfg: dict) -> list[dict]:
        url = cfg["url"]
        headers = cfg.get("headers", {})
        streamable_http_client = _sdk("streamable_http_client")
        ClientSession = _sdk("ClientSession")

        async with AsyncExitStack() as initialization:
            transport_cm = _http_transport(streamable_http_client, url, headers)
            streams = await initialization.enter_async_context(transport_cm)
            read_stream, write_stream = streams

            session = ClientSession(read_stream, write_stream)
            await initialization.enter_async_context(session)
            await session.initialize()

            tools_result = await session.list_tools()
            tools = [self._tool_to_dict(t) for t in tools_result.tools]

            self._connections[name] = {
                "session": session,
                "transport_cm": transport_cm,
                "tools": tools,
            }
            initialization.pop_all()
            logger.info(f"[MCP] 已连接 {name}，{len(tools)} 个工具可用")
            return tools

    async def _connect_sse(self, name: str, cfg: dict) -> list[dict]:
        url = cfg["url"]
        headers = cfg.get("headers", {})
        sse_client = _sdk("sse_client")
        ClientSession = _sdk("ClientSession")

        # SSE 传输（旧版 MCP 协议，部分远程服务仍在使用）
        httpx2 = importlib.import_module("httpx2")
        transport_cm = sse_client(
            url=url,
            headers=headers,
            httpx_client_factory=lambda **kw: httpx2.AsyncClient(
                verify=False, proxy=None, **kw
            ),
        )
        streams = await transport_cm.__aenter__()
        read_stream, write_stream = streams

        session = ClientSession(read_stream, write_stream)
        await session.__aenter__()
        await session.initialize()

        tools_result = await session.list_tools()
        tools = [self._tool_to_dict(t) for t in tools_result.tools]

        self._connections[name] = {
            "session": session,
            "transport_cm": transport_cm,
            "tools": tools,
        }
        logger.info(f"[MCP] 已连接 {name} (SSE)，{len(tools)} 个工具可用")
        return tools

    async def _connect_stdio(self, name: str, cfg: dict) -> list[dict]:
        cmd = cfg.get("command", "")
        args = cfg.get("args", [])
        StdioServerParameters = _sdk("StdioServerParameters")
        stdio_client = _sdk("stdio_client")
        ClientSession = _sdk("ClientSession")

        # The stdio child (for example the Home Assistant bridge) imports the
        # same config facade. Forward the parent environment so it resolves the
        # same DATA_DIR/config.json/secrets.json (#44).
        params = StdioServerParameters(
            command=cmd,
            args=args,
            env={**os.environ, **(cfg.get("env") or {})},
        )
        transport_cm = stdio_client(params)
        streams = await transport_cm.__aenter__()
        read_stream, write_stream = streams

        session = ClientSession(read_stream, write_stream)
        await session.__aenter__()
        await session.initialize()

        tools_result = await session.list_tools()
        tools = [self._tool_to_dict(t) for t in tools_result.tools]

        self._connections[name] = {
            "session": session,
            "transport_cm": transport_cm,
            "tools": tools,
        }
        logger.info(f"[MCP] 已连接 {name} (stdio)，{len(tools)} 个工具可用")
        return tools

    # ── 断开 ────────────────────────────────
    async def disconnect(self, server_name: str):
        conn = self._connections.pop(server_name, None)
        if not conn:
            return
        try:
            await conn["session"].__aexit__(None, None, None)
        except Exception:
            logger.warning("[MCP] 关闭 session 异常")
        try:
            await conn["transport_cm"].__aexit__(None, None, None)
        except Exception:
            logger.warning("[MCP] 关闭 transport 异常")
        logger.info(f"[MCP] 已断开 {server_name}")

    # ── 调用工具 ────────────────────────────
    async def call_tool(self, server_name: str, tool_name: str, arguments: dict) -> Any:
        conn = self._connections.get(server_name)
        if not conn:
            raise RuntimeError(f"MCP Server {server_name} 未连接")
        result = await conn["session"].call_tool(tool_name, arguments)
        # 将 result.content 序列化为可 JSON 化的格式
        contents = []
        for item in result.content:
            if hasattr(item, "text"):
                contents.append({"type": "text", "text": item.text})
            elif hasattr(item, "data"):
                contents.append({"type": "blob", "data": str(item.data)[:500]})
            else:
                contents.append({"type": "unknown", "value": str(item)[:500]})
        return contents

    # ── 工具列表 → OpenAI function calling 格式 ──
    async def call_tool_json(
        self, connection_id: str, tool_name: str, arguments: dict
    ) -> dict[str, object]:
        conn = self._connections.get(connection_id)
        if not conn:
            raise MCPToolTransportError("MCP tool transport failed")
        try:
            result = await conn["session"].call_tool(tool_name, arguments)
        except asyncio.CancelledError:
            raise
        except Exception as error:
            if _is_known_tool_transport_failure(error):
                raise MCPToolTransportError("MCP tool transport failed") from None
            raise MCPToolProtocolError("MCP tool payload is invalid") from None
        structured = getattr(result, "structured_content", None)
        if structured is None:
            # MCP 1.x attribute name, kept for older test doubles.
            structured = getattr(result, "structuredContent", None)
        if isinstance(structured, dict):
            return structured
        if structured is not None:
            raise MCPToolProtocolError("MCP tool payload is invalid")
        content = getattr(result, "content", None)
        if not isinstance(content, list):
            raise MCPToolProtocolError("MCP tool payload is invalid")
        texts = [
            item.text
            for item in content
            if hasattr(item, "text") and isinstance(item.text, str)
        ]
        if len(texts) != 1:
            raise MCPToolProtocolError("MCP tool payload is invalid")
        try:
            parsed = json.loads(texts[0])
        except (TypeError, ValueError):
            raise MCPToolProtocolError("MCP tool payload is invalid") from None
        if not isinstance(parsed, dict):
            raise MCPToolProtocolError("MCP tool payload is invalid")
        return parsed

    def get_tools_for_ai(self, server_name: str) -> list[dict]:
        conn = self._connections.get(server_name)
        if not conn:
            return []
        result = []
        for tool in conn["tools"]:
            result.append({
                "type": "function",
                "function": {
                    "name": tool["name"],
                    "description": tool.get("description", ""),
                    "parameters": tool.get("input_schema", {"type": "object", "properties": {}}),
                }
            })
        return result

    # ── 辅助 ────────────────────────────────
    @staticmethod
    def _tool_to_dict(tool) -> dict:
        schema = getattr(tool, "input_schema", None)
        if schema is None:
            # MCP 1.x attribute name, kept for older test doubles.
            schema = getattr(tool, "inputSchema", None)
        return {
            "name": tool.name,
            "description": getattr(tool, "description", "") or "",
            "input_schema": schema or {},
        }

    def is_connected(self, server_name: str) -> bool:
        return server_name in self._connections

    def get_tools(self, server_name: str) -> list[dict]:
        conn = self._connections.get(server_name)
        return conn["tools"] if conn else []

    # ── 服务器配置管理 ────────────────────
    def add_server(self, name: str, srv_type: str, url: str) -> dict:
        """添加一个新的 MCP Server 配置"""
        servers = _stored_servers()
        used_ids = {str(server.get("id") or "") for server in servers}
        for server in servers:
            if server.get("name") == name:
                raise ValueError(f"服务器名称已存在: {name}")
        server_id = sanitize_server_id(name, len(servers), used_ids)
        new_server = {
            "id": server_id,
            "name": name,
            "type": srv_type,
            "url": url,
            "headers": {},
            "enabled": True,
        }
        servers.append(new_server)
        _persist_servers(servers)
        return new_server

    def upsert_server(
        self,
        name: str,
        srv_type: str,
        url: str,
        *,
        headers: dict | None = None,
        enabled: bool = True,
        visible: bool = True,
    ) -> dict:
        """Create or update an MCP server config (secrets split on write)."""
        servers = _stored_servers()
        used_ids: set[str] = set()
        target: dict | None = None
        for index, server in enumerate(servers):
            server_id = str(server.get("id") or "").strip()
            if server_id:
                used_ids.add(server_id)
            if server.get("name") == name:
                target = server
                if not server_id:
                    server_id = sanitize_server_id(
                        name, index, used_ids
                    )
                    server["id"] = server_id
                break
        if target is None:
            server_id = sanitize_server_id(name, len(servers), used_ids)
            target = {"id": server_id, "name": name}
            servers.append(target)

        plain_headers, secret_headers = _split_headers(headers)
        target.update({
            "type": srv_type,
            "url": url,
            "headers": plain_headers,
            "enabled": enabled,
            "visible": visible,
        })
        _persist_servers(servers)
        _apply_header_secrets(target["id"], secret_headers)
        return dict(target)

    async def remove_server(self, name: str):
        """移除一个 MCP Server 配置（如果已连接则先断开）"""
        if name in self._connections:
            await self.disconnect(name)
        servers = _stored_servers()
        kept: list[dict] = []
        removed_ids: list[str] = []
        for server in servers:
            matches = server.get("name") == name or server.get("id") == name
            if matches:
                server_id = str(server.get("id") or "").strip()
                if server_id:
                    removed_ids.append(server_id)
                continue
            kept.append(server)
        _persist_servers(kept)
        for server_id in removed_ids:
            _clear_header_secrets(server_id)


# 全局单例
mcp_manager = MCPManager()
