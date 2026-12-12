import importlib
import unittest
from unittest.mock import patch

import schedule


def _definition_module(fn):
    """The module that actually defines ``fn`` (re-exports are not patch points)."""
    return importlib.import_module(fn.__module__)


class ScheduleConnorRuntimeTests(unittest.TestCase):
    def test_background_wakeups_resolve_connor_stream_behaviorally(self):
        loader = getattr(schedule, "_load_connor_stream_runtime", None)
        self.assertTrue(callable(loader), "Connor background runtime loader is missing")

        resolve_model, stream_model, load_config = loader()

        self.assertEqual(load_config.__module__, "chatroom")
        self.assertIs(
            _definition_module(stream_model),
            _definition_module(resolve_model),
        )

        module = _definition_module(resolve_model)
        catalog = {"Codex-Sol": {"provider": "codex_cli", "model": "gpt-5.6-sol"}}
        with (
            patch.object(module, "model_catalog_entries", return_value=catalog),
            patch.object(module, "load_chatroom_config", return_value={"connor_model": "Codex-Sol"}),
        ):
            self.assertEqual(resolve_model(None), "Codex-Sol")


if __name__ == "__main__":
    unittest.main()
