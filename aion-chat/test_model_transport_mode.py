import unittest
from unittest.mock import patch

import config
from config import resolve_model_transport_mode
from routes import settings as settings_routes


class ModelTransportModeTest(unittest.TestCase):
    def test_default_model_is_a_visible_builtin(self):
        visible_keys = {key for key, _cfg in config.iter_visible_models()}
        self.assertIn(config.DEFAULT_MODEL, visible_keys)
        self.assertIn(config.DEFAULT_MODEL, config.BUILTIN_MODELS)

    def test_seeky_default_model_shares_the_default_model(self):
        from routes.seeky import DEFAULT_SEEKY_MODEL

        self.assertEqual(DEFAULT_SEEKY_MODEL, config.DEFAULT_MODEL)

    def test_settings_schema_drops_retired_transport_modes(self):
        self.assertNotIn(
            "model_transport_modes",
            settings_routes.SettingsUpdate.model_fields,
        )

    def test_codex_6_1_sol_is_visible_with_safe_live_transport(self):
        self.assertEqual(
            config.BUILTIN_MODELS["Codex-6.1-Sol"],
            {
                "provider": "codex_cli",
                "model": "gpt-6.1-sol",
                "vision": True,
                "transport_mode": "safe_live",
            },
        )
        self.assertIn("Codex-6.1-Sol", dict(config.iter_visible_models()))
        self.assertEqual(resolve_model_transport_mode("Codex-6.1-Sol"), "safe_live")

    def test_renamed_codex_sol_is_registered_as_a_safe_live_codex_pipeline(self):
        self.assertEqual(
            config.BUILTIN_MODELS["Codex-5.6-Sol"],
            {
                "provider": "codex_cli",
                "model": "gpt-5.6-sol",
                "vision": True,
                "transport_mode": "safe_live",
            },
        )
        self.assertIn("Codex-5.6-Sol", dict(config.iter_visible_models()))
        self.assertEqual(resolve_model_transport_mode("Codex-5.6-Sol"), "safe_live")

    def test_unknown_model_resolves_to_safe_live(self):
        self.assertEqual(resolve_model_transport_mode("missing"), "safe_live")

    def test_stable_aion_models_have_safe_live_defaults(self):
        with patch.dict("config.MODELS", {
            "3.8Vertex": {"provider": "custom_openai"},
            "官Gem3.8flash": {"provider": "gemini"},
        }):
            self.assertEqual(resolve_model_transport_mode("3.8Vertex"), "safe_live")
            self.assertEqual(resolve_model_transport_mode("官Gem3.8flash"), "safe_live")


class ModelTransportSettingsApiTest(unittest.IsolatedAsyncioTestCase):
    async def test_model_list_exposes_resolved_transport_mode(self):
        with patch.object(
            settings_routes,
            "iter_visible_models",
            return_value=iter([
                ("Codex-5.6-Sol", {"provider": "codex_cli"}),
                ("relay", {"provider": "custom_openai"}),
            ]),
        ), patch.dict(config.MODELS, {"relay": {"provider": "custom_openai"}}        ), patch.object(settings_routes.antigravity_cli, "catalog_due", return_value=False):
            rows = await settings_routes.list_models()

        self.assertEqual(
            {row["key"]: row["transport_mode"] for row in rows},
            {"Codex-5.6-Sol": "safe_live", "relay": "safe_live"},
        )
        self.assertEqual(
            {row["key"]: row["supports_safe_live"] for row in rows},
            {"Codex-5.6-Sol": True, "relay": True},
        )


if __name__ == "__main__":
    unittest.main()
