"""MiniMax extra custom voice list persistence, validation, and catalog output tests."""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import config
from routes import settings


class MiniMaxExtraVoiceTests(unittest.IsolatedAsyncioTestCase):
    async def test_tts_voice_list_includes_extra_minimax_voices_and_dedupes(self):
        configured = {
            "minimax_aion_voice_id": "AionClone001",
            "minimax_connor_voice_id": "ConnorClone001",
            "minimax_extra_voices": [
                {"name": "温柔旁白", "voice_id": "NarratorVoice01"},
                {"name": "", "voice_id": "UnnamedExtra02"},
                {"name": "重复Aion", "voice_id": "AionClone001"},
                {"name": "重复扩展", "voice_id": "NarratorVoice01"},
            ],
            "edge_tts_favorites": [],
        }
        with patch.object(settings, "SETTINGS", configured), \
             patch.object(settings, "get_key", side_effect=lambda p: "plan-key" if p == "minimax" else ""), \
             patch.object(settings.config, "integration_enabled", return_value=True), \
             patch("chatroom.get_chatroom_names", return_value=("用户", "Aion", "Connor")):
            result = await settings.tts_voice_list()

        voices = result["voices"]
        self.assertEqual(
            [v["uri"] for v in voices],
            [
                "minimax:AionClone001",
                "minimax:ConnorClone001",
                "minimax:NarratorVoice01",
                "minimax:UnnamedExtra02",
            ],
        )
        self.assertEqual(voices[0]["customName"], "Aion · 克隆音色")
        self.assertEqual(voices[1]["customName"], "Connor · 克隆音色")
        self.assertEqual(voices[2]["customName"], "温柔旁白")
        self.assertEqual(voices[3]["customName"], "UnnamedExtra02")

        # Without minimax key, none of the minimax voices appear.
        configured["minimax_extra_voices"] = []
        with patch.object(settings, "SETTINGS", configured), \
             patch.object(settings, "get_key", return_value=""), \
             patch.object(settings.config, "integration_enabled", return_value=False):
            no_key_res = await settings.tts_voice_list()
        self.assertEqual(no_key_res["voices"], [])

    async def test_update_settings_validates_dedupes_and_preserves_extra_voices(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            with patch.object(config, "DATA_DIR", root), \
                    patch.object(config, "CONFIG_PATH", root / "config.json"), \
                    patch.object(config, "SECRETS_PATH", root / "secrets.json"), \
                    patch.object(config, "SETTINGS_PATH", root / "settings.json"):
                result = await settings.update_settings(settings.SettingsUpdate(
                    minimax_tts_key="plan-key",
                    minimax_extra_voices=[
                        {"name": "  ", "voice_id": ""},
                        {"name": " 旁白音 ", "voice_id": "ExtraVoice001"},
                        {"name": "重复项", "voice_id": "ExtraVoice001"},
                        {"name": "", "voice_id": "ExtraVoice002"},
                    ],
                ))
                self.assertTrue(result["ok"])
                flat = config.config_snapshot_flat()
                self.assertEqual(
                    flat["minimax_extra_voices"],
                    [
                        {"name": "旁白音", "voice_id": "ExtraVoice001"},
                        {"name": "", "voice_id": "ExtraVoice002"},
                    ],
                )

                # Omitting minimax_extra_voices preserves saved list.
                await settings.update_settings(settings.SettingsUpdate(minimax_tts_model="speech-2.8-hd"))
                self.assertEqual(len(config.config_snapshot_flat()["minimax_extra_voices"]), 2)

                # Name without voice_id -> 400 and preserves previous value.
                with self.assertRaises(settings.HTTPException) as ctx_empty:
                    await settings.update_settings(
                        settings.SettingsUpdate(minimax_extra_voices=[{"name": "缺ID", "voice_id": ""}])
                    )
                self.assertEqual(ctx_empty.exception.status_code, 400)
                self.assertEqual(len(config.config_snapshot_flat()["minimax_extra_voices"]), 2)

                # Invalid voice_id format -> 400 and preserves previous value.
                with self.assertRaises(settings.HTTPException) as ctx_bad:
                    await settings.update_settings(
                        settings.SettingsUpdate(minimax_extra_voices=[{"name": "非法", "voice_id": "123"}])
                    )
                self.assertEqual(ctx_bad.exception.status_code, 400)
                self.assertEqual(len(config.config_snapshot_flat()["minimax_extra_voices"]), 2)
        config.reload_settings()

    async def test_get_settings_returns_normalized_minimax_extra_voices(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            with patch.object(config, "DATA_DIR", root), \
                    patch.object(config, "CONFIG_PATH", root / "config.json"), \
                    patch.object(config, "SECRETS_PATH", root / "secrets.json"), \
                    patch.object(config, "SETTINGS_PATH", root / "settings.json"):
                config.apply_settings({
                    "minimax_extra_voices": [
                        {"name": "角色三", "voice_id": "ThirdRole001"},
                        {"name": "坏数据", "voice_id": "bad"},
                    ]
                })
                res = await settings.get_settings()

        self.assertEqual(
            res["minimax_extra_voices"],
            [{"name": "角色三", "voice_id": "ThirdRole001"}],
        )
        config.reload_settings()


if __name__ == "__main__":
    unittest.main()
