import importlib
import inspect
import unittest
from unittest.mock import patch

import camera


def _definition_module(fn):
    """The module that actually defines ``fn`` (re-exports are not patch points)."""
    return importlib.import_module(fn.__module__)


class CameraConnorRuntimeTests(unittest.TestCase):
    def test_sentinel_wakeup_resolves_configured_connor_model(self):
        loader = getattr(camera, "_load_connor_model_resolver", None)
        self.assertTrue(callable(loader), "Connor sentinel model resolver loader is missing")

        resolve_model = loader()
        module = _definition_module(resolve_model)
        catalog = {
            "Codex-Sol": {"provider": "codex_cli", "model": "gpt-5.6-sol"},
        }
        with (
            patch.object(module, "model_catalog_entries", return_value=catalog),
            patch.object(module, "load_chatroom_config", return_value={"connor_model": "Codex-Sol"}),
        ):
            self.assertEqual(resolve_model(None), "Codex-Sol")

    def test_sentinel_runtime_depends_on_stable_service_not_routes_chatroom(self):
        source = inspect.getsource(camera._load_connor_model_resolver)

        self.assertNotIn("routes.chatroom", source)
        self.assertIn("services.connor", source)


if __name__ == "__main__":
    unittest.main()
