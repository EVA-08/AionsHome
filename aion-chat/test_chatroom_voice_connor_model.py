import importlib
import unittest
from unittest.mock import ANY, AsyncMock, MagicMock, patch

import services.chatroom_ai_turns as chatroom_turn_service
from routes.chatroom import ai_turns as chatroom_turn_routes
from services import connor as chatroom_routes


def _definition_module(fn):
    """The module that actually defines ``fn`` (re-exports are not patch points)."""
    return importlib.import_module(fn.__module__)


class ChatroomVoiceConnorModelTests(unittest.IsolatedAsyncioTestCase):
    async def test_group_reply_uses_saved_aion_model_over_stale_payload(self):
        reply = AsyncMock()
        with (
            patch.object(chatroom_turn_service, "_load_room_and_messages", new=AsyncMock(
                return_value=({"id": "room-1", "type": "group"}, []),
            )),
            patch.object(chatroom_turn_service, "load_chatroom_config", return_value={
                "aion_model": "group-model",
            }),
            patch.object(
                _definition_module(chatroom_turn_service._resolve_aion_chat_model),
                "load_chatroom_config",
                return_value={"aion_model": "group-model"},
            ),
            patch.object(chatroom_turn_service, "_reply_aion", new=reply),
            patch.object(chatroom_turn_service.cam, "reset_patrol_timer"),
        ):
            response = await chatroom_turn_routes.reply_once(
                "room-1",
                chatroom_turn_routes.ReplyOnceTrigger(speaker="aion", model="private-model"),
            )
            async for _chunk in response.body_iterator:
                pass

        reply.assert_awaited_once()
        self.assertEqual(reply.await_args.args[4], "group-model")

    async def _capture_voice_route_model(self, room_type: str) -> str:
        captured = []
        body = chatroom_turn_routes.MsgSend(
            content="语音转写",
            voice_attachments=[{
                "type": "voice",
                "url": "/uploads/voice.webm",
                "duration": 2.0,
                "transcript": "语音转写",
            }],
        )

        async def fake_save_msg(*args, **kwargs):
            return {"id": "user-voice", "duplicate": False}

        async def fake_load_room_and_messages(*args, **kwargs):
            return (
                {
                    "id": "room-voice",
                    "type": room_type,
                    "context_minutes": 30,
                },
                [{
                    "id": "user-voice",
                    "sender": "user",
                    "content": "语音转写",
                    "attachments": body.voice_attachments,
                }],
            )

        async def fake_private_reply(*args, connor_model_key, **kwargs):
            captured.append(connor_model_key)

        async def fake_group_replies(
            room_id,
            room,
            msgs,
            model_key,
            connor_model_key,
            queue,
            context_limit,
            **kwargs,
        ):
            captured.append(connor_model_key)

        with (
            patch.object(chatroom_turn_service, "_save_msg", new=fake_save_msg),
            patch.object(
                chatroom_turn_service,
                "_load_room_and_messages",
                new=fake_load_room_and_messages,
            ),
            patch.object(
                chatroom_turn_service,
                "record_chatroom_active",
                new=AsyncMock(),
            ),
            patch.object(
                chatroom_turn_service,
                "load_chatroom_config",
                return_value={
                    "connor_model": "Codex-Sol",
                    "reply_order": "random",
                },
            ),
            patch.object(
                _definition_module(chatroom_turn_service._resolve_connor_chat_model),
                "load_chatroom_config",
                return_value={"connor_model": "Codex-Sol"},
            ),
            patch.object(
                _definition_module(chatroom_turn_service._resolve_connor_chat_model),
                "model_catalog_entries",
                return_value={"Codex-Sol": {"provider": "codex_cli"}},
            ),
            patch.object(
                chatroom_turn_service,
                "_generate_connor_reply",
                new=fake_private_reply,
            ),
            patch.object(
                chatroom_turn_service,
                "_generate_group_replies",
                new=fake_group_replies,
            ),
            patch.object(chatroom_turn_service.cam, "reset_patrol_timer"),
        ):
            response = await chatroom_turn_routes.send_message("room-voice", body)
            async for _chunk in response.body_iterator:
                pass

        self.assertEqual(captured, ["Codex-Sol"])
        return captured[0]

    async def test_group_voice_uses_configured_connor_model_when_payload_omits_it(self):
        await self._capture_voice_route_model("group")

    async def test_private_voice_uses_configured_connor_model_when_payload_omits_it(self):
        await self._capture_voice_route_model("connor_1v1")

    def test_removed_legacy_codex_alias_falls_back_to_configured_model(self):
        resolver_module = _definition_module(chatroom_routes._resolve_connor_model)
        with (
            patch.object(
                resolver_module,
                "model_catalog_entries",
                return_value={"Codex-Sol": {"provider": "codex_cli", "model": "gpt-5.6-sol"}},
            ),
            patch.object(
                resolver_module,
                "load_chatroom_config",
                return_value={"connor_model": "Codex-Sol"},
            ),
        ):
            resolved = chatroom_routes._resolve_connor_model("Codex")

        self.assertEqual(resolved, "Codex-Sol")

    def test_removed_legacy_codex_config_falls_back_to_operator_default(self):
        resolver_module = _definition_module(chatroom_routes._resolve_connor_model)
        with (
            patch.object(
                resolver_module,
                "model_catalog_entries",
                return_value={"Codex-Sol": {"provider": "codex_cli", "model": "gpt-5.6-sol"}},
            ),
            patch.object(
                resolver_module,
                "load_chatroom_config",
                return_value={"connor_model": "Codex"},
            ),
            patch.object(resolver_module, "default_model_key", return_value="Grok-4.7"),
        ):
            resolved = chatroom_routes._resolve_connor_model(None)

        self.assertEqual(resolved, "Grok-4.7")

    # ── Characterization: model-key resolution (Aion) ──────────────────────

    def test_aion_model_prefers_group_config_over_payload(self):
        resolver = chatroom_routes._resolve_aion_model
        resolver_module = _definition_module(resolver)
        with (
            patch.object(
                resolver_module,
                "load_chatroom_config",
                return_value={"aion_model": " group-model "},
            ),
            patch.object(resolver_module, "default_model_key", return_value="default-model"),
        ):
            self.assertEqual(resolver("payload-model"), "group-model")
            self.assertEqual(resolver(None), "group-model")

    def test_aion_model_falls_back_to_payload_then_default(self):
        resolver = chatroom_routes._resolve_aion_model
        resolver_module = _definition_module(resolver)
        with (
            patch.object(resolver_module, "load_chatroom_config", return_value={"aion_model": ""}),
            patch.object(resolver_module, "default_model_key", return_value="default-model"),
        ):
            self.assertEqual(resolver(" payload-model "), "payload-model")
            self.assertEqual(resolver(""), "default-model")
            self.assertEqual(resolver(None), "default-model")

    # ── Characterization: model-key resolution (Connor) ────────────────────

    def test_connor_model_prefers_explicit_non_codex_request(self):
        resolver = chatroom_routes._resolve_connor_model
        resolver_module = _definition_module(resolver)
        with (
            patch.object(resolver_module, "model_catalog_entries", return_value={}),
            patch.object(
                resolver_module,
                "load_chatroom_config",
                return_value={"connor_model": "configured-model"},
            ),
        ):
            self.assertEqual(resolver(" requested-model "), "requested-model")

    def test_connor_model_prefers_configured_catalog_entry(self):
        resolver = chatroom_routes._resolve_connor_model
        resolver_module = _definition_module(resolver)
        catalog = {"Codex-Sol": {"provider": "codex_cli", "model": "gpt-5.6-sol"}}
        with (
            patch.object(resolver_module, "model_catalog_entries", return_value=catalog),
            patch.object(
                resolver_module,
                "load_chatroom_config",
                return_value={"connor_model": "Codex-Sol"},
            ),
        ):
            self.assertEqual(resolver(None), "Codex-Sol")

    def test_connor_model_keeps_configured_unknown_non_codex_key(self):
        resolver = chatroom_routes._resolve_connor_model
        resolver_module = _definition_module(resolver)
        with (
            patch.object(resolver_module, "model_catalog_entries", return_value={}),
            patch.object(
                resolver_module,
                "load_chatroom_config",
                return_value={"connor_model": "Legacy-Model"},
            ),
        ):
            self.assertEqual(resolver(None), "Legacy-Model")

    def test_connor_model_falls_back_to_operator_default_not_codex(self):
        resolver = chatroom_routes._resolve_connor_model
        resolver_module = _definition_module(resolver)
        catalog = {
            "Other-Provider": {"provider": "gemini", "model": "x"},
            "Codex-Sol": {"provider": "codex_cli", "model": "gpt-5.6-sol"},
            "Codex-Second": {"provider": "codex_cli", "model": "gpt-5.6-second"},
        }
        with (
            patch.object(resolver_module, "model_catalog_entries", return_value=catalog),
            patch.object(
                resolver_module,
                "load_chatroom_config",
                return_value={"connor_model": "Codex"},
            ),
            patch.object(resolver_module, "default_model_key", return_value="Grok-4.7"),
        ):
            self.assertEqual(resolver(None), "Grok-4.7")

    def test_connor_model_defaults_to_operator_default_without_codex(self):
        resolver = chatroom_routes._resolve_connor_model
        resolver_module = _definition_module(resolver)
        with (
            patch.object(
                resolver_module,
                "model_catalog_entries",
                return_value={"Other-Provider": {"provider": "gemini", "model": "x"}},
            ),
            patch.object(resolver_module, "load_chatroom_config", return_value={"connor_model": ""}),
            patch.object(resolver_module, "default_model_key", return_value="Grok-4.7"),
        ):
            self.assertEqual(resolver(None), "Grok-4.7")

    def test_connor_model_keeps_explicit_codex_when_catalog_contains_it(self):
        resolver = chatroom_routes._resolve_connor_model
        resolver_module = _definition_module(resolver)
        with (
            patch.object(
                resolver_module,
                "model_catalog_entries",
                return_value={"Codex": {"provider": "codex_cli"}},
            ),
            patch.object(resolver_module, "load_chatroom_config", return_value={}),
        ):
            self.assertEqual(resolver("Codex"), "Codex")

    # ── Characterization: random pool + vision requirement ─────────────────

    def test_aion_chat_model_reports_random_pool_selection_and_vision(self):
        resolver = chatroom_routes._resolve_aion_chat_model
        resolver_module = _definition_module(resolver)
        pool = {"Pool-A1": {"provider": "gemini", "vision": True}}
        picker = MagicMock(return_value="Pool-A1")
        with (
            patch.object(resolver_module, "pick_random_model_from_pool", new=picker),
            patch.object(resolver_module, "model_catalog_entries", return_value=pool),
            patch.object(resolver_module, "load_chatroom_config", return_value={"aion_model": ""}),
        ):
            self.assertEqual(
                resolver("fixed-aion", allow_random=True, require_vision=True),
                ("Pool-A1", True),
            )

        picker.assert_called_once_with(
            "aion",
            ANY,
            available_models=pool,
            require_vision=True,
        )

    def test_aion_chat_model_skips_random_pool_when_disabled(self):
        resolver = chatroom_routes._resolve_aion_chat_model
        resolver_module = _definition_module(resolver)
        with (
            patch.object(resolver_module, "pick_random_model_from_pool") as picker,
            patch.object(resolver_module, "load_chatroom_config", return_value={"aion_model": ""}),
        ):
            self.assertEqual(resolver("fixed-aion", allow_random=False), ("fixed-aion", False))

        picker.assert_not_called()

    def test_connor_chat_model_reports_random_pool_selection_and_vision(self):
        resolver = chatroom_routes._resolve_connor_chat_model
        resolver_module = _definition_module(resolver)
        picker = MagicMock(return_value="Pool-C1")
        with (
            patch.object(resolver_module, "pick_random_model_from_pool", new=picker),
            patch.object(resolver_module, "model_catalog_entries", return_value={}),
            patch.object(resolver_module, "load_chatroom_config", return_value={}),
        ):
            self.assertEqual(
                resolver("fixed-connor", allow_random=True, require_vision=True),
                ("Pool-C1", True),
            )

        picker.assert_called_once_with(
            "connor",
            ANY,
            available_models={},
            require_vision=True,
        )

    def test_connor_chat_model_skips_random_pool_when_disabled(self):
        resolver = chatroom_routes._resolve_connor_chat_model
        resolver_module = _definition_module(resolver)
        with (
            patch.object(resolver_module, "pick_random_model_from_pool") as picker,
            patch.object(resolver_module, "load_chatroom_config", return_value={}),
        ):
            self.assertEqual(resolver("fixed-connor", allow_random=False), ("fixed-connor", False))

        picker.assert_not_called()


if __name__ == "__main__":
    unittest.main()
