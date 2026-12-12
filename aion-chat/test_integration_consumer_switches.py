"""Optional integration switches must gate their consumers (#36 review).

Readiness used to be status-only: a disabled integration was still used when a
key happened to be stored. These tests assert the consumer side of the switch
at the public provider / supervisor entry points.
"""

from __future__ import annotations

import asyncio

import pytest


def _enable(name: str, enabled: bool = True) -> None:
    import config

    config.update_integration(name, {"enabled": enabled})


def test_elevenlabs_synthesis_and_catalog_are_not_used_when_disabled(
    isolated_data_dir, monkeypatch
):
    import config
    import elevenlabs_tts

    config.apply_settings(
        {
            "elevenlabs_tts_key": "ELEVEN-SECRET-0123456789",
            "elevenlabs_aion_voice_id": "voice_A",
        }
    )

    def explode(*_args, **_kwargs):
        raise AssertionError("disabled ElevenLabs must not open a connection")

    monkeypatch.setattr(elevenlabs_tts, "_synthesis_registry", explode)

    with pytest.raises(ValueError, match="未开启"):
        asyncio.run(elevenlabs_tts.request_audio("你好", "voice_A"))
    assert asyncio.run(elevenlabs_tts.list_voices()) == []

    _enable("elevenlabs")
    assert config.get_integration("elevenlabs")["enabled"] is True


def test_minimax_synthesis_is_skipped_when_disabled(isolated_data_dir, monkeypatch):
    import config
    import tts

    config.apply_settings({"minimax_tts_key": "MINIMAX-SECRET-0123456789"})

    def explode(*_args, **_kwargs):
        raise AssertionError("disabled MiniMax must not open a connection")

    monkeypatch.setattr("providers.http.httpx.AsyncClient", explode)

    assert (
        asyncio.run(tts._request_tts_audio("你好", "minimax:CloneVoice001")) is None
    )


def test_dashscope_asr_is_not_used_when_disabled(isolated_data_dir):
    import config
    import asr

    config.apply_settings(
        {
            "asr_provider": "dashscope",
            "asr_base_url": "wss://dashscope.invalid",
            "asr_model": "paraformer-realtime-v2",
            "asr_api_key": "DASHSCOPE-SECRET-0123456789",
        }
    )

    with pytest.raises(ValueError, match="未开启"):
        asr.get_asr_config()

    _enable("dashscope_asr")
    assert asr.get_asr_config()["asr_provider"] == "dashscope"


def test_codex_and_flowwall_image_providers_are_not_used_when_disabled(
    isolated_data_dir,
):
    import codex_image_gen
    import flowai_image_gen

    with pytest.raises(ValueError, match="未开启"):
        asyncio.run(codex_image_gen.generate_codex_image("draw"))
    with pytest.raises(ValueError, match="未开启"):
        asyncio.run(
            flowai_image_gen.generate_flowai_image(
                "draw", False, "", model="gpt_image2_5_flare"
            )
        )


def test_lyria_song_is_not_used_when_disabled(isolated_data_dir, monkeypatch):
    import config
    import song_gen

    config.apply_settings({"gemini_key": "GEMINI-SECRET-0123456789"})

    def explode(*_args, **_kwargs):
        raise AssertionError("disabled Lyria must not open a connection")

    monkeypatch.setattr(song_gen.httpx, "AsyncClient", explode)

    assert asyncio.run(song_gen.generate_song("make a song")) is None


def test_qq_supervisor_does_not_start_without_the_integration_switch(
    isolated_data_dir,
):
    import config
    import qq_social_process

    config.update_integration("qq", {"app_ids": {"aion": "10001"}})
    config.set_secret("integrations.qq.app_ids.aion.app_secret", "QQ-SECRET-0123456789")

    _enable("qq", False)
    assert qq_social_process._has_credentials() is False

    _enable("qq", True)
    assert qq_social_process._has_credentials() is True
