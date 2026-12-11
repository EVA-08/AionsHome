"""Shared transcription for uploaded recordings and desktop voice wakeup.

The public entry point keeps its signature and visible behavior.  Provider
selection, key resolution and the DashScope integration gate stay in this
business module; the actual protocol work lives in ``providers.asr``.
"""
import re

import httpx
from websockets.asyncio.client import connect

import config as config_module
from config import SETTINGS, get_key, get_secret, integration_enabled
from providers import AsrRequest, build_registry
from providers.asr.base import to_pcm as _to_pcm
from providers.errors import ProviderError, TimeoutError as ProviderTimeoutError

OPENAI_URL = 'https://api.siliconflow.cn/v1'
OPENAI_MODEL = 'FunAudioLLM/SenseVoiceSmall'
DASHSCOPE_URL = 'wss://dashscope.aliyuncs.com/api-ws/v1/inference'
DASHSCOPE_MODEL = 'paraformer-realtime-v2'
ASR_FIELDS = ('asr_provider', 'asr_base_url', 'asr_api_key', 'asr_model')
_EMOJI_RE = re.compile(
    '[\U0001F300-\U0001FAFF\U0001F1E0-\U0001F1FF\U00002600-\U000027BF'
    '\U000024C2-\U000024FF\U0001F170-\U0001F251\U0000FE00-\U0000FE0F\U0000200D]+'
)


def normalize_asr_settings(settings: dict) -> dict:
    config = {field: str(settings.get(field) or '').strip() for field in ASR_FIELDS}
    config['asr_provider'] = config['asr_provider'] or 'openai'
    if config['asr_provider'] not in ('openai', 'dashscope'):
        raise ValueError('语音转文字接口类型无效')
    if config['asr_provider'] == 'dashscope':
        config['asr_base_url'] = config['asr_base_url'] or DASHSCOPE_URL
        config['asr_model'] = config['asr_model'] or DASHSCOPE_MODEL
    values = [config[field] for field in ASR_FIELDS[1:]]
    if any(values) and not all(values):
        raise ValueError('请完整填写语音转文字的地址、Key 和模型名；OpenAI 兼容接口三项全空时使用硅基流动')
    if config['asr_base_url']:
        url = httpx.URL(config['asr_base_url'])
        schemes = ('wss',) if config['asr_provider'] == 'dashscope' else ('http', 'https')
        if url.scheme not in schemes or not url.host or url.query or url.fragment or url.userinfo:
            raise ValueError('阿里云地址须为 WSS；OpenAI 兼容地址须为 HTTP(S)，不能包含账号、查询参数或片段')
        config['asr_base_url'] = config['asr_base_url'].rstrip('/')
    return config


def _asr_readiness(provider: str):
    """Registry-backed ASR readiness; no independent key/switch logic here."""
    snapshot = {
        'integrations': {
            'dashscope_asr': {
                'enabled': bool(integration_enabled('dashscope_asr')),
            }
        }
    }

    def secret(name: str) -> str:
        if name == 'asr_api_key':
            return get_secret('asr_api_key') or get_key('siliconflow')
        if name == 'siliconflow_key':
            return get_key('siliconflow')
        return get_secret(name)

    return build_registry(snapshot, secret).asr_status(provider)


def get_asr_config() -> dict:
    # The flat view intentionally has no key; only get_secret may resolve it.
    values = {**SETTINGS, 'asr_api_key': get_secret('asr_api_key')}
    if not str(SETTINGS.get('asr_provider') or '').strip():
        configured = config_module.configured_default('asr')
        if configured in ('openai', 'dashscope'):
            values['asr_provider'] = configured
    config = normalize_asr_settings(values)
    status = _asr_readiness(config['asr_provider'])
    if not status.enabled:
        if config['asr_provider'] == 'dashscope':
            raise ValueError('DashScope 语音转写集成未开启')
        raise ValueError(status.reason or '语音转写集成未开启')
    if not config['asr_base_url']:
        config.update(asr_base_url=OPENAI_URL, asr_model=OPENAI_MODEL,
                      asr_api_key=get_key('siliconflow'))
    status = _asr_readiness(config['asr_provider'])
    if not status.ready:
        raise ValueError('请先在设置中填写语音转文字 API Key')
    return config


def _asr_registry(config: dict):
    """Compose the registry with the current config and the live WS factory.

    ``connect`` is read at call time so tests (and callers) can inject a fake
    connection factory through this module without touching provider code.
    """
    return build_registry(config, get_secret, transports={'ws': connect})


async def transcribe_audio(content: bytes, filename='audio.wav', mime='audio/wav', timeout=30) -> str:
    config = get_asr_config()
    if not content:
        raise ValueError('录音为空，请重新录音')
    request = AsrRequest(
        content=content,
        model=config['asr_model'],
        provider=config['asr_provider'],
        base_url=config['asr_base_url'],
        api_key=config['asr_api_key'],
        filename=filename,
        mime=mime,
        timeout=timeout,
    )
    registry = _asr_registry(config)
    try:
        result = await registry.asr(config['asr_provider']).transcribe(request)
    except (ProviderTimeoutError, TimeoutError):
        raise RuntimeError('语音识别超时，请稍后重试') from None
    except ProviderError as exc:
        raise RuntimeError(str(exc)) from None
    return _EMOJI_RE.sub('', result.text).strip()
