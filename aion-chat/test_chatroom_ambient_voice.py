"""Characterization for chatroom ambient voice (ticket #89).

Ambient voice has an HTTP surface (listener claim/release, evaluate) plus a
background reply path.  These tests pin the observable contract before the code
moves out of ``routes.chatroom.legacy`` into the AI-turn service/route
submodules: listener lifecycle, trigger gates (listener, room type, cooldown),
forced wake, duplicate suppression and the reply notice/context text.

``state_module`` is the module that owns the ambient-voice state
(``services.chatroom_ambient_voice``); the HTTP endpoints delegate to it.
"""

from __future__ import annotations

import time
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from services import chatroom_ambient_voice as state_module


def _speech_events():
    now = time.time() * 1000
    return [{"kind": "speech", "start": now - 2000, "end": now - 1000, "text": "盐放多了"}]


def _enable_ambient(app_client):
    response = app_client.put("/api/chatroom/config", json={"ambient_voice_enabled": True})
    assert response.status_code == 200, response.text


def _claim(app_client, client_id="phone", **overrides):
    body = {"client_id": client_id, **overrides}
    return app_client.post("/api/chatroom/ambient-voice/claim", json=body)


def _group_room(app_client):
    response = app_client.post(
        "/api/chatroom/rooms", json={"title": "环境语音", "type": "group"}
    )
    assert response.status_code == 200, response.text
    return response.json()["id"]


def _evaluate(app_client, room_id, client_id="phone", **overrides):
    body = {
        "transcript": "我们今天去公园吧",
        "events": _speech_events(),
        "listener_client_id": client_id,
        "listener_source": "browser",
        "listener_label": "手机麦克风",
        **overrides,
    }
    return app_client.post(f"/api/chatroom/rooms/{room_id}/ambient-voice/evaluate", json=body)


def test_claim_requires_client_id(app_client):
    _enable_ambient(app_client)

    response = _claim(app_client, client_id="")

    assert response.status_code == 400
    assert response.json()["detail"] == "client_id is required"


def test_claim_is_refused_while_another_listener_holds_it_unless_takeover(app_client):
    _enable_ambient(app_client)

    with patch.object(state_module, "_AMBIENT_ACTIVE_LISTENER", {}):
        first = _claim(app_client, client_id="phone")
        assert first.status_code == 200
        assert first.json()["claimed"] is True

        active = app_client.get("/api/chatroom/ambient-voice/listener").json()
        assert active["listener"]["active"] is True
        assert active["listener"]["client_id"] == "phone"
        assert active["listener"]["ttl_seconds"] == 18

        occupied = _claim(app_client, client_id="tablet")
        assert occupied.status_code == 200
        assert occupied.json()["claimed"] is False
        assert occupied.json()["reason"] == "occupied"

        takeover = _claim(app_client, client_id="tablet", takeover=True)
        assert takeover.json()["claimed"] is True

        stale = app_client.post(
            "/api/chatroom/ambient-voice/release", json={"client_id": "phone"}
        ).json()
        assert stale["released"] is False

        released = app_client.post(
            "/api/chatroom/ambient-voice/release", json={"client_id": "tablet"}
        ).json()
        assert released["released"] is True
        assert app_client.get("/api/chatroom/ambient-voice/listener").json()["listener"]["active"] is False


def test_claim_is_disabled_when_ambient_voice_is_off(app_client):
    app_client.put("/api/chatroom/config", json={"ambient_voice_enabled": False})

    with patch.object(state_module, "_AMBIENT_ACTIVE_LISTENER", {}):
        response = _claim(app_client, client_id="phone")

    assert response.status_code == 200
    assert response.json()["claimed"] is False
    assert response.json()["reason"] == "disabled"


def test_evaluate_requires_a_live_matching_listener(app_client):
    _enable_ambient(app_client)

    with patch.object(state_module, "_AMBIENT_ACTIVE_LISTENER", {}):
        claimed = _claim(app_client, client_id="phone")
        assert claimed.json()["claimed"] is True

        lost = _evaluate(app_client, "any-room", client_id="tablet")
        assert lost.json()["skipped"] == "listener_lost"

        required = _evaluate(app_client, "any-room", client_id="")
        assert required.json()["skipped"] == "listener_required"

        app_client.post("/api/chatroom/ambient-voice/release", json={"client_id": "phone"})
        expired = _evaluate(app_client, "any-room", client_id="phone")
        assert expired.json()["skipped"] == "listener_expired"


def test_evaluate_ignores_empty_transcripts_and_non_group_rooms(app_client):
    _enable_ambient(app_client)
    group_room = _group_room(app_client)
    private_room = app_client.post(
        "/api/chatroom/rooms", json={"title": "私聊", "type": "connor_1v1"}
    ).json()["id"]

    with patch.object(state_module, "_AMBIENT_ACTIVE_LISTENER", {}):
        _claim(app_client, client_id="phone")

        empty = _evaluate(app_client, group_room, transcript="", events=[])
        assert empty.json()["skipped"] == "too_short"

        private = _evaluate(app_client, private_room)
        assert private.json()["skipped"] == "not_group_room"
        assert private.json()["debug"]["log_kind"] == "ambient_voice"


def test_sentinel_decision_triggers_once_then_respects_cooldown_and_forced_wake(app_client):
    _enable_ambient(app_client)
    room_id = _group_room(app_client)
    judge = AsyncMock(return_value={
        "should_wake": True,
        "topic": "公园",
        "summary": "两人在讨论去公园",
        "reason": "明确计划",
        "importance": 0.7,
    })
    spawn = MagicMock()

    with patch.object(state_module, "_AMBIENT_ACTIVE_LISTENER", {}), \
         patch.object(state_module, "_AMBIENT_LAST_TRIGGER_BY_ROOM", {}), \
         patch.object(state_module, "_AMBIENT_GENERATING_ROOMS", set()), \
         patch.object(state_module, "_judge_ambient_voice", judge), \
         patch.object(state_module, "_run_ambient_voice_reply", MagicMock(return_value=object())), \
         patch.object(state_module, "spawn_generation_task", spawn):
        _claim(app_client, client_id="phone")

        first = _evaluate(app_client, room_id).json()
        assert first["triggered"] is True
        assert first["speaker"] in ("aion", "connor")
        assert first["decision"]["summary"] == "两人在讨论去公园"
        assert first["debug"]["ambient_should_wake"] is True
        assert first["debug"]["ambient_summary"] == "两人在讨论去公园"
        assert first["debug"]["log_kind"] == "ambient_voice"

        second = _evaluate(app_client, room_id).json()
        assert second["triggered"] is False
        assert second["skipped"] == "cooldown"
        assert second["cooldown_remaining"] > 0

        forced = _evaluate(app_client, room_id, forced=True).json()
        assert forced["triggered"] is True
        assert forced["forced"] is True
        assert forced["decision"]["reason"] == "wake_word"

    assert judge.await_count == 1
    assert spawn.call_count == 2


def test_evaluate_skips_when_the_room_is_already_generating(app_client):
    _enable_ambient(app_client)
    room_id = _group_room(app_client)

    with patch.object(state_module, "_AMBIENT_ACTIVE_LISTENER", {}), \
         patch.object(state_module, "_AMBIENT_GENERATING_ROOMS", {room_id}):
        _claim(app_client, client_id="phone")
        result = _evaluate(app_client, room_id).json()

    assert result["triggered"] is False
    assert result["skipped"] == "already_generating"


def test_sentinel_rejection_does_not_trigger(app_client):
    _enable_ambient(app_client)
    room_id = _group_room(app_client)
    judge = AsyncMock(return_value={"should_wake": False, "reason": "安静陪伴"})
    spawn = MagicMock()

    with patch.object(state_module, "_AMBIENT_ACTIVE_LISTENER", {}), \
         patch.object(state_module, "_AMBIENT_LAST_TRIGGER_BY_ROOM", {}), \
         patch.object(state_module, "_judge_ambient_voice", judge), \
         patch.object(state_module, "spawn_generation_task", spawn):
        _claim(app_client, client_id="phone")
        result = _evaluate(app_client, room_id).json()

    assert result["triggered"] is False
    # The rejection response has no top-level ``skipped``; the label lives in
    # the debug payload (this is the existing wire contract).
    assert "skipped" not in result
    assert result["debug"]["ambient_skipped"] == "sentinel_rejected"
    assert result["decision"]["reason"] == "安静陪伴"
    spawn.assert_not_called()


class AmbientReplyCharacterization(unittest.IsolatedAsyncioTestCase):
    async def _run(self, speaker, *, forced, room_type="group", generating=()):
        decision = {
            "should_wake": True,
            "topic": "晚饭",
            "summary": "在讨论晚饭吃什么",
            "reason": "明确话题",
            "importance": 0.6,
            "timeline": "21:00:02 说：今晚吃面",
            "source_label": "手机麦克风",
        }
        save = AsyncMock()
        reply_aion = AsyncMock()
        reply_connor = AsyncMock()
        with patch.object(state_module, "_AMBIENT_GENERATING_ROOMS", set(generating)), \
             patch.object(state_module, "_load_room_and_messages", AsyncMock(return_value=(
                 {"id": "room-1", "type": room_type, "context_minutes": 45}, []
             ))), \
             patch.object(state_module, "_save_msg", save), \
             patch.object(state_module, "_reply_aion", reply_aion), \
             patch.object(state_module, "_reply_connor", reply_connor), \
             patch.object(state_module.cam, "reset_patrol_timer"):
            await state_module._run_ambient_voice_reply(
                "room-1",
                speaker,
                decision,
                model_key="aion-model",
                connor_model_key="connor-model",
                tts_enabled=False,
                tts_aion_voice="",
                tts_connor_voice="",
                forced=forced,
            )
        return save, reply_aion, reply_connor

    async def test_aion_reply_saves_notice_and_passes_ambient_context(self):
        save, reply_aion, reply_connor = await self._run("aion", forced=False)

        save.assert_awaited_once()
        args = save.await_args.args
        self.assertEqual(args[1], "system")
        self.assertIn("环境语音触发", args[2])
        self.assertIn("在讨论晚饭吃什么", args[2])

        reply_aion.assert_awaited_once()
        reply_connor.assert_not_awaited()
        kwargs = reply_aion.await_args.kwargs
        self.assertEqual(kwargs["ambient_context"][:6], "[环境语音]")
        self.assertIn("最近五分钟", kwargs["ambient_context"])
        self.assertIn("今晚吃面", kwargs["ambient_context"])
        self.assertIn("手机麦克风", kwargs["ambient_context"])
        self.assertFalse(kwargs["random_pool"])

    async def test_connor_reply_uses_connor_model_and_forced_notice(self):
        save, reply_aion, reply_connor = await self._run("connor", forced=True)

        self.assertIn("环境语音即时唤醒", save.await_args.args[2])
        reply_aion.assert_not_awaited()
        reply_connor.assert_awaited_once()
        self.assertEqual(reply_connor.await_args.kwargs["connor_model_key"], "connor-model")

    async def test_non_group_room_does_not_reply(self):
        save, reply_aion, reply_connor = await self._run(
            "aion", forced=False, room_type="connor_1v1"
        )

        save.assert_not_called()
        reply_aion.assert_not_awaited()
        reply_connor.assert_not_awaited()

    async def test_room_already_generating_is_not_answered_twice(self):
        save, reply_aion, reply_connor = await self._run(
            "aion", forced=False, generating=("room-1",)
        )

        save.assert_not_called()
        reply_aion.assert_not_awaited()
        reply_connor.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
