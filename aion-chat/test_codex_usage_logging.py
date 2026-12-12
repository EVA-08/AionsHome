import importlib
import sys
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch


ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from routes.chatroom import legacy as chatroom_routes


def _definition_module(fn):
    """The module that actually defines ``fn`` (re-exports are not patch points)."""
    return importlib.import_module(fn.__module__)


class ConnorCodexUsageForwardingTests(unittest.IsolatedAsyncioTestCase):
    async def test_connor_codex_stream_passes_usage_meta_to_cli_call(self):
        seen = {}

        async def fake_stream_connor_cli(*, messages, meta=None):
            seen["messages"] = messages
            seen["meta"] = meta
            if meta is not None:
                meta["prompt_tokens"] = 3
            yield "ok"

        messages = [{"role": "user", "content": "hello"}]
        meta = {}
        stream = chatroom_routes._stream_connor_model
        stream_module = _definition_module(stream)

        with (
            patch.object(stream_module, "_resolve_connor_model", return_value="Codex"),
            patch.object(stream_module, "stream_connor_cli", new=fake_stream_connor_cli),
            patch.object(stream_module, "stream_ai", new=AsyncMock()) as unified,
        ):
            chunks = [chunk async for chunk in stream(messages, "Codex", meta)]

        self.assertEqual(chunks, ["ok"])
        self.assertIs(seen["messages"], messages)
        self.assertIs(seen["meta"], meta)
        self.assertEqual(meta["prompt_tokens"], 3)
        unified.assert_not_called()

    async def test_connor_custom_model_routes_through_unified_stream(self):
        seen = {}

        async def fake_stream_ai(messages, model_key, meta):
            seen["messages"] = messages
            seen["model_key"] = model_key
            seen["meta"] = meta
            yield "custom"

        messages = [{"role": "user", "content": "hello"}]
        stream = chatroom_routes._stream_connor_model
        stream_module = _definition_module(stream)

        with (
            patch.object(stream_module, "_resolve_connor_model", return_value="Custom-Model"),
            patch.object(stream_module, "stream_ai", new=fake_stream_ai),
            patch.object(stream_module, "stream_connor_cli", new=AsyncMock()) as cli,
        ):
            chunks = [chunk async for chunk in stream(messages, "Custom-Model", None)]

        self.assertEqual(chunks, ["custom"])
        self.assertIs(seen["messages"], messages)
        self.assertEqual(seen["model_key"], "Custom-Model")
        self.assertEqual(seen["meta"], {})
        cli.assert_not_called()


if __name__ == "__main__":
    unittest.main()
