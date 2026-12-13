"""ElevenLabs provider; MP3 output shares the existing TTS queues and cache."""
import re
import urllib.request

from config import SETTINGS, get_integration, get_key
from providers import build_registry
from providers.errors import (
    CancelledError as ProviderCancelledError,
    ProviderError,
    TimeoutError as ProviderTimeoutError,
)
from providers.tts.contracts import TtsRequest

VOICE_PREFIX = "elevenlabs:"
MODELS = {"eleven_v4", "eleven_v3"}

# Test seam: an ``httpx.AsyncBaseTransport`` (e.g. ``MockTransport``) used by
# the registry-backed synthesis path. ``None`` means the real transport.
_ELEVENLABS_HTTP_TRANSPORT = None


def _provider_enabled() -> bool:
    """Normal TTS uses the base switch; expressive voice has its own switch."""
    section = get_integration("elevenlabs")
    return bool(
        section.get("enabled") or section.get("expressive_voice_enabled")
    )


def voice_for(sender):
    return str(SETTINGS.get(f"elevenlabs_{sender}_voice_id") or "").strip()


def _synthesis_registry(key: str, model: str):
    snapshot = {"integrations": {"elevenlabs": {"enabled": True, "model": model}}}
    transports = {"proxy": urllib.request.getproxies().get("https")}
    if _ELEVENLABS_HTTP_TRANSPORT is not None:
        transports["http"] = _ELEVENLABS_HTTP_TRANSPORT
    return build_registry(
        snapshot,
        lambda name: key if name == "elevenlabs_tts_key" else "",
        transports=transports,
    )


async def request_audio(text: str, voice_id: str) -> bytes:
    """Legacy entry; synthesis itself delegates to the shared Tts contract.

    The legacy pre-checks stay here so ``ValueError``/``RuntimeError`` text is
    unchanged for existing callers (notably expressive voice).
    """
    if not _provider_enabled():
        raise ValueError("ElevenLabs 语音集成未开启")
    key = get_key("elevenlabs")
    if not key or not re.fullmatch(r"[A-Za-z0-9_-]{1,200}", voice_id):
        raise ValueError("请先在设置中配置 ElevenLabs Key 和音色")
    model = SETTINGS.get("elevenlabs_tts_model") or "eleven_v4"
    if model not in MODELS:
        raise ValueError("ElevenLabs 模型无效")
    provider = _synthesis_registry(key, model).tts(VOICE_PREFIX + voice_id)
    try:
        audio = await provider.synthesize(
            TtsRequest(text=text, voice=voice_id, model=model)
        )
        return audio.data
    except ProviderCancelledError:
        raise
    except ProviderTimeoutError:
        # A lost response can still be billed. Never automatically retry.
        raise RuntimeError("ElevenLabs 连接失败或超时，请先检查官方用量再重试") from None
    except ProviderError as exc:
        if exc.status_code:
            raise RuntimeError(
                f"ElevenLabs HTTP {exc.status_code}，请检查 Key、额度和音色权限"
            ) from None
        if exc.category == "upstream":
            if "未返回有效音频" in str(exc):
                raise RuntimeError("ElevenLabs 未返回有效音频") from None
            raise RuntimeError(
                "ElevenLabs 连接失败或超时，请先检查官方用量再重试"
            ) from None
        raise RuntimeError(str(exc)) from None


async def list_voices() -> list[dict]:
    """Compatibility wrapper; the adapter owns the paginated HTTP call."""
    if not _provider_enabled():
        return []
    key = get_key("elevenlabs")
    if not key:
        return []
    model = SETTINGS.get("elevenlabs_tts_model") or "eleven_v4"
    if model not in MODELS:
        model = "eleven_v4"
    try:
        return await _synthesis_registry(key, model).tts_by_provider(
            "elevenlabs", voice=""
        ).list_voices()
    except ProviderError as exc:
        if exc.status_code:
            raise RuntimeError(f"ElevenLabs 音色列表 HTTP {exc.status_code}") from None
        if exc.code == "pagination_incomplete":
            raise RuntimeError("ElevenLabs 音色分页不完整，请重新加载") from None
        raise RuntimeError("ElevenLabs 音色列表暂时不可用，请检查网络和 Key 权限") from None
    except (TimeoutError, ValueError):
        raise RuntimeError("ElevenLabs 音色列表暂时不可用，请检查网络和 Key 权限") from None
