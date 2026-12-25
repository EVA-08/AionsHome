"""
设置、世界书、模型列表、TTS 路由
"""

import asyncio
import copy
import importlib.util
import json
import re
import shutil

from fastapi import APIRouter, HTTPException
from fastapi.responses import Response, FileResponse
from pydantic import BaseModel, ConfigDict, Field, AfterValidator
from typing import Annotated, Any, Dict, Optional, Literal

import httpx

import config
from config import SETTINGS, get_key, load_worldbook, save_worldbook, load_chat_status, TTS_CACHE_DIR, TTS_CACHE_MAX_BYTES, THEATER_TTS_CACHE_DIR, normalize_custom_model_routes, normalize_sentinel_route, visible_models, resolve_model_transport_mode, model_supports_safe_live
from tts import (
    cleanup_tts_cache_dir,
    list_provider_voices,
    _request_tts_audio,
    EDGE_VOICES,
    MINIMAX_TTS_MODELS,
    MINIMAX_VOICE_PREFIX,
)
from config import EXPRESSIVE_VOICE_DIR, validate_flowai_model
from ws import manager
import elevenlabs_tts
import antigravity_cli
import dependency_groups
import integration_registry
from config import ANTIGRAVITY_MODELS, replace_antigravity_models
from asr import ASR_FIELDS, normalize_asr_settings
from image_gen import normalize_image_gen_presets
from settings_serialization import serialize_settings_response
from providers import ModelCatalog, build_registry as build_provider_registry

router = APIRouter()

RELAY_MODEL_PROVIDERS = {"custom_openai"}

# ── 模型列表 ──────────────────────────────────────
_agy_catalog_refresh = None


async def _refresh_agy_catalog():
    try:
        catalog = await antigravity_cli.discover_models()
        replace_antigravity_models({
            f"AGY · {item['name']}": {
                "provider": "antigravity_cli", "model": item["model"],
                # config 根据官方模型系列补齐 vision / audio 能力。
            }
            for item in catalog
        }, persist=True)
    except (antigravity_cli.AntigravityError, OSError, TimeoutError) as error:
        print(f"[AGY models] {error}")


def _provider_registry():
    """Registry for read-only status endpoints.

    Startup warms the lazy Codex script in a worker thread, so the probe
    normally returns a cached value; resolving it may still run one discovery
    call on first use.
    """
    from chat_runtime import _CODEX_SCRIPT

    probe = {
        "codex_script": lambda: _CODEX_SCRIPT,
        "which": shutil.which,
        "find_spec": importlib.util.find_spec,
    }
    return build_provider_registry(
        config.config_snapshot(),
        config.get_secret,
        models=config.model_catalog_entries(),
        probes=probe,
        data_dir=config.DATA_DIR,
        source_dir=config.BASE_DIR,
    )


def _provider_integration_statuses() -> dict[str, dict[str, Any]]:
    """Registry-backed overlays for the six capabilities' integration ids."""
    return {
        integration_id: {
            "enabled": status.enabled,
            "ready": status.ready,
            "reason": status.reason,
        }
        for integration_id, status in _provider_registry().integration_statuses().items()
    }


@router.get("/api/models")
async def list_models():
    global _agy_catalog_refresh
    # agy models takes seconds: serve the saved catalog and refresh it in the background.
    if antigravity_cli.catalog_due() and (_agy_catalog_refresh is None or _agy_catalog_refresh.done()):
        _agy_catalog_refresh = asyncio.create_task(_refresh_agy_catalog())
    if not ANTIGRAVITY_MODELS and _agy_catalog_refresh:
        await asyncio.shield(_agy_catalog_refresh)  # First run has no saved catalog yet.
    # Rendering comes from the Catalog built over the effective visible view;
    # the response contract (fields and relay-last ordering) is unchanged.
    visible = [(key, cfg) for key, cfg in visible_models() if isinstance(cfg, dict)]
    catalog = ModelCatalog(
        {key: cfg for key, cfg in visible},
        include_builtins=False,
    )
    rows = []
    for key, cfg in visible:
        info = catalog.get(key)
        if info is not None and info.disabled:
            continue
        provider = info.provider if info is not None else str(cfg.get("provider") or "")
        if not provider:
            continue
        rows.append(
            {
                "key": key,
                "provider": provider,
                "custom": provider == "custom_openai",
                "route_name": (
                    info.route_name
                    if info is not None
                    else str(cfg.get("route_name") or "")
                )
                or "",
                "transport_mode": resolve_model_transport_mode(key),
                "supports_safe_live": model_supports_safe_live(key),
            }
        )
    return sorted(rows, key=lambda item: 1 if item["provider"] in RELAY_MODEL_PROVIDERS else 0)

# ── 设置 ──────────────────────────────────────────
class SettingsUpdate(BaseModel):
    # Extra keys are collected so the handler can return a 400 with a field
    # name instead of silently ignoring a typo (Pydantic's default) or
    # returning FastAPI's 422.
    model_config = ConfigDict(extra="allow")

    asr_provider: Optional[str] = None
    asr_base_url: Optional[str] = None
    asr_api_key: Optional[str] = None
    asr_model: Optional[str] = None
    elevenlabs_tts_key: Optional[str] = None
    elevenlabs_tts_model: Optional[str] = None
    elevenlabs_aion_voice_id: Optional[str] = None
    elevenlabs_connor_voice_id: Optional[str] = None
    gemini_key: Optional[str] = None
    siliconflow_key: Optional[str] = None
    siliconflow_voice_aliases: Optional[Dict[str, str]] = None
    minimax_tts_key: Optional[str] = None
    minimax_tts_model: Optional[str] = None
    minimax_aion_voice_id: Optional[str] = None
    minimax_connor_voice_id: Optional[str] = None
    minimax_extra_voices: Optional[list[Dict[str, Any]]] = None
    gemini_free_key: Optional[str] = None
    tavily_api_key: Optional[str] = None
    netease_music_u: Optional[str] = None
    sentinel_route: Optional[str] = None
    sentinel_base_url: Optional[str] = None
    sentinel_api_key: Optional[str] = None
    sentinel_model: Optional[str] = None
    embedding_base_url: Optional[str] = None
    embedding_api_key: Optional[str] = None
    embedding_model: Optional[str] = None
    image_gen_provider: Optional[Literal['existing', 'codex', 'flowai', 'gemini']] = None
    flowai_image_model: Optional[Annotated[str, AfterValidator(validate_flowai_model)]] = None
    image_gen_api_presets: Optional[list[Dict[str, Any]]] = None
    image_gen_active_preset_id: Optional[str] = None
    luckin_mcp_enabled: Optional[bool] = None
    luckin_mcp_token: Optional[str] = None
    luckin_default_longitude: Optional[str] = None
    luckin_default_latitude: Optional[str] = None
    luckin_default_shop_keyword: Optional[str] = None
    custom_model_routes: Optional[list[Dict[str, Any]]] = None
    clear_secrets: Optional[list[str]] = None

class HomeLayoutUpdate(BaseModel):
    version: Optional[int] = 3
    positions: Dict[str, Any] = Field(default_factory=dict)
    folders: Dict[str, Any] = Field(default_factory=dict)

def _normalize_home_layout(payload: Any) -> Dict[str, Any]:
    positions = payload.get("positions", {}) if isinstance(payload, dict) else {}
    raw_folders = payload.get("folders", {}) if isinstance(payload, dict) else {}
    normalized: Dict[str, int] = {}
    if isinstance(positions, dict):
        for app_id, cell in positions.items():
            if not isinstance(app_id, str) or not app_id.strip():
                continue
            try:
                cell_index = int(cell)
            except (TypeError, ValueError):
                continue
            if 0 <= cell_index <= 4095:
                normalized[app_id] = cell_index

    normalized_folders: Dict[str, Dict[str, Any]] = {}
    if isinstance(raw_folders, dict):
        for raw_id, folder in raw_folders.items():
            if not isinstance(raw_id, str) or not raw_id.strip() or len(raw_id) > 64:
                continue
            if not isinstance(folder, dict):
                continue
            folder_id = raw_id.strip()
            raw_name = folder.get("name")
            name = raw_name.strip()[:24] if isinstance(raw_name, str) and raw_name.strip() else "文件夹"

            def _parse_span(val: Any) -> Optional[int]:
                if isinstance(val, bool) or val is None:
                    return None
                try:
                    return int(val)
                except (TypeError, ValueError):
                    return None

            raw_w = _parse_span(folder.get("spanW"))
            raw_h = _parse_span(folder.get("spanH"))
            if folder.get("size") == "large" or (raw_w is not None and raw_w >= 2) or (raw_h is not None and raw_h >= 2):
                size = "large"
                span_w = max(2, min(4, raw_w)) if raw_w is not None else 2
                span_h = max(2, min(3, raw_h)) if raw_h is not None else 2
            else:
                size = "small"
                span_w = 1
                span_h = 1

            raw_apps = folder.get("apps", [])
            apps: list[str] = []
            seen_apps: set[str] = set()
            if isinstance(raw_apps, list):
                for item in raw_apps:
                    if not isinstance(item, str):
                        continue
                    app_id = item.strip()
                    if not app_id or app_id in seen_apps:
                        continue
                    seen_apps.add(app_id)
                    apps.append(app_id)
                    if len(apps) >= 64:
                        break
            normalized_folders[folder_id] = {
                "id": folder_id,
                "name": name,
                "size": size,
                "spanW": span_w,
                "spanH": span_h,
                "apps": apps,
            }

    return {"version": 3, "positions": normalized, "folders": normalized_folders}

@router.get("/api/home/layout")
async def get_home_layout():
    return _normalize_home_layout(SETTINGS.get("home_layout", {}))

@router.put("/api/home/layout")
async def update_home_layout(body: HomeLayoutUpdate):
    payload = body.model_dump() if hasattr(body, "model_dump") else body.dict()
    layout = _normalize_home_layout(payload)
    config.apply_settings({"home_layout": layout})
    return {"ok": True, "layout": layout}

_ELEVENLABS_FIELDS = (
    "elevenlabs_tts_key",
    "elevenlabs_tts_model",
    "elevenlabs_aion_voice_id",
    "elevenlabs_connor_voice_id",
)
_MINIMAX_FIELDS = (
    "minimax_tts_key",
    "minimax_tts_model",
    "minimax_aion_voice_id",
    "minimax_connor_voice_id",
)


def _adapter_integration_updates(updates: Dict[str, Any]) -> Dict[str, Any]:
    """Enable adapters whose key/provider/voice is being configured.

    Clearing a value never disables the integration; readiness then reports the
    missing key. This keeps the settings UI and the registry in agreement.
    """
    integration_updates: Dict[str, Any] = {}

    def enable(section: str) -> None:
        integration_updates.setdefault(section, {})["enabled"] = True

    if any(str(updates.get(field) or "").strip() for field in _ELEVENLABS_FIELDS):
        enable("elevenlabs")
    if any(str(updates.get(field) or "").strip() for field in _MINIMAX_FIELDS):
        enable("minimax_tts")
    if updates.get("asr_provider") == "dashscope":
        enable("dashscope_asr")
    if updates.get("image_gen_provider") == "codex":
        enable("codex_image")
    if updates.get("image_gen_provider") == "flowai":
        enable("flowwall_image")
    # Lyria reuses the Gemini key.
    if str(updates.get("gemini_key") or "").strip():
        enable("lyria_song")
    return integration_updates


def _submitted(body: Any, field: str) -> bool:
    """True when the client explicitly sent a non-null value for ``field``.

    ``model_fields_set`` distinguishes "absent" from an explicit ``null``; both
    leave the stored value untouched.
    """
    fields_set = getattr(body, "model_fields_set", None)
    if fields_set is None:
        fields_set = getattr(body, "__fields_set__", ())
    return field in fields_set and getattr(body, field) is not None


def _hydrate_secret_items(submitted: Any, stored: Any) -> Any:
    """Copy stored ``api_key`` values into submitted items that omit the key.

    Items are matched by ``id``. Absent/``None`` keys are hydrated (keep); an
    explicit ``""`` is left alone (clear). An echoed ``api_key_masked`` is
    ignored so a mask can never be persisted as a real key.
    """
    if not isinstance(submitted, list):
        return submitted
    stored_keys = {}
    for item in stored or []:
        if not isinstance(item, dict):
            continue
        item_id = str(item.get("id") or "").strip()
        if item_id:
            stored_keys[item_id] = str(item.get("api_key") or "")
    hydrated = []
    for item in submitted:
        if not isinstance(item, dict):
            hydrated.append(item)
            continue
        clone = dict(item)
        clone.pop("api_key_masked", None)
        if clone.get("api_key") is None:
            stored_key = stored_keys.get(str(clone.get("id") or "").strip())
            if stored_key is not None:
                clone["api_key"] = stored_key
        hydrated.append(clone)
    return hydrated


def _stored_image_presets() -> list[dict]:
    """Presets from the store, with nested keys hydrated from the secret store."""
    snapshot = config.config_snapshot()
    presets: list[dict] = []
    for item in snapshot.get("models", {}).get("image_presets") or []:
        clone = copy.deepcopy(item)
        clone["api_key"] = config.get_secret(
            f"image_gen_api_presets.{clone.get('id', '')}.api_key"
        )
        presets.append(clone)
    return presets


def _stored_active_preset(presets: list[dict]) -> Optional[dict]:
    active_id = str(
        config.config_snapshot().get("models", {}).get("image_active_preset_id") or ""
    ).strip()
    if active_id:
        for preset in presets:
            if preset["id"] == active_id:
                return preset
    return presets[0] if presets else None


def _stored_custom_routes() -> list[dict]:
    routes: list[dict] = []
    for item in config.config_snapshot().get("models", {}).get("custom_routes") or []:
        clone = copy.deepcopy(item)
        clone["api_key"] = config.get_secret(
            f"custom_model_routes.{clone.get('id', '')}.api_key"
        )
        routes.append(clone)
    return routes


def _preset_response() -> dict:
    """The shared preset-bearing response shape for the three PUT endpoints."""
    presets = _stored_image_presets()
    active_image_preset = _stored_active_preset(presets)
    return serialize_settings_response({
        "ok": True,
        "image_gen_api_presets": presets,
        "image_gen_active_preset_id": active_image_preset["id"] if active_image_preset else "",
    })


@router.get("/api/settings")
async def get_settings():
    try:
        from chatroom import get_chatroom_names
        _user_name, minimax_aion_name, minimax_connor_name = get_chatroom_names()
    except Exception:
        minimax_aion_name, minimax_connor_name = "AI", "第二AI"
    image_presets = _stored_image_presets()
    active_image_preset = _stored_active_preset(image_presets)
    flat = config.config_snapshot_flat()

    def cfg(name: str, default: Any = "") -> Any:
        return flat.get(name, default)

    def secret(name: str) -> str:
        return config.get_secret(name)

    payload = {name: secret(name) for name in config.TOP_LEVEL_SECRET_NAMES}
    payload.update({
        **{
            field: cfg(field, "openai" if field == "asr_provider" else "")
            for field in ASR_FIELDS
        },
        "asr_api_key": secret("asr_api_key"),
        "elevenlabs_tts_model": cfg("elevenlabs_tts_model", "eleven_v4"),
        "elevenlabs_aion_voice_id": cfg("elevenlabs_aion_voice_id", ""),
        "elevenlabs_connor_voice_id": cfg("elevenlabs_connor_voice_id", ""),
        "minimax_tts_model": cfg("minimax_tts_model", "speech-2.8-hd"),
        "minimax_aion_voice_id": cfg("minimax_aion_voice_id", ""),
        "minimax_connor_voice_id": cfg("minimax_connor_voice_id", ""),
        "minimax_extra_voices": _normalize_minimax_extra_voices(
            cfg("minimax_extra_voices", []), strict=False
        ),
        "siliconflow_voice_aliases": _normalize_siliconflow_voice_aliases(
            cfg("siliconflow_voice_aliases", {})
        ),
        "minimax_aion_name": minimax_aion_name,
        "minimax_connor_name": minimax_connor_name,
        "sentinel_route": normalize_sentinel_route(cfg("sentinel_route")),
        "sentinel_base_url": cfg("sentinel_base_url", ""),
        "sentinel_model": cfg("sentinel_model", ""),
        "embedding_base_url": cfg("embedding_base_url", ""),
        "embedding_model": cfg("embedding_model", ""),
        "image_gen_provider": cfg("image_gen_provider", "existing"),
        "flowai_image_model": cfg("flowai_image_model", "gpt_image2_5_flare"),
        "image_gen_api_presets": image_presets,
        "image_gen_active_preset_id": active_image_preset["id"] if active_image_preset else "",
        "luckin_mcp_enabled": cfg("luckin_mcp_enabled", False),
        "luckin_default_longitude": cfg("luckin_default_longitude", ""),
        "luckin_default_latitude": cfg("luckin_default_latitude", ""),
        "luckin_default_shop_keyword": cfg("luckin_default_shop_keyword", ""),
        "custom_model_routes": _stored_custom_routes(),
        "secrets_configured": config.secrets_configured(),
        "secret_sources": config.secret_sources(),
        "config_schema_version": config.CONFIG_SCHEMA_VERSION,
        "legacy_import_detected": config.legacy_import_detected(),
        # Pure-local status: no network or optional imports. The Codex script
        # probe is warmed at startup and cached; dependency groups are reported
        # from the single table, registry statuses own the six capabilities,
        # out-of-scope integrations stay with the integration registry.
        "dependencies": dependency_groups.dependency_statuses(),
        "integrations": {
            **integration_registry.integration_statuses(
                config_snapshot=config.config_snapshot(),
                get_secret=config.get_secret,
            ),
            **_provider_integration_statuses(),
        },
    })
    return serialize_settings_response(payload)


@router.put("/api/settings")
async def update_settings(body: SettingsUpdate):
    # Unknown top-level fields are typos, not silently ignored settings. Known
    # secret names (for example a newly added integration key) still pass.
    updates: Dict[str, Any] = {}
    for key, value in dict(getattr(body, "model_extra", None) or {}).items():
        if config.is_known_secret_name(key):
            if value is not None:
                updates[key] = value if isinstance(value, str) else str(value)
            continue
        raise HTTPException(status_code=400, detail=f"未知配置字段: {key}")

    clear_secrets: list[str] = []
    for name in body.clear_secrets or []:
        if not isinstance(name, str) or not config.is_known_secret_name(name):
            raise HTTPException(status_code=400, detail=f"未知密钥名: {name}")
        if name not in clear_secrets:
            clear_secrets.append(name)

    flat = config.config_snapshot_flat()

    def current(key: str, default: Any = "") -> Any:
        return flat.get(key, default)

    def current_secret(name: str) -> str:
        if name in clear_secrets:
            return ""
        return config.get_secret(name)

    # ── ASR ──────────────────────────────────────────────────────────────
    if any(_submitted(body, field) for field in ASR_FIELDS):
        proposed = {
            field: (
                getattr(body, field) if _submitted(body, field)
                else current_secret(field) if field == "asr_api_key"
                else current(field)
            )
            for field in ASR_FIELDS
        }
        try:
            updates.update(normalize_asr_settings(proposed))
        except (ValueError, httpx.InvalidURL) as error:
            raise HTTPException(status_code=400, detail=str(error))

    # ── Image presets ──────────────────────────────────────────────────
    stored_presets = _stored_image_presets()
    stored_preset_ids = {str(p["id"]) for p in stored_presets}
    pending_presets: Optional[list[Dict[str, Any]]] = None
    pending_active_preset: Optional[Dict[str, Any]] = None
    pending_active_id: Optional[str] = None
    has_preset_update = False

    if body.image_gen_api_presets is not None:
        submitted_presets = _hydrate_secret_items(
            body.image_gen_api_presets, stored_presets
        )
        try:
            # Missing keys are hydrated from the secret store by id above, so
            # structural validation can allow an explicit empty key (clear)
            # and the new-entry rule below decides what is acceptable.
            pending_presets = normalize_image_gen_presets(
                submitted_presets, strict=True, require_key=False
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        for item in pending_presets:
            if item["id"] not in stored_preset_ids and not str(
                item.get("api_key") or ""
            ).strip():
                raise HTTPException(
                    status_code=400, detail="自定义生图线路需要填写 API Key"
                )
        if not pending_presets:
            pending_active_id = ""
            pending_active_preset = None
        else:
            requested_id = (body.image_gen_active_preset_id or "").strip() if body.image_gen_active_preset_id is not None else ""
            if requested_id:
                pending_active_preset = next((p for p in pending_presets if p["id"] == requested_id), None)
                if pending_active_preset is None:
                    raise HTTPException(status_code=400, detail="所选自定义生图线路不存在")
            else:
                current_id = str(current("image_gen_active_preset_id") or "").strip()
                pending_active_preset = next((p for p in pending_presets if p["id"] == current_id), pending_presets[0])
            pending_active_id = pending_active_preset["id"]
        has_preset_update = True
    elif body.image_gen_active_preset_id is not None:
        target_id = body.image_gen_active_preset_id.strip()
        if target_id:
            matched = next((p for p in stored_presets if p["id"] == target_id), None)
            if matched is None:
                raise HTTPException(status_code=400, detail="所选自定义生图线路不存在")
            pending_presets = stored_presets
            pending_active_preset = matched
            pending_active_id = matched["id"]
        elif not stored_presets:
            pending_presets = []
            pending_active_preset = None
            pending_active_id = ""
        else:
            raise HTTPException(status_code=400, detail="所选自定义生图线路不存在")
        has_preset_update = True

    # ── Voice models and ids ────────────────────────────────────────────
    if _submitted(body, "elevenlabs_tts_model") and body.elevenlabs_tts_model not in elevenlabs_tts.MODELS:
        raise HTTPException(400, "ElevenLabs 模型无效")
    for field in ("elevenlabs_aion_voice_id", "elevenlabs_connor_voice_id"):
        value = getattr(body, field)
        if _submitted(body, field) and value.strip() and not re.fullmatch(r"[A-Za-z0-9_-]{1,200}", value.strip()):
            raise HTTPException(400, "ElevenLabs 音色 ID 格式不正确")
    for field in ("elevenlabs_tts_key", "elevenlabs_tts_model", "elevenlabs_aion_voice_id", "elevenlabs_connor_voice_id"):
        if _submitted(body, field):
            updates[field] = getattr(body, field).strip()

    if _submitted(body, "minimax_tts_model") and body.minimax_tts_model not in MINIMAX_TTS_MODELS:
        raise HTTPException(status_code=400, detail="MiniMax 语音模型无效")
    for field, label in (
        ("minimax_aion_voice_id", "第一个 MiniMax 音色 ID"),
        ("minimax_connor_voice_id", "第二个 MiniMax 音色 ID"),
    ):
        value = getattr(body, field)
        if _submitted(body, field) and value.strip() and not MINIMAX_VOICE_ID_PATTERN.fullmatch(value.strip()):
            raise HTTPException(status_code=400, detail=f"{label}格式不正确")
    pending_minimax_extra_voices: Optional[list[Dict[str, str]]] = None
    if body.minimax_extra_voices is not None:
        try:
            pending_minimax_extra_voices = _normalize_minimax_extra_voices(
                body.minimax_extra_voices, strict=True
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    # ── Presets are persisted through the same store write ──────────────
    if has_preset_update:
        updates["image_gen_api_presets"] = pending_presets or []
        updates["image_gen_active_preset_id"] = pending_active_id or ""

    if _submitted(body, "image_gen_provider"):
        updates["image_gen_provider"] = body.image_gen_provider
    if _submitted(body, "flowai_image_model"):
        updates["flowai_image_model"] = body.flowai_image_model

    # ── Simple secrets and non-secret fields (3-state) ──────────────────
    luckin_changed = False
    for field in (
        "gemini_key",
        "siliconflow_key",
        "gemini_free_key",
        "tavily_api_key",
        "netease_music_u",
        "sentinel_api_key",
        "embedding_api_key",
        "luckin_mcp_token",
    ):
        if _submitted(body, field):
            updates[field] = getattr(body, field)
    if _submitted(body, "minimax_tts_key"):
        updates["minimax_tts_key"] = body.minimax_tts_key.strip()
    if _submitted(body, "minimax_tts_model"):
        updates["minimax_tts_model"] = body.minimax_tts_model
    if _submitted(body, "minimax_aion_voice_id"):
        updates["minimax_aion_voice_id"] = body.minimax_aion_voice_id.strip()
    if _submitted(body, "minimax_connor_voice_id"):
        updates["minimax_connor_voice_id"] = body.minimax_connor_voice_id.strip()
    if body.siliconflow_voice_aliases is not None:
        updates["siliconflow_voice_aliases"] = _merge_siliconflow_voice_aliases(
            current("siliconflow_voice_aliases", {}),
            body.siliconflow_voice_aliases,
        )
    if pending_minimax_extra_voices is not None:
        updates["minimax_extra_voices"] = pending_minimax_extra_voices
    if _submitted(body, "sentinel_route"):
        updates["sentinel_route"] = normalize_sentinel_route(body.sentinel_route)
    for field in ("sentinel_base_url", "sentinel_model", "embedding_base_url", "embedding_model"):
        if _submitted(body, field):
            updates[field] = getattr(body, field)
    if _submitted(body, "luckin_mcp_enabled"):
        luckin_changed = bool(current("luckin_mcp_enabled", False)) != body.luckin_mcp_enabled
        updates["luckin_mcp_enabled"] = body.luckin_mcp_enabled
    if _submitted(body, "luckin_mcp_token"):
        luckin_changed = luckin_changed or current_secret("luckin_mcp_token") != body.luckin_mcp_token
        updates["luckin_mcp_token"] = body.luckin_mcp_token
    for field in ("luckin_default_longitude", "luckin_default_latitude", "luckin_default_shop_keyword"):
        if _submitted(body, field):
            updates[field] = getattr(body, field)

    # ── Custom routes (nested hydration by id) ──────────────────────────
    if body.custom_model_routes is not None:
        stored_routes = _stored_custom_routes()
        submitted_routes = _hydrate_secret_items(
            body.custom_model_routes, stored_routes
        )
        stored_route_ids = {str(item.get("id") or "").strip() for item in stored_routes}
        for item in submitted_routes:
            if not isinstance(item, dict):
                continue
            item_id = str(item.get("id") or "").strip()
            if item_id in stored_route_ids:
                continue
            if not str(item.get("api_key") or "").strip():
                raise HTTPException(status_code=400, detail="自定义线路需要填写 API Key")
        updates["custom_model_routes"] = normalize_custom_model_routes(
            submitted_routes, hydrate_keys=False
        )

    netease_changed = False
    if _submitted(body, "netease_music_u"):
        netease_changed = current_secret("netease_music_u") != body.netease_music_u

    # ── Validate everything, then persist both files in one lock ────────
    try:
        config.apply_settings(
            updates,
            clear_secrets=clear_secrets,
            integration_updates=_adapter_integration_updates(updates),
        )
    except config.ConfigValidationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except config.ConfigLockTimeout as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc

    if netease_changed:
        try:
            from music import reload_login
            reload_login()
        except Exception:
            pass
    if luckin_changed:
        try:
            from luckin import LUCKIN_SERVER_NAME
            from mcp_client import mcp_manager
            await mcp_manager.disconnect(LUCKIN_SERVER_NAME)
        except Exception:
            pass
    return _preset_response()

# ── 温度设置 ──────────────────────────────────────
class TempUpdate(BaseModel):
    temperature: float

@router.put("/api/settings/temperature")
async def update_temperature(body: TempUpdate):
    config.apply_settings({"temperature": body.temperature})
    return _preset_response()

# ── 视频通话开关 ──────────────────────────────────
@router.get("/api/settings/video-call")
async def get_video_call_setting():
    return {"video_call_enabled": SETTINGS.get("video_call_enabled", True)}

class VideoCallToggle(BaseModel):
    enabled: bool

@router.put("/api/settings/video-call")
async def update_video_call_setting(body: VideoCallToggle):
    config.apply_settings({"video_call_enabled": body.enabled})
    return {"ok": True, "video_call_enabled": body.enabled}

# ── AI 生图开关 ───────────────────────────────────
@router.get("/api/settings/image-gen")
async def get_image_gen_setting():
    return {"image_gen_enabled": SETTINGS.get("image_gen_enabled", False)}

class ImageGenToggle(BaseModel):
    enabled: bool

@router.put("/api/settings/image-gen")
async def update_image_gen_setting(body: ImageGenToggle):
    config.apply_settings({"image_gen_enabled": body.enabled})
    return {"ok": True, "image_gen_enabled": body.enabled}

# ── CLI 工具调用开关（Gemini CLI / Antigravity CLI） ─────────────────
# ── AI song generation toggle ─────────────────────────────────
@router.get("/api/settings/song-gen")
async def get_song_gen_setting():
    return {"song_gen_enabled": SETTINGS.get("song_gen_enabled", False)}

class SongGenToggle(BaseModel):
    enabled: bool

@router.put("/api/settings/song-gen")
async def update_song_gen_setting(body: SongGenToggle):
    config.apply_settings(
        {"song_gen_enabled": body.enabled},
        integration_updates={"lyria_song": {"enabled": True}} if body.enabled else None,
    )
    return {"ok": True, "song_gen_enabled": body.enabled}

# ── 微信桥接设置 ─────────────────────────────────
class WeChatBridgeSettingsUpdate(BaseModel):
    enabled: Optional[bool] = None
    transport: Optional[str] = None
    webhook_enabled: Optional[bool] = None
    openclaw_enabled: Optional[bool] = None
    webhook_url: Optional[str] = None
    webhook_token: Optional[str] = None
    inbound_token: Optional[str] = None
    openclaw_home: Optional[str] = None
    context_stale_seconds: Optional[int] = None


class WeChatBridgeBindingCreate(BaseModel):
    source_type: Optional[str] = None
    source_id: Optional[str] = None
    ttl_seconds: Optional[int] = None


def _wechat_secret_shape(name: str) -> dict:
    """Masked / configured / source shape; never the raw token."""
    from settings_serialization import mask_secret

    value = config.get_secret(name)
    source = config.secret_sources().get(name, "none")
    return {
        "masked": mask_secret(value),
        "configured": bool(value),
        "source": source,
    }


def _wechat_bridge_payload() -> dict:
    """Compatibility payload for GET/PUT, with token shapes but no raw values."""
    from wechat_bridge import public_wechat_bindings
    from wechat_mode import public_wechat_modes
    import wechat_runtime

    section = config.get_integration("wechat")
    state = wechat_runtime.state()

    openclaw_accounts = []
    openclaw_status_error = ""
    try:
        from openclaw_weixin import summarize_accounts

        openclaw_accounts = summarize_accounts(section.get("openclaw_home") or None)
    except Exception as exc:
        openclaw_status_error = str(exc)

    pending = state.get("wechat_bridge_pending_bindings")
    if not isinstance(pending, dict):
        pending = {}
    webhook = _wechat_secret_shape("wechat_bridge_webhook_token")
    inbound = _wechat_secret_shape("wechat_bridge_inbound_token")
    legacy_enabled = bool(
        section.get("enabled")
        or section.get("webhook_enabled")
        or section.get("openclaw_enabled")
    )
    return {
        "wechat_bridge_enabled": legacy_enabled,
        "wechat_bridge_transport": section.get("transport", "webhook"),
        "wechat_bridge_webhook_enabled": bool(section.get("webhook_enabled")),
        "wechat_bridge_openclaw_enabled": bool(section.get("openclaw_enabled")),
        "wechat_bridge_webhook_url": section.get("webhook_url", ""),
        "wechat_bridge_openclaw_home": section.get("openclaw_home", ""),
        "wechat_bridge_context_stale_seconds": section.get(
            "context_stale_seconds", 15 * 60
        ),
        "wechat_bridge_webhook_token_masked": webhook["masked"],
        "wechat_bridge_webhook_token_configured": webhook["configured"],
        "wechat_bridge_webhook_token_source": webhook["source"],
        "wechat_bridge_inbound_token_masked": inbound["masked"],
        "wechat_bridge_inbound_token_configured": inbound["configured"],
        "wechat_bridge_inbound_token_source": inbound["source"],
        "wechat_bridge_last_send": state.get("wechat_bridge_last_send"),
        "openclaw_accounts": openclaw_accounts,
        "openclaw_status_error": openclaw_status_error,
        "bindings": public_wechat_bindings(settings=state),
        "modes": public_wechat_modes(state),
        "pending_bindings": list(pending.values()),
    }


@router.get("/api/settings/wechat-bridge")
async def get_wechat_bridge_setting():
    return _wechat_bridge_payload()


@router.put("/api/settings/wechat-bridge")
async def update_wechat_bridge_setting(body: WeChatBridgeSettingsUpdate):
    from settings_serialization import mask_secret

    section = config.get_integration("wechat")
    updates: Dict[str, Any] = {}
    clear_secrets: list[str] = []

    if body.transport is not None:
        transport = body.transport.strip().lower()
        if transport not in ("webhook", "openclaw"):
            raise HTTPException(status_code=400, detail="transport must be webhook or openclaw")
        updates["wechat_bridge_transport"] = transport

    webhook_enabled = (
        bool(body.webhook_enabled)
        if body.webhook_enabled is not None
        else bool(section.get("webhook_enabled"))
    )
    openclaw_enabled = (
        bool(body.openclaw_enabled)
        if body.openclaw_enabled is not None
        else bool(section.get("openclaw_enabled"))
    )
    if body.enabled is not None:
        # Legacy master switch: apply to the selected transport only.
        transport = updates.get(
            "wechat_bridge_transport", section.get("transport") or "webhook"
        )
        webhook_enabled = bool(body.enabled) and transport == "webhook"
        openclaw_enabled = bool(body.enabled) and transport == "openclaw"
    if (
        body.enabled is not None
        or body.webhook_enabled is not None
        or body.openclaw_enabled is not None
    ):
        updates["wechat_bridge_webhook_enabled"] = webhook_enabled
        updates["wechat_bridge_openclaw_enabled"] = openclaw_enabled
        updates["wechat_bridge_enabled"] = bool(
            webhook_enabled or openclaw_enabled
        )

    if body.webhook_url is not None:
        updates["wechat_bridge_webhook_url"] = body.webhook_url.strip()
    if body.openclaw_home is not None:
        updates["wechat_bridge_openclaw_home"] = body.openclaw_home.strip()
    if body.context_stale_seconds is not None:
        updates["wechat_bridge_context_stale_seconds"] = max(
            60, int(body.context_stale_seconds)
        )

    for field, name in (
        ("webhook_token", "wechat_bridge_webhook_token"),
        ("inbound_token", "wechat_bridge_inbound_token"),
    ):
        value = getattr(body, field)
        if value is None:
            continue
        value = value.strip()
        if not value:
            clear_secrets.append(name)
            continue
        # A masked value echoing back from the settings UI is never persisted.
        if "*" in value and value == mask_secret(config.get_secret(name)):
            continue
        updates[name] = value

    try:
        config.apply_settings(updates, clear_secrets=clear_secrets)
    except config.ConfigValidationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except config.ConfigLockTimeout as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc

    payload = _wechat_bridge_payload()
    payload["ok"] = True
    return payload


@router.post("/api/settings/wechat-bridge/bindings")
async def create_wechat_bridge_binding(body: WeChatBridgeBindingCreate):
    from wechat_bridge import create_wechat_pending_binding, get_recorded_wechat_route
    import wechat_runtime

    route = get_recorded_wechat_route()
    source_type = (body.source_type or route.get("source_type") or "").strip()
    source_id = (body.source_id or route.get("source_id") or "").strip()
    if not source_type or not source_id:
        raise HTTPException(status_code=400, detail="source_type and source_id are required when no recent WeChat route exists")

    config.apply_settings(
        {
            "wechat_bridge_enabled": True,
            "wechat_bridge_transport": "openclaw",
            "wechat_bridge_openclaw_enabled": True,
        }
    )
    state = wechat_runtime.state()
    pending = create_wechat_pending_binding(
        source_type=source_type,
        source_id=source_id,
        ttl_seconds=body.ttl_seconds or 10 * 60,
        settings=state,
    )
    wechat_runtime.save()
    return {
        "ok": True,
        "code": pending["code"],
        "source_type": pending["source_type"],
        "source_id": pending["source_id"],
        "expires_at": pending["expires_at"],
        "instruction": f"Send this in WeChat: bind {pending['code']}",
    }

# ── 桌宠开关 ──────────────────────────────────────
@router.get("/api/settings/pet")
async def get_pet_setting():
    return {"pet_enabled": SETTINGS.get("pet_enabled", False)}

class PetToggle(BaseModel):
    enabled: bool

@router.put("/api/settings/pet")
async def update_pet_setting(body: PetToggle):
    config.apply_settings({"pet_enabled": body.enabled})
    return {"ok": True, "pet_enabled": body.enabled}

# ── 健康数据分享开关 ──────────────────────────────
@router.get("/api/settings/health-share")
async def get_health_share_setting():
    return {"health_share_enabled": SETTINGS.get("health_share_enabled", False)}

class HealthShareToggle(BaseModel):
    enabled: bool

@router.put("/api/settings/health-share")
async def update_health_share_setting(body: HealthShareToggle):
    config.apply_settings({"health_share_enabled": body.enabled})
    await manager.broadcast({
        "type": "health_share_changed",
        "data": {"health_share_enabled": body.enabled},
    })
    await manager.broadcast({
        "type": "capability_config_changed",
        "data": {"key": "health_context", "enabled": body.enabled},
    })
    return {"ok": True, "health_share_enabled": body.enabled}

# ── 世界书 ────────────────────────────────────────
class WorldBookUpdate(BaseModel):
    ai_persona: str = ""
    user_persona: str = ""
    system_prompt: str = ""
    system_prompt_enabled: bool = True
    ai_name: str = "AI"
    user_name: str = "你"
    persona_schema_version: int = 1
    ai_persona_sections: Dict[str, str] = Field(default_factory=dict)
    user_persona_sections: Dict[str, str] = Field(default_factory=dict)
    creative_rules: str = ""
    persona_section_locks: Dict[str, Any] = Field(default_factory=dict)
    persona_evolution_enabled: bool = False

@router.get("/api/worldbook")
async def get_worldbook():
    return load_worldbook()

@router.put("/api/worldbook")
async def update_worldbook(body: WorldBookUpdate):
    current = load_worldbook()
    payload = body.model_dump() if hasattr(body, "model_dump") else body.dict()
    current.update(payload)
    save_worldbook(current)
    return _preset_response()

# ── 聊天状态 ──────────────────────────────────────
@router.get("/api/chat_status")
async def get_chat_status_api():
    return load_chat_status()

# ── TTS 语音合成 ──────────────────────────────────
class TTSRequest(BaseModel):
    text: str
    voice: str = ""
    msg_id: Optional[str] = None

@router.post("/api/tts")
async def tts_synthesize(body: TTSRequest):
    if body.voice.startswith("elevenlabs:"):
        if not config.integration_enabled("elevenlabs"):
            raise HTTPException(400, "ElevenLabs 语音集成未开启")
        if not get_key("elevenlabs"):
            raise HTTPException(400, "未配置 ElevenLabs API Key")
    if body.voice.startswith(MINIMAX_VOICE_PREFIX):
        if not config.integration_enabled("minimax_tts"):
            return Response(content=json.dumps({"error": "MiniMax 语音集成未开启"}), status_code=400, media_type="application/json")
        if not get_key("minimax"):
            return Response(content=json.dumps({"error": "未配置 MiniMax 订阅 Key"}), status_code=400, media_type="application/json")
    if not body.voice.startswith(("edge:", MINIMAX_VOICE_PREFIX, "elevenlabs:")) and not get_key("siliconflow"):
        return Response(content=json.dumps({"error": "未配置硅基流动 API Key"}), status_code=400, media_type="application/json")
    if not body.text.strip():
        return Response(content=json.dumps({"error": "文本不能为空"}), status_code=400, media_type="application/json")
    if not body.voice:
        return Response(content=json.dumps({"error": "未选择语音"}), status_code=400, media_type="application/json")
    try:
        audio_data = await _request_tts_audio(body.text.strip(), body.voice)
        if not audio_data:
            return Response(content=json.dumps({"error": "语音合成失败，请稍后重试"}), status_code=502, media_type="application/json")
        # 如果提供了 msg_id，将音频缓存到服务器
        if body.msg_id:
            import re
            safe_id = re.sub(r'[^a-zA-Z0-9_\-]', '', body.msg_id)
            if safe_id:
                cache_path = TTS_CACHE_DIR / f"{safe_id}.mp3"
                cache_path.write_bytes(audio_data)
                cleanup_tts_cache_dir(TTS_CACHE_DIR, TTS_CACHE_MAX_BYTES, skip={cache_path})
        return Response(content=audio_data, media_type="audio/mpeg")
    except Exception as e:
        return Response(content=json.dumps({"error": str(e)}), status_code=500, media_type="application/json")

@router.get("/api/tts/segments/{msg_id}")
async def tts_segments(msg_id: str):
    from theater_tts_cache import list_message_audio_segments
    if not re.fullmatch(r"[A-Za-z0-9_-]+", msg_id):
        raise HTTPException(400, "Invalid message id")
    return {"urls": [f"/api/tts/audio/{path.stem}"
                     for _, path in list_message_audio_segments(msg_id, TTS_CACHE_DIR)]}


@router.head("/api/tts/audio/{msg_id}")
@router.get("/api/tts/audio/{msg_id}")
async def tts_audio(msg_id: str):
    import re
    safe_id = re.sub(r'[^a-zA-Z0-9_\-]', '', msg_id)
    if not safe_id:
        return Response(status_code=404)
    cache_path = TTS_CACHE_DIR / f"{safe_id}.mp3"
    if safe_id.endswith('_expressive'):
        saved_path = EXPRESSIVE_VOICE_DIR / f"{safe_id}.mp3"
        if saved_path.exists():
            cache_path = saved_path
    if not cache_path.exists():
        return Response(status_code=404)
    return FileResponse(cache_path, media_type="audio/mpeg", filename=f"{safe_id}.mp3")

@router.head("/api/theater/tts/audio/{msg_id}")
@router.get("/api/theater/tts/audio/{msg_id}")
async def theater_tts_audio(msg_id: str):
    import re
    safe_id = re.sub(r'[^a-zA-Z0-9_\-]', '', msg_id)
    if not safe_id:
        return Response(status_code=404)
    cache_path = THEATER_TTS_CACHE_DIR / f"{safe_id}.mp3"
    if not cache_path.exists():
        return Response(status_code=404)
    return FileResponse(cache_path, media_type="audio/mpeg", filename=f"{safe_id}.mp3")

def _tts_provider_statuses() -> dict[str, Any]:
    """TTS readiness from the Registry.

    The snapshot/secret inputs come from the module-level accessors so existing
    settings patches keep describing the effective configuration; the readiness
    decision itself is never reimplemented here.
    """
    elevenlabs = config.integration_enabled("elevenlabs")
    snapshot = {
        "integrations": {
            "minimax_tts": {"enabled": config.integration_enabled("minimax_tts")},
            "elevenlabs": {
                "enabled": elevenlabs,
                "expressive_voice_enabled": bool(
                    config.get_integration("elevenlabs").get(
                        "expressive_voice_enabled"
                    )
                ),
            },
        }
    }
    secrets = {
        "siliconflow_key": get_key("siliconflow"),
        "minimax_tts_key": get_key("minimax"),
        "elevenlabs_tts_key": get_key("elevenlabs"),
    }

    def secret(name: str) -> str:
        return secrets.get(name, config.get_secret(name))

    registry = build_provider_registry(
        snapshot,
        secret,
        probes={"find_spec": importlib.util.find_spec, "which": shutil.which},
    )
    return {
        status.provider: status
        for status in registry.statuses()
        if status.capability == "tts"
    }


MINIMAX_VOICE_ID_PATTERN = re.compile(r"^[A-Za-z][A-Za-z0-9_-]{7,255}$")


def _normalize_minimax_extra_voices(raw: Any, *, strict: bool = False) -> list[dict[str, str]]:
    if not isinstance(raw, list):
        if strict:
            raise ValueError("MiniMax 扩展音色列表格式不正确")
        return []
    normalized: list[dict[str, str]] = []
    seen_ids: set[str] = set()
    for item in raw:
        if not isinstance(item, dict):
            if strict:
                raise ValueError("MiniMax 扩展音色项格式不正确")
            continue
        name = str(item.get("name") or "").strip()[:80]
        voice_id = str(item.get("voice_id") or "").strip()
        if not name and not voice_id:
            continue
        if not voice_id:
            if strict:
                raise ValueError("请填写新增 MiniMax 音色的 voice_id，或删除空白行")
            continue
        if not MINIMAX_VOICE_ID_PATTERN.fullmatch(voice_id):
            if strict:
                raise ValueError(f"新增 MiniMax 音色「{name or voice_id}」的 voice_id 格式不正确")
            continue
        if voice_id in seen_ids:
            continue
        seen_ids.add(voice_id)
        normalized.append({"name": name, "voice_id": voice_id})
        if len(normalized) >= 50:
            break
    return normalized


def _normalize_siliconflow_voice_aliases(raw: Any) -> Dict[str, str]:
    if not isinstance(raw, dict):
        return {}
    normalized: Dict[str, str] = {}
    for key, value in raw.items():
        if not isinstance(key, str) or not isinstance(value, str):
            continue
        uri = key.strip()
        alias = value.strip()[:80]
        if not uri or len(uri) > 512 or not alias:
            continue
        normalized[uri] = alias
        if len(normalized) >= 200:
            break
    return normalized


def _merge_siliconflow_voice_aliases(existing: Any, updates: Any) -> Dict[str, str]:
    merged = _normalize_siliconflow_voice_aliases(existing)
    if not isinstance(updates, dict):
        return merged
    for key, value in updates.items():
        if not isinstance(key, str):
            continue
        uri = key.strip()
        if not uri or len(uri) > 512:
            continue
        alias = str(value or "").strip()[:80] if value is not None else ""
        if alias:
            if uri in merged or len(merged) < 200:
                merged[uri] = alias
        else:
            merged.pop(uri, None)
    return merged


def _siliconflow_voice_id(voice: Any) -> str:
    if not isinstance(voice, dict):
        return ""
    return str(
        voice.get("uri") or voice.get("customized_model_id") or voice.get("name") or ""
    ).strip()


def _decorate_siliconflow_voices(voices: list, aliases: Dict[str, str]) -> list[dict]:
    decorated: list[dict] = []
    for item in voices:
        if not isinstance(item, dict):
            continue
        vid = _siliconflow_voice_id(item)
        original_name = str(item.get("customName") or item.get("name") or vid).strip()
        alias = aliases.get(vid, "") if vid else ""
        decorated.append({
            **item,
            "id": vid,
            "provider": "siliconflow",
            "originalName": original_name,
            "alias": alias,
            "customName": alias or original_name,
        })
    return decorated


async def _fetch_siliconflow_voices() -> tuple[list[dict], str]:
    if not get_key("siliconflow"):
        return [], ""
    try:
        raw_voices = await list_provider_voices("siliconflow")
        if not isinstance(raw_voices, list):
            raw_voices = []
        aliases = _normalize_siliconflow_voice_aliases(SETTINGS.get("siliconflow_voice_aliases"))
        return _decorate_siliconflow_voices(raw_voices, aliases), ""
    except Exception:
        return [], "硅基流动音色暂时不可用。"


@router.get("/api/tts/voices")
async def tts_voice_list():
    tts_status = _tts_provider_statuses()
    eleven_voices = []
    eleven_error = ""
    selected_eleven_ids = list(dict.fromkeys(
        voice_id for sender in ("aion", "connor")
        if (voice_id := str(SETTINGS.get(f"elevenlabs_{sender}_voice_id") or "").strip())
    ))
    if (
        selected_eleven_ids
        and tts_status["elevenlabs"].ready
    ):
        catalog = {}
        try:
            catalog = {v["uri"]: v for v in await elevenlabs_tts.list_voices()}
        except RuntimeError as exc:
            eleven_error = str(exc)
        for voice_id in selected_eleven_ids:
            uri = elevenlabs_tts.VOICE_PREFIX + voice_id
            eleven_voices.append(catalog.get(uri) or {"uri": uri, "customName": voice_id, "provider": "elevenlabs"})
    edge_voices = [
        v for v in EDGE_VOICES if v["uri"] in SETTINGS.get("edge_tts_favorites", [])
    ]
    minimax_voices = []
    if tts_status["minimax"].ready:
        try:
            from chatroom import get_chatroom_names
            _user_name, aion_name, connor_name = get_chatroom_names()
        except Exception:
            aion_name, connor_name = "AI", "第二AI"
        seen_minimax_ids: set[str] = set()
        for voice_id, name in (
            (str(SETTINGS.get("minimax_aion_voice_id") or "").strip(), aion_name),
            (str(SETTINGS.get("minimax_connor_voice_id") or "").strip(), connor_name),
        ):
            if voice_id and voice_id not in seen_minimax_ids:
                seen_minimax_ids.add(voice_id)
                minimax_voices.append({
                    "uri": f"{MINIMAX_VOICE_PREFIX}{voice_id}",
                    "customName": f"{name} · 克隆音色",
                    "provider": "minimax",
                })
        for item in _normalize_minimax_extra_voices(SETTINGS.get("minimax_extra_voices"), strict=False):
            voice_id = item["voice_id"]
            if voice_id in seen_minimax_ids:
                continue
            seen_minimax_ids.add(voice_id)
            minimax_voices.append({
                "uri": f"{MINIMAX_VOICE_PREFIX}{voice_id}",
                "customName": item["name"] or voice_id,
                "provider": "minimax",
            })
    if not tts_status["siliconflow"].ready:
        return {"voices": minimax_voices + eleven_voices + edge_voices, "error": eleven_error}
    try:
        raw_voices = await list_provider_voices("siliconflow")
        voices = _decorate_siliconflow_voices(
            raw_voices if isinstance(raw_voices, list) else [],
            _normalize_siliconflow_voice_aliases(SETTINGS.get("siliconflow_voice_aliases")),
        )
        return {"voices": voices + minimax_voices + eleven_voices + edge_voices, "error": eleven_error}
    except Exception:
        return {"voices": minimax_voices + eleven_voices + edge_voices, "error": "硅基流动音色暂时不可用。" + eleven_error}


@router.get("/api/tts/siliconflow-voices")
async def siliconflow_voice_catalog():
    aliases = _normalize_siliconflow_voice_aliases(SETTINGS.get("siliconflow_voice_aliases"))
    if not get_key("siliconflow"):
        return {
            "voices": [],
            "aliases": aliases,
            "has_key": False,
            "error": "请先在下方「API 与基础账号」中配置硅基流动 API Key 并保存",
        }
    voices, error = await _fetch_siliconflow_voices()
    return {
        "voices": voices,
        "aliases": aliases,
        "has_key": True,
        "error": error,
    }


class SiliconFlowVoiceAliasesUpdate(BaseModel):
    aliases: Dict[str, str] = Field(default_factory=dict)
    replace: bool = False


@router.put("/api/tts/siliconflow-voices/aliases")
async def update_siliconflow_voice_aliases(body: SiliconFlowVoiceAliasesUpdate):
    if body.replace:
        updated_aliases = _normalize_siliconflow_voice_aliases(body.aliases)
    else:
        updated_aliases = _merge_siliconflow_voice_aliases(
            SETTINGS.get("siliconflow_voice_aliases"),
            body.aliases,
        )
    config.apply_settings({"siliconflow_voice_aliases": updated_aliases})
    return {"ok": True, "aliases": _normalize_siliconflow_voice_aliases(SETTINGS.get("siliconflow_voice_aliases"))}


@router.get("/api/tts/elevenlabs-voices")
async def elevenlabs_voice_catalog():
    try:
        return {"voices": await elevenlabs_tts.list_voices()}
    except RuntimeError as exc:
        raise HTTPException(502, str(exc)) from None


@router.get("/api/tts/edge-voices")
async def edge_voice_catalog():
    favorites = SETTINGS.get("edge_tts_favorites", [])
    return {"voices": [{**v, "favorite": v["uri"] in favorites} for v in EDGE_VOICES]}


class EdgeVoiceFavorite(BaseModel):
    voice: str
    favorite: bool


@router.put("/api/tts/edge-voices")
async def set_edge_voice_favorite(body: EdgeVoiceFavorite):
    if body.voice not in {v["uri"] for v in EDGE_VOICES}:
        raise HTTPException(400, "请选择列表中的 Edge 音色")
    favorites = set(SETTINGS.get("edge_tts_favorites", []))
    if body.favorite:
        favorites.add(body.voice)
    else:
        favorites.discard(body.voice)
    config.apply_settings({
        "edge_tts_favorites": [
            v["uri"] for v in EDGE_VOICES if v["uri"] in favorites
        ]
    })
    return await edge_voice_catalog()
