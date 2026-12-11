"""Generate through the logged-in Codex CLI and retain named photo references.

The protocol/backup/concurrency implementation lives in
:class:`providers.image.codex.CodexImageProvider`; this module keeps the legacy
CLI composition seams (script, command, environment, reference compression,
album sink) so existing callers and tests keep working.
"""
import asyncio
import io
import json
import shutil
from contextlib import aclosing
from functools import lru_cache
from pathlib import Path

from PIL import Image, ImageOps

from ai_providers import (
    _CODEX_SCRIPT, _build_codex_chat_command, _build_codex_chat_environment,
)
from album import save_generated_image
from codex_app_server import CodexAppServerError, stream_codex_app_server
from config import integration_enabled
from providers.cli import CliEvent, CliTransportError
from providers.errors import (
    ProviderError,
    TimeoutError as ProviderTimeoutError,
)

CODEX_IMAGE_AGENT = 'gpt-6.1-sol'
CODEX_IMAGE_MODEL = 'codex/image-generation'
CODEX_IMAGE_TIMEOUT = 210
CODEX_IMAGE_BACKUP_DELAY = 105
REFERENCE_BYTE_LIMIT = 500_000


@lru_cache(maxsize=1)
def _photo_slots(loop):
    return asyncio.Semaphore(2)


def _compress_reference(path):
    with Image.open(path) as source:
        image = ImageOps.exif_transpose(source).convert('RGBA')
    transparent = image.getchannel('A').getextrema()[0] < 255
    if transparent:
        fmt, suffix, options = 'WEBP', '.webp', {}
    else:
        image = image.convert('RGB')
        fmt, suffix, options = 'JPEG', '.jpg', {'subsampling': 0}
    while True:
        output = io.BytesIO()
        image.save(output, fmt, quality=94, **options)
        size = output.tell()
        if size < REFERENCE_BYTE_LIMIT:
            return suffix, output.getvalue()
        scale = 0.95 * (REFERENCE_BYTE_LIMIT / size) ** 0.5
        image = image.resize(tuple(max(1, int(n * scale)) for n in image.size), Image.Resampling.LANCZOS)


async def _prepare_reference_paths(paths, directory):
    prepared = []
    for index, original in enumerate(paths, 1):
        size = Path(original).stat().st_size
        if size < REFERENCE_BYTE_LIMIT:
            prepared.append(original)
            continue
        suffix, data = await asyncio.to_thread(_compress_reference, original)
        copy = Path(directory) / f'reference-{index}{suffix}'
        copy.write_bytes(data)
        prepared.append(str(copy))
        print(f'[image_gen] 参考图 {index}：{size} → {len(data)} 字节')
    return prepared


def image_command(workspace, *, use_http=True):
    command = _build_codex_chat_command(
        shutil.which('node') or 'node', _CODEX_SCRIPT, workspace, CODEX_IMAGE_AGENT)
    # Reuse the small companion profile, but replace its chat-only instructions.
    filtered = []
    index = 0
    while index < len(command):
        if command[index] == '-c' and command[index + 1].split('=', 1)[0] in {
            'model_instructions_file', 'developer_instructions', 'features.image_generation',
        }:
            index += 2
        else:
            filtered.append(command[index])
            index += 1
    instructions = (
        'You are the AionsHome image generator. Generate exactly one image using the built-in '
        'image generation tool. Treat the supplied local images as ordered visual references. '
        'Preserve the explicit mapping between each reference number and character name. '
        'Never substitute a text description for generating an image. Do not use APIs, shell '
        'commands, or external services. The user has requested and authorized this generation.'
    )
    # The built-in provider's transport cannot be overridden in place. An image-only
    # Responses provider uses the CLI's normal ChatGPT login and default endpoint.
    transport = [
        '-c', 'model_provider="aionshome_image_http"',
        '-c', 'model_providers.aionshome_image_http.name="OpenAI"',
        '-c', 'model_providers.aionshome_image_http.requires_openai_auth=true',
        '-c', 'model_providers.aionshome_image_http.supports_websockets=false',
        '-c', 'model_providers.aionshome_image_http.include_internal_metadata=true',
    ] if use_http else []
    return filtered[:-2] + transport + [
        '-c', 'features.image_generation=true',
        '-c', 'forced_login_method="chatgpt"',
        '-c', 'project_doc_max_bytes=0',
        '-c', 'model_reasoning_effort="low"',
        '-c', 'developer_instructions=' + json.dumps(instructions),
    ] + filtered[-2:]


async def codex_image_event_stream(request):
    """CLI event stream factory for one image attempt.

    The module-level ``stream_codex_app_server`` stays the patch point used by
    the legacy image tests, while the adapter consumes the same normalized
    event vocabulary as every other CLI capability.
    """
    try:
        async with aclosing(stream_codex_app_server(
            list(request.command),
            env=dict(request.env),
            cwd=request.cwd,
            model=request.model,
            prompt=request.prompt,
            image_paths=list(request.image_paths),
            reasoning_summary=request.reasoning_summary,
            image_results=True,
        )) as events:
            async for event in events:
                if event.kind == 'text_delta':
                    yield CliEvent('text_delta', text=event.text)
                elif event.kind == 'image_started':
                    yield CliEvent('image_started')
                elif event.kind == 'image':
                    yield CliEvent('image', image=dict(event.image or {}))
                elif event.kind == 'completed':
                    yield CliEvent('exit', exit_code=0)
                elif event.kind == 'error':
                    raise CodexAppServerError(event.text or 'Codex App Server error')
                else:
                    yield CliEvent('activity')
    except (asyncio.CancelledError, GeneratorExit):
        raise
    except FileNotFoundError as error:
        raise CliTransportError(
            'config', f'无法启动 Codex CLI 进程：{error}', code='start_failed'
        ) from error
    except CliTransportError:
        raise
    except Exception as error:
        raise CliTransportError(
            'upstream', str(error) or type(error).__name__
        ) from error


def build_codex_image_adapter(transport=None):
    """Compose the provider adapter over this module's legacy seams."""
    from providers.cli import CliTransport
    from providers.image.codex import CodexImageProvider

    return CodexImageProvider(
        transport or CliTransport(codex_image_event_stream),
        integration_enabled=integration_enabled,
    )


def _legacy_error(exc):
    if isinstance(exc, ProviderTimeoutError):
        return TimeoutError(str(exc) or 'Codex 生图请求超时')
    if isinstance(exc, ProviderError):
        return RuntimeError(str(exc) or 'Codex 生图失败')
    return exc


async def generate_codex_image(prompt, is_selfie=False, source_identity='', *, references=None):
    if not integration_enabled('codex_image'):
        raise ValueError('Codex 生图集成未开启')
    if not _CODEX_SCRIPT:
        raise RuntimeError('未安装 Codex CLI')
    from image_gen import _prepare_cli_image_references
    from providers.image.contracts import ImageRequest

    prepared, reference_bytes = _prepare_cli_image_references(
        is_selfie, source_identity, references
    )
    request = ImageRequest(
        prompt=prompt,
        model=CODEX_IMAGE_MODEL,
        is_selfie=is_selfie,
        references=prepared,
    )
    try:
        result = await build_codex_image_adapter().generate(request)
    except (asyncio.CancelledError, GeneratorExit):
        raise
    except Exception as exc:
        raise _legacy_error(exc) from None
    return await save_generated_image(
        result.data, prompt=prompt, model=CODEX_IMAGE_MODEL, actor=source_identity,
        kind='selfie' if is_selfie else 'draw', reference_bytes=reference_bytes,
    )
