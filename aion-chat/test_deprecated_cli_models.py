import sys
import unittest
from pathlib import Path
from unittest.mock import patch


ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import config
from routes import date_theater as date_theater_routes
from routes import settings


class DeprecatedCliModelTests(unittest.IsolatedAsyncioTestCase):
    async def test_model_list_hides_retired_cli_routes_and_allows_new_antigravity(self):
        merged = dict(config.visible_models())
        merged["AGY ACP · Test"] = {"provider": "antigravity_acp", "model": "gemini-test-high"}
        with patch.object(
            settings, "visible_models", return_value=iter(merged.items())
        ), patch("antigravity_cli.catalog_due", return_value=False):
            rows = await settings.list_models()

        providers = {row["provider"] for row in rows}
        keys = {row["key"] for row in rows}
        self.assertNotIn("gemini_cli", providers)
        self.assertIn("antigravity_acp", providers)
        self.assertNotIn("CLI-3.1pro", keys)
        self.assertNotIn("AGY-3.1pro", keys)

    async def test_date_theater_model_rows_hide_deprecated_cli_routes(self):
        merged = dict(config.visible_models())
        merged["AGY ACP · Test"] = {"provider": "antigravity_acp", "model": "gemini-test-high"}
        with patch.object(
            date_theater_routes, "visible_models", return_value=iter(merged.items())
        ):
            rows = date_theater_routes._model_rows()

        providers = {row["provider"] for row in rows}
        keys = {row["key"] for row in rows}
        self.assertNotIn("gemini_cli", providers)
        self.assertIn("antigravity_acp", providers)
        self.assertNotIn("CLI-3.1pro", keys)
        self.assertNotIn("AGY-3.1pro", keys)

    async def test_date_theater_resolves_deprecated_locked_model_to_visible_model(self):
        visible = [
            ("Visible", {"provider": "custom_openai", "model": "safe", "vision": False}),
        ]
        with patch.object(
            date_theater_routes, "visible_models", return_value=iter(visible)
        ), patch("routes.date_theater.load_chatroom_config", return_value={"aion_model": ""}):
            resolved = date_theater_routes._resolve_model("", {"model_locked": True, "model": "CLI-3.1pro"})

        self.assertEqual(resolved, "Visible")


class ModelResolutionTests(unittest.TestCase):
    # The bare "Codex" route and its gpt-5.5 default were replaced by the
    # explicit Sol tiers; older Sol/Luna aliases stay retired. This is catalog
    # drift, not an environment dependency, so it stays in the default suite.
    def test_codex_catalog_uses_current_sol_tiers_and_retires_older_names(self):
        self.assertEqual(config.BUILTIN_MODELS["Codex-5.6-Sol"]["provider"], "codex_cli")
        self.assertEqual(config.BUILTIN_MODELS["Codex-5.6-Sol"]["model"], "gpt-5.6-sol")
        self.assertEqual(config.BUILTIN_MODELS["Codex-6.1-Sol"]["model"], "gpt-6.1-sol")
        self.assertEqual(config.BUILTIN_MODELS["Codex-6.2-Sol"]["model"], "gpt-6.2-sol")
        self.assertNotIn("Codex", config.BUILTIN_MODELS)
        self.assertNotIn("Codex-Sol", config.BUILTIN_MODELS)
        self.assertNotIn("Codex-Luna", config.BUILTIN_MODELS)

    def test_deprecated_cli_model_resolves_to_visible_model(self):
        resolved = config.resolve_model_key("CLI-3.1pro")
        self.assertNotEqual(resolved, "CLI-3.1pro")
        self.assertFalse(config.is_model_deprecated(resolved))


if __name__ == "__main__":
    unittest.main()
