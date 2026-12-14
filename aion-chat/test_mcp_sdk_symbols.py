"""The MCP SDK surface used by ``mcp_client`` must match the installed version.

The client resolves SDK symbols lazily so a core-only installation can import
it. This smoke test catches an SDK rename before the failure shows up only in
the Lounge or the Taobao bridge.
"""

import pytest

pytest.importorskip("mcp")

import mcp_client


def test_every_lazy_sdk_symbol_resolves():
    resolved = {
        name: mcp_client._sdk(name) for name in mcp_client._MCP_SDK_SYMBOLS
    }
    missing = [name for name, value in resolved.items() if value is None]
    assert not missing, missing


def test_transport_error_types_include_httpx2_when_installed():
    httpx2 = pytest.importorskip("httpx2")
    assert httpx2.TimeoutException in mcp_client._transport_error_types()
