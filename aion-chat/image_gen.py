"""
AI 生图模块：订阅 CLI、Flow AI 或 OpenAI 兼容接口，未配置时沿用 Gemini
支持 SELFIE（自拍）和 DRAW（自由绘图），两者均可带人物锚点
"""

import hashlib, json, re, mimetypes, shutil, time, uuid
from contextvars import ContextVar
from pathlib import Path

import httpx

import config
from config import SETTINGS, get_key, get_secret, PUBLIC_DIR
from album import save_generated_image
from system_logs import logged_ai_call
from providers import (
    CancelledError as ProviderCancelledError,
    ConfigError as ProviderConfigError,
    ImageReference,
    ImageRequest,
    ProviderError,
    TimeoutError as ProviderTimeoutError,
    build_registry as build_provider_registry,
)
from providers.image.openai_api import (
    GIF_MODELS,
    STREAM_IDLE_TIMEOUT,
    openai_preset_capabilities,
    will_stream_official,
)

# 参考图位置（用于 SELFIE 模式）
REFERENCE_IMAGE_PATH = PUBLIC_DIR / "生图锚点.jpg"
SECONDARY_REFERENCE_IMAGE_PATH = PUBLIC_DIR / "2号机生图锚点.jpg"
IMAGE_GEN_MODEL = "gemini-3.1-flash-lite-image"
IMAGE_GEN_TIMEOUT = 600  # 静图、动图统一等待 10 分钟
STUDIO_PROVIDERS = ('codex', 'flowai', 'openai_api', 'gemini')
FLOWAI_PRESET_MODELS = (
    ('gpt_image2_5_flare', 'Image 2.5 Flare', 16),
    ('seedream_5_5', 'Seedream 5.5', 10),
)

_retry_selfie_reference = ContextVar('retry_selfie_reference', default=None)
_model_label_override: ContextVar[str | None] = ContextVar('model_label_override', default=None)


def generated_image_attachment(filename):
    return {'type': 'image', 'url': f'/uploads/{filename}', 'generated_at': time.time()}


def _selfie_reference_path(source_identity: str = "") -> Path:
    """Return the SELFIE anchor by stable internal actor identity, not display name."""
    if (frozen := _retry_selfie_reference.get()) is not None:
        return frozen
    if str(source_identity or "").strip().lower() == "connor":
        return SECONDARY_REFERENCE_IMAGE_PATH
    return REFERENCE_IMAGE_PATH


def validate_image_gen_base_url(base_url: str) -> str:
    url = str(base_url or "").strip()
    try:
        parsed_url = httpx.URL(url)
        if (
            parsed_url.scheme not in ("http", "https")
            or not parsed_url.host
            or parsed_url.query
            or parsed_url.fragment
            or parsed_url.userinfo
        ):
            raise ValueError("invalid base URL")
    except (httpx.InvalidURL, ValueError) as exc:
        raise ValueError("生图 API 地址须为 HTTP(S) 地址，不能包含账号、查询参数或片段") from exc
    return url


def normalize_image_gen_presets(
    raw_presets, *, strict: bool = False, require_key: bool = True
) -> list[dict]:
    if not isinstance(raw_presets, list):
        if strict:
            raise ValueError("自定义生图线路格式不正确")
        return []
    normalized: list[dict] = []
    seen_ids: set[str] = set()
    for idx, item in enumerate(raw_presets, 1):
        if not isinstance(item, dict):
            if strict:
                raise ValueError("自定义生图线路格式不正确")
            continue
        raw_id = str(item.get("id") or "").strip()
        name = str(item.get("name") or "").strip()
        base_url = str(item.get("base_url") or "").strip()
        api_key = str(item.get("api_key") or "").strip()
        model = str(item.get("model") or "").strip()
        if not any((name, base_url, api_key, model)):
            continue
        if not base_url or not model or (require_key and not api_key):
            if strict:
                raise ValueError(f"第 {idx} 条生图线路请完整填写 API 地址、Key 和模型名")
            continue
        try:
            base_url = validate_image_gen_base_url(base_url)
        except ValueError:
            if strict:
                raise
            continue
        if raw_id and re.fullmatch(r"[A-Za-z0-9_-]{1,64}", raw_id) and raw_id not in seen_ids:
            preset_id = raw_id
        else:
            preset_id = f"img_preset_{uuid.uuid4().hex[:8]}"
            while preset_id in seen_ids:
                preset_id = f"img_preset_{uuid.uuid4().hex[:8]}"
        seen_ids.add(preset_id)
        normalized.append({
            "id": preset_id,
            "name": name or model,
            "base_url": base_url,
            "api_key": api_key,
            "model": model,
        })
    return normalized


def get_image_gen_presets(settings: dict | None = None) -> list[dict]:
    """Return image presets with API keys resolved from the secret store.

    Presets do not carry secrets in ``config.json``; the ``api_key`` member of
    any flat/nested snapshot is therefore never trusted. Keys are resolved by
    stable preset id through :func:`config.get_secret`.
    """
    cfg = SETTINGS if settings is None else settings
    raw = cfg.get("image_gen_api_presets")
    presets = normalize_image_gen_presets(raw, strict=False, require_key=False)
    for preset in presets:
        preset["api_key"] = get_secret(
            f"image_gen_api_presets.{preset['id']}.api_key"
        )
    return presets


def resolve_openai_image_preset(preset_id: str | None = None, settings: dict | None = None) -> dict | None:
    cfg = SETTINGS if settings is None else settings
    # A preset without a resolved secret is not usable for a request.
    presets = [p for p in get_image_gen_presets(cfg) if p.get("api_key")]
    requested = str(preset_id or "").strip()
    if requested:
        for preset in presets:
            if preset["id"] == requested:
                return preset
        raise ValueError("所选自定义生图线路不存在，请刷新后重试")
    active_id = str(cfg.get("image_gen_active_preset_id") or "").strip()
    if active_id:
        for preset in presets:
            if preset["id"] == active_id:
                return preset
    return presets[0] if presets else None


def preset_supports_gif(preset: dict | None) -> bool:
    """GIF capability comes from provider/catalog metadata, not ad-hoc checks."""
    if not preset:
        return False
    return openai_preset_capabilities(
        model=str(preset.get("model") or ""),
        base_url=str(preset.get("base_url") or ""),
        has_key=bool(str(preset.get("api_key") or "").strip()),
    ).supports_gif


def supports_openai_api_gif(preset_id: str | None = None) -> bool:
    try:
        preset = resolve_openai_image_preset(preset_id)
    except ValueError:
        return False
    return preset_supports_gif(preset)


def supports_gif_generation() -> bool:
    return (
        SETTINGS.get('image_gen_provider') not in ('codex', 'flowai', 'gemini')
        and supports_openai_api_gif()
    )


# ── P3 Image Provider Registry ─────────────────────────────
_IMAGE_REGISTRY = None
_IMAGE_REGISTRY_GENERATION = None


def _image_secret(name: str) -> str:
    """Resolve image secrets through the existing business accessors.

    Kept in this module so tests (and P2 callers) that patch
    ``image_gen.get_key`` / ``image_gen.get_secret`` keep working.
    """
    if name == "gemini_key":
        return get_key("gemini")
    return get_secret(name)


def _runtime_image_registry():
    """Build/cache the registry from the current image config generation."""
    global _IMAGE_REGISTRY, _IMAGE_REGISTRY_GENERATION
    import config as config_module

    snapshot = config_module.config_snapshot()
    generation = hashlib.sha256(
        json.dumps(
            [snapshot, get_image_gen_presets(), get_key("gemini")],
            sort_keys=True,
            default=str,
        ).encode("utf-8")
    ).hexdigest()
    if _IMAGE_REGISTRY is None or _IMAGE_REGISTRY_GENERATION != generation:
        _IMAGE_REGISTRY = build_provider_registry(
            snapshot, _image_secret, generation=generation
        )
        _IMAGE_REGISTRY_GENERATION = generation
    return _IMAGE_REGISTRY


def _prepare_image_references(is_selfie: bool, source_identity: str, references):
    """Resolve selfie anchors and freeze references/labels for one provider call.

    Reference resolution and label composition stay in the business layer; the
    provider only receives paths, MIME types and pre-rendered labels.
    """
    from image_anchors import format_reference_label

    refs = list(references or [])
    reference_bytes = None
    has_character_ref = any(r.get('kind') != 'user_ref' for r in refs)
    if is_selfie and not has_character_ref:
        reference = _selfie_reference_path(source_identity)
        if reference.exists():
            reference_bytes = reference.read_bytes()
            refs.insert(0, {'name': '', 'path': reference, 'legacy_selfie': True})
            print(f"[image_gen] SELFIE 模式，已附带参考图: {reference}")
        else:
            print(f"[image_gen] 参考图不存在: {reference}，降级为 DRAW 模式")

    prepared = []
    for index, ref in enumerate(refs, 1):
        path = Path(ref['path'])
        prepared.append(
            ImageReference(
                path=str(path),
                name=str(ref.get('name') or ''),
                kind=str(ref.get('kind') or ''),
                purpose=str(ref.get('purpose') or ''),
                mime_type=mimetypes.guess_type(path.name)[0] or 'image/jpeg',
                label_inline=format_reference_label(index, ref, inline=True),
                label_indexed=format_reference_label(index, ref, inline=False),
                legacy_selfie=bool(ref.get('legacy_selfie')),
            )
        )
    return tuple(prepared), reference_bytes


def _prepare_cli_image_references(is_selfie: bool, source_identity: str, references):
    """Prepare references for the Codex / Flow AI CLI routes.

    Unlike the HTTP and Gemini routes, these routes historically require the
    selfie anchor to exist (a missing anchor fails instead of silently drawing
    a new face) and label it ``自拍主角``.
    """
    from image_anchors import format_reference_label

    refs = list(references or [])
    reference_bytes = None
    has_character_ref = any(r.get('kind') != 'user_ref' for r in refs)
    if is_selfie and not has_character_ref:
        path = _selfie_reference_path(source_identity)
        reference_bytes = path.read_bytes()
        refs.insert(0, {'name': '自拍主角', 'path': str(path)})

    prepared = []
    for index, ref in enumerate(refs, 1):
        path = Path(ref.get('path') or '')
        prepared.append(
            ImageReference(
                path=str(path),
                name=str(ref.get('name') or ''),
                kind=str(ref.get('kind') or ''),
                purpose=str(ref.get('purpose') or ''),
                mime_type=mimetypes.guess_type(path.name)[0] or 'image/jpeg',
                label_inline=format_reference_label(index, ref, inline=True),
                label_indexed=format_reference_label(index, ref, inline=False),
            )
        )
    return tuple(prepared), reference_bytes


def _rejection_message(detail: str, code) -> str:
    # Keep the error code, not the raw message (which may echo private inputs).
    if not isinstance(code, str) or not re.fullmatch(r'[a-z][a-z0-9_]{0,79}', code):
        code = ''
    reason = ('生图请求被内容审核拒绝' if code in ('moderation_blocked', 'content_policy_violation')
              else '生图接口请求失败')
    return f'{reason}（{detail}' + (f'，{code}' if code else '') + '）'


def _image_error_message(exc: ProviderError, *, provider: str, stream: bool = False) -> str:
    """Translate a normalized provider error into the legacy visible text."""
    if provider == 'gemini':
        if isinstance(exc, ProviderConfigError):
            return '尚未配置 Gemini 生图 API Key'
        if isinstance(exc, ProviderTimeoutError):
            return 'Gemini 生图请求超时'
        if exc.status_code:
            return f"Gemini 生图请求失败（HTTP {exc.status_code}）"
        return f"Gemini 生图连接或响应异常（{type(exc).__name__}）"

    if isinstance(exc, ProviderTimeoutError):
        if stream:
            return (f"生图请求超时（{STREAM_IDLE_TIMEOUT} 秒没有收到数据，已重试一次），"
                    "请稍后重试")
        return f"生图请求超时（等待上限 {IMAGE_GEN_TIMEOUT} 秒），请稍后重试"
    if exc.status_code:
        return _rejection_message(f'HTTP {exc.status_code}', exc.code)
    if stream and exc.code and exc.code != 'bad_response':
        return _rejection_message('生成中途失败', exc.code)
    return f"图片服务连接或响应异常（{type(exc).__name__}）"


def _raise_legacy_image_error(exc: ProviderError, message: str) -> None:
    if isinstance(exc, ProviderTimeoutError):
        raise TimeoutError(message) from None
    raise ValueError(message) from None


async def _generate_openai_image(prompt: str, is_selfie: bool, source_identity: str,
                                 base_url: str, api_key: str, model: str, references=None,
                                 *, output_format: str | None = None, raise_errors=False,
                                 propagate_provider_error=False) -> str | None:
    """Business wrapper: resolve references, delegate to the Registry, save album."""
    stream = will_stream_official(
        base_url=base_url, model=model, output_format=output_format
    )
    try:
        prepared, reference_bytes = _prepare_image_references(
            is_selfie, source_identity, references
        )
        request = ImageRequest(
            prompt=prompt,
            model=model,
            is_selfie=is_selfie,
            references=prepared,
            output_format=output_format or 'png',
            base_url=base_url,
            api_key=api_key,
        )
        print(f"[image_gen] 使用自定义生图模型: {model}")
        result = await _runtime_image_registry().image("openai_api").generate(request)
        return await save_generated_image(
            result.data, prompt=prompt, model=model, actor=source_identity,
            kind="selfie" if is_selfie else "draw", reference_bytes=reference_bytes,
        )
    except ProviderError as exc:
        if propagate_provider_error:
            raise
        message = _image_error_message(exc, provider='openai_api', stream=stream)
        if exc.code in ('no_image', 'empty_image'):
            print(f"[image_gen] {message}")
            return None
        print(f"[image_gen] {message}，未切换至 Gemini")
        if raise_errors:
            _raise_legacy_image_error(exc, message)
        return None
    except Exception as exc:
        # Album/reference failures keep the legacy "no fallback" behavior.
        print(f"[image_gen] 自定义生图失败（{type(exc).__name__}），未切换至 Gemini")
        if raise_errors:
            raise ValueError(f"图片服务连接或响应异常（{type(exc).__name__}）") from None
        return None


async def _generate_gemini_image(prompt: str, is_selfie: bool, source_identity: str, *,
                                 references=None, output_format: str | None = None,
                                 raise_errors=False,
                                 propagate_provider_error=False) -> str | None:
    """Gemini route through the Registry; album/naming stay here."""
    try:
        prepared, reference_bytes = _prepare_image_references(
            is_selfie, source_identity, references
        )
        request = ImageRequest(
            prompt=prompt,
            model=IMAGE_GEN_MODEL,
            is_selfie=is_selfie,
            references=prepared,
            output_format=output_format or 'png',
        )
        result = await _runtime_image_registry().image("gemini").generate(request)
        return await save_generated_image(
            result.data, prompt=prompt, model=IMAGE_GEN_MODEL, actor=source_identity,
            kind="selfie" if is_selfie else "draw", reference_bytes=reference_bytes,
        )
    except ProviderError as exc:
        if propagate_provider_error:
            raise
        message = _image_error_message(exc, provider='gemini')
        if exc.code in ('no_image', 'empty_image'):
            print(f"[image_gen] {message}")
            return None
        if isinstance(exc, ProviderConfigError):
            print("[image_gen] 没有 Gemini API Key，无法生图")
        else:
            print(f"[image_gen] {message}")
        if raise_errors:
            _raise_legacy_image_error(exc, message)
        return None
    except Exception as exc:
        message = f"Gemini 生图连接或响应异常（{type(exc).__name__}）"
        print(f"[image_gen] {message}")
        if raise_errors:
            raise ValueError(message) from None
        return None


def _legacy_codex_error(exc):
    """Map a normalized Codex image error back to the legacy exception type."""
    if isinstance(exc, ProviderTimeoutError):
        return TimeoutError(str(exc) or 'Codex 生图请求超时')
    if isinstance(exc, ProviderConfigError):
        if exc.code == 'not_enabled':
            return ValueError(str(exc))
        return RuntimeError(str(exc))
    if isinstance(exc, ProviderError):
        return RuntimeError(str(exc) or 'Codex 生图失败')
    return exc


async def _generate_codex_image(prompt, is_selfie, source_identity, *, references=None, raise_errors=False,
                                propagate_provider_error=False):
    started = time.monotonic()
    try:
        prepared, reference_bytes = _prepare_cli_image_references(
            is_selfie, source_identity, references
        )
        request = ImageRequest(
            prompt=prompt,
            model='codex/image-generation',
            is_selfie=is_selfie,
            references=prepared,
        )
        print(f"[image_gen] Codex 请求开始，参考图 {len(prepared)} 张")
        result = await _runtime_image_registry().image('codex').generate(request)
        return await save_generated_image(
            result.data, prompt=prompt, model='codex/image-generation',
            actor=source_identity, kind="selfie" if is_selfie else "draw",
            reference_bytes=reference_bytes,
        )
    except Exception as exc:
        if propagate_provider_error and isinstance(exc, ProviderError):
            raise
        print(f"[image_gen] Codex 生图失败（{type(exc).__name__}，{time.monotonic()-started:.1f}s），未切换至其他接口")
        if raise_errors:
            raise _legacy_codex_error(exc) from None
        return None


def _legacy_flowai_error(exc):
    """Map a normalized Flow AI error back to the legacy ValueError/TimeoutError."""
    if isinstance(exc, ProviderTimeoutError):
        return TimeoutError(str(exc) or 'Flow AI 生图请求超时')
    if isinstance(exc, ProviderError):
        return ValueError(str(exc) or 'Flow AI 生图失败')
    return exc


async def _generate_flowai_image(prompt, is_selfie, source_identity, *, references=None,
                                 model=None, flow_job_id=None, on_flow_job=None,
                                 raise_errors=False, propagate_provider_error=False):
    try:
        if not flow_job_id:
            from config import validate_flowai_model
            model = validate_flowai_model(model or FLOWAI_PRESET_MODELS[0][0])
        prepared, reference_bytes = _prepare_cli_image_references(
            is_selfie, source_identity, references
        )
        request = ImageRequest(
            prompt=prompt,
            model=model,
            is_selfie=is_selfie,
            references=prepared,
            metadata={'flow_job_id': flow_job_id, 'on_flow_job': on_flow_job},
        )
        result = await _runtime_image_registry().image('flowai').generate(request)
        return await save_generated_image(
            result.data, prompt=prompt, model=f'flowai/{model}',
            actor=source_identity, kind="selfie" if is_selfie else "draw",
            reference_bytes=reference_bytes,
        )
    except Exception as exc:
        if propagate_provider_error and isinstance(exc, ProviderError):
            raise
        print(f"[image_gen] Flow AI 生图失败（{type(exc).__name__}）")
        if raise_errors:
            raise _legacy_flowai_error(exc) from None
        return None


async def _generate_with_provider(provider, prompt, is_selfie, source_identity, *,
                                  references=None, raise_errors=False, flow_job_id=None,
                                  on_flow_job=None, flow_model=None,
                                  output_format=None, openai_preset_id=None,
                                  propagate_provider_error=False):
    """One image attempt for one provider id (used by explicit fallback)."""
    if provider == 'flowai':
        return await _generate_flowai_image(
            prompt, is_selfie, source_identity,
            references=references,
            model=flow_model or SETTINGS.get('flowai_image_model', FLOWAI_PRESET_MODELS[0][0]),
            flow_job_id=flow_job_id, on_flow_job=on_flow_job,
            raise_errors=raise_errors,
            propagate_provider_error=propagate_provider_error,
        )
    if provider == 'codex':
        options = {'references': references}
        if raise_errors:
            options['raise_errors'] = True
        if propagate_provider_error:
            options['propagate_provider_error'] = True
        return await _generate_codex_image(
            prompt, is_selfie, source_identity, **options
        )
    if provider == 'openai_api':
        try:
            preset = resolve_openai_image_preset(openai_preset_id)
        except ValueError as exc:
            if propagate_provider_error:
                raise ProviderConfigError(str(exc), capability='image') from None
            if raise_errors:
                raise
            return None
        if preset is None:
            message = '请先在设置里添加自定义生图 API 线路'
            if propagate_provider_error:
                raise ProviderConfigError(message, capability='image') from None
            if raise_errors:
                raise ValueError(message)
            return None
        options = {}
        if raise_errors:
            options['raise_errors'] = True
        if references:
            options['references'] = references
        if output_format:
            options['output_format'] = output_format
        if propagate_provider_error:
            options['propagate_provider_error'] = True
        return await _generate_openai_image(
            prompt, is_selfie, source_identity,
            preset['base_url'], preset['api_key'], preset['model'],
            **options,
        )
    if provider == 'gemini':
        return await _generate_gemini_image(
            prompt, is_selfie, source_identity,
            references=references, output_format=output_format,
            raise_errors=raise_errors,
            propagate_provider_error=propagate_provider_error,
        )
    raise ProviderConfigError(
        f'未知生图 Provider: {provider}', capability='image'
    )


def _image_fallback_failure(exc: ProviderError, primary: str, *, output_format,
                            raise_errors: bool):
    """Map the final explicit-fallback failure to the legacy surface."""
    provider = str(getattr(exc, 'provider', '') or primary)
    if provider == 'gemini':
        message = _image_error_message(exc, provider='gemini')
        if exc.code in ('no_image', 'empty_image'):
            print(f"[image_gen] {message}")
            return None
        if isinstance(exc, ProviderConfigError):
            print("[image_gen] 没有 Gemini API Key，无法生图")
        else:
            print(f"[image_gen] {message}")
        if raise_errors:
            _raise_legacy_image_error(exc, message)
        return None
    if provider == 'openai_api':
        stream = False
        try:
            preset = resolve_openai_image_preset()
        except ValueError:
            preset = None
        if preset:
            stream = will_stream_official(
                base_url=preset['base_url'], model=preset['model'],
                output_format=output_format,
            )
        message = _image_error_message(exc, provider='openai_api', stream=stream)
        if exc.code in ('no_image', 'empty_image'):
            print(f"[image_gen] {message}")
            return None
        print(f"[image_gen] {message}，未切换至 Gemini")
        if raise_errors:
            _raise_legacy_image_error(exc, message)
        return None
    if provider == 'codex':
        print(f"[image_gen] Codex 生图失败（{type(exc).__name__}），未切换至其他接口")
        if raise_errors:
            raise _legacy_codex_error(exc) from None
        return None
    if provider == 'flowai':
        print(f"[image_gen] Flow AI 生图失败（{type(exc).__name__}）")
        if raise_errors:
            raise _legacy_flowai_error(exc) from None
        return None
    if raise_errors:
        raise exc
    return None


def route_model_label(provider: str | None = None, flow_model: str | None = None, openai_preset_id: str | None = None) -> str:
    if provider == 'codex':
        return 'codex/image-generation'
    if provider == 'flowai':
        return 'flowai/' + ((flow_model or SETTINGS.get('flowai_image_model') or 'gpt_image2_5_flare').strip() or 'gpt_image2_5_flare')
    if provider == 'openai_api':
        try:
            preset = resolve_openai_image_preset(openai_preset_id)
        except ValueError:
            preset = None
        if preset:
            return preset['model']
        return 'openai-image'
    if provider == 'gemini':
        return IMAGE_GEN_MODEL
    current = SETTINGS.get('image_gen_provider')
    if current == 'codex':
        return 'codex/image-generation'
    if current == 'flowai' or flow_model:
        return 'flowai/' + ((flow_model or SETTINGS.get('flowai_image_model') or 'gpt_image2_5_flare').strip() or 'gpt_image2_5_flare')
    if current == 'gemini':
        return IMAGE_GEN_MODEL
    preset = resolve_openai_image_preset()
    return preset['model'] if preset else IMAGE_GEN_MODEL


def image_model_label():
    return _model_label_override.get() or route_model_label()


def _image_codex_script() -> str:
    """Read the patched CLI script at call time (tests replace the module value)."""
    import ai_providers

    return str(ai_providers._CODEX_SCRIPT or '')


def _image_status_snapshot() -> dict:
    """Snapshot carrying this module's effective image config into the Registry."""
    import config as config_module

    snapshot = config_module.config_snapshot()
    models = dict(snapshot.get("models") or {})
    models["image_presets"] = [
        {key: value for key, value in preset.items() if key != "api_key"}
        for preset in get_image_gen_presets()
    ]
    models["image_active_preset_id"] = str(
        SETTINGS.get("image_gen_active_preset_id") or ""
    )
    models["image_provider"] = str(SETTINGS.get("image_gen_provider") or "existing")
    snapshot["models"] = models
    return snapshot


def _image_registry():
    return build_provider_registry(
        _image_status_snapshot(),
        _image_secret,
        probes={
            "codex_script": _image_codex_script,
            "which": shutil.which,
        },
    )


def describe_image_routes() -> dict:
    registry = _image_registry()
    statuses = {
        (status.capability, status.provider): status
        for status in registry.statuses()
    }
    codex_ready = statuses[("image", "codex")].ready
    flowai_ready = statuses[("image", "flowai")].ready
    presets = get_image_gen_presets()
    active_preset = resolve_openai_image_preset()
    openai_ready = statuses[("image", "openai_api")].ready
    openai_gif = preset_supports_gif(active_preset)
    gemini_ready = statuses[("image", "gemini")].ready
    default_flow_model = (SETTINGS.get('flowai_image_model') or 'gpt_image2_5_flare').strip() or 'gpt_image2_5_flare'
    preset_limits = {model_id: limit for model_id, _label, limit in FLOWAI_PRESET_MODELS}
    flowai_max_refs = preset_limits.get(default_flow_model)

    # ``models.defaults.image`` wins; otherwise keep the legacy "active
    # provider / ready preset / Gemini" resolution.
    default_provider = registry.default_for("image")

    return {
        'default_provider': default_provider,
        'default_flow_model': default_flow_model,
        'default_openai_preset_id': active_preset['id'] if active_preset else '',
        'openai_presets': [
            {
                'id': p['id'],
                'name': p['name'],
                'model': p['model'],
                'supports_gif': preset_supports_gif(p),
            }
            for p in presets
        ],
        'flowai_presets': [
            {'id': model_id, 'name': label, 'max_refs': limit}
            for model_id, label, limit in FLOWAI_PRESET_MODELS
        ],
        'routes': [
            {
                'id': 'codex',
                'name': 'Codex',
                'subtitle': 'Codex 登录额度',
                'model': 'codex/image-generation',
                'ready': codex_ready,
                'max_refs': None,
                'supports_gif': False,
            },
            {
                'id': 'flowai',
                'name': 'Flow AI',
                'subtitle': 'Flow AI 积分 · 多模型切换',
                'model': f'flowai/{default_flow_model}',
                'ready': flowai_ready,
                'max_refs': flowai_max_refs,
                'supports_gif': False,
            },
            {
                'id': 'openai_api',
                'name': '自定义 API',
                'subtitle': active_preset['name'] if active_preset else '未配置',
                'model': active_preset['model'] if active_preset else '',
                'ready': openai_ready,
                'max_refs': None,
                'supports_gif': openai_gif,
            },
            {
                'id': 'gemini',
                'name': 'Gemini',
                'subtitle': IMAGE_GEN_MODEL,
                'model': IMAGE_GEN_MODEL,
                'ready': gemini_ready,
                'max_refs': None,
                'supports_gif': False,
            },
        ],
    }


@logged_ai_call("image", model=image_model_label)
async def generate_image(prompt: str, is_selfie: bool = False, source_identity: str = "", *, references=None,
                         raise_errors=False, flow_job_id=None, on_flow_job=None, flow_model=None,
                         output_format: str | None = None, provider: str | None = None,
                         openai_preset_id: str | None = None) -> str | None:
    """
    调用设置中的生图来源，未配置时使用 Gemini；保存到相册并返回 uploads 相对路径。
    is_selfie=True 时自动附带参考图。
    失败默认返回 None；聊天调用可保留超时等异常以展示失败原因。
    """
    if provider is None:
        # ``models.defaults.image`` makes the configured provider the default;
        # an explicit per-request provider (studio) still wins.
        configured_default = config.configured_default("image")
        if configured_default in STUDIO_PROVIDERS:
            provider = configured_default
    if provider is not None:
        if provider not in STUDIO_PROVIDERS:
            raise ValueError('不支持的生图线路')
        if output_format == 'gif' and (provider != 'openai_api' or flow_model or not supports_openai_api_gif(openai_preset_id)):
            raise ValueError('当前生图线路不支持 GIF，请使用支持动图的自定义图片 API。')
    elif output_format == 'gif' and (flow_model or not supports_gif_generation()):
        raise ValueError('当前生图线路不支持 GIF，请使用 GPT Image 2.6 的图片 API。')

    # ── Resolve the selected provider exactly as the legacy dispatch did ──
    use_flowai = (provider == 'flowai') if provider is not None else bool(flow_model or SETTINGS.get('image_gen_provider') == 'flowai')
    use_codex = (provider == 'codex') if provider is not None else (SETTINGS.get('image_gen_provider') == 'codex')
    if use_flowai:
        selected = 'flowai'
    elif use_codex:
        selected = 'codex'
    elif provider == 'openai_api':
        selected = 'openai_api'
    elif provider != 'gemini' and (provider is not None or SETTINGS.get('image_gen_provider') != 'gemini'):
        try:
            preset = resolve_openai_image_preset(openai_preset_id)
        except ValueError:
            selected = 'openai_api'
        else:
            selected = 'openai_api' if preset is not None else 'gemini'
    else:
        selected = 'gemini'

    # A resumed Flow AI ticket and GIF output are not meaningfully portable to
    # another provider; keep their exact legacy path.  Empty fallbacks also
    # stay byte-identical to the pre-fallback dispatch (no registry build).
    if (
        flow_job_id
        or output_format == 'gif'
        or not config.configured_fallbacks('image')
    ):
        return await _generate_with_provider(
            selected, prompt, is_selfie, source_identity,
            references=references, raise_errors=raise_errors,
            flow_job_id=flow_job_id, on_flow_job=on_flow_job,
            flow_model=flow_model, output_format=output_format,
            openai_preset_id=openai_preset_id,
        )

    def _attempt(name):
        return _generate_with_provider(
            name, prompt, is_selfie, source_identity,
            references=references, raise_errors=raise_errors,
            flow_job_id=flow_job_id, on_flow_job=on_flow_job,
            flow_model=flow_model, output_format=output_format,
            openai_preset_id=openai_preset_id,
            propagate_provider_error=True,
        )

    registry = _runtime_image_registry()
    chain = registry.fallback_chain('image', primary=selected)
    if len(chain) <= 1:
        return await _generate_with_provider(
            selected, prompt, is_selfie, source_identity,
            references=references, raise_errors=raise_errors,
            flow_job_id=flow_job_id, on_flow_job=on_flow_job,
            flow_model=flow_model, output_format=output_format,
            openai_preset_id=openai_preset_id,
        )
    try:
        return await registry.call_with_fallback('image', _attempt, primary=selected)
    except ProviderCancelledError:
        raise
    except ProviderError as exc:
        return _image_fallback_failure(
            exc, selected, output_format=output_format, raise_errors=raise_errors
        )


async def generate_chat_image(prompt: str, is_selfie: bool = False, source_identity: str = '', *, on_prepared=None, user_references=None):
    """Resolve the chat command's cast before dispatching to any image provider."""
    from image_anchors import resolve_chat_references
    options = {}
    animation = re.match(r'^\s*format\s*=\s*gif\s*\|\s*(.+)$', prompt, flags=re.I | re.S)
    if animation:
        prompt = animation.group(1)
        options['output_format'] = 'gif'
    if user_references:
        prompt, references = await resolve_chat_references(prompt, is_selfie, source_identity, user_references=user_references)
    else:
        prompt, references = await resolve_chat_references(prompt, is_selfie, source_identity)
    if on_prepared is not None:
        import chatroom_image_retry as retry
        payload = await retry.snapshot(prompt, references, is_selfie, source_identity, **options)
        on_prepared(payload)
        async def remember(updated):
            on_prepared(updated)
        return await retry.generate(payload, on_snapshot=remember)
    kwargs = {'is_selfie': is_selfie, 'source_identity': source_identity, 'raise_errors': True, **options}
    if references:
        kwargs['references'] = references
    return await generate_image(prompt, **kwargs)
