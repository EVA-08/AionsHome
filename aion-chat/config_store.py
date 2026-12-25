"""Internal storage engine for ``config.json`` and ``secrets.json`` (#37).

This module is the only place allowed to read or write the two configuration
files. ``config`` is the public facade; business modules must never import
this module.

Design contract
---------------
* ``config.json`` stores non-secret overrides only, grouped as
  ``core`` / ``integrations`` / ``models``. Code owns the defaults.
* ``secrets.json`` stores flat secret names and never non-secret config.
* Both files carry ``schema_version``, validate with Pydantic
  (``extra="forbid"``), and are written through a same-directory temporary
  file + ``os.replace`` while holding a cross-process file lock plus an
  in-process thread lock.
* Every write validates the whole proposed state first; a failure leaves both
  files and the caller's in-memory snapshot untouched.
"""

from __future__ import annotations

import copy
import getpass
import json
import logging
import os
import re
import tempfile
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Literal, Mapping

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    SecretStr,
    ValidationError,
    field_validator,
    model_validator,
)

logger = logging.getLogger("config_store")

SCHEMA_VERSION = 1
CONFIG_FILENAME = "config.json"
SECRETS_FILENAME = "secrets.json"
LOCK_FILENAME = ".config.lock"
DEFAULT_LOCK_TIMEOUT = 10.0

# Retired Flow AI image models are migrated on load, matching the pre-P2
# behaviour that used to live in ``config.load_settings``.
RETIRED_FLOWAI_MODELS = (
    "jimeng_imgref_v4.5",
    "seedream_5_0_flash",
    "grok_imagine_image_2_0",
)
DEFAULT_FLOWAI_IMAGE_MODEL = "gpt_image2_5_flare"
IMAGE_PROVIDERS = ("existing", "codex", "flowai", "gemini")
SENTINEL_ROUTES = ("original", "codex_luna")


# ── Errors ───────────────────────────────────────────────────────────────────
class ConfigStoreError(Exception):
    """Base error for the configuration store."""


class ConfigValidationError(ConfigStoreError, ValueError):
    """The proposed configuration does not validate."""

    def __init__(self, message: str, errors: list[dict] | None = None):
        super().__init__(message)
        self.errors = errors or []

    @classmethod
    def from_pydantic(cls, label: str, exc: ValidationError) -> "ConfigValidationError":
        parts: list[str] = []
        for item in exc.errors():
            location = ".".join(str(part) for part in item.get("loc", ()))
            parts.append(f"{label}:{location}: {item.get('msg')}")
        return cls("; ".join(parts), errors=exc.errors())


class ConfigLockTimeout(ConfigStoreError, TimeoutError):
    """The configuration lock could not be acquired before its timeout."""


# ── Pydantic schema ──────────────────────────────────────────────────────────
class _StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class HomeFolderConfig(_StrictModel):
    id: str
    name: str
    size: Literal["small", "large"]
    spanW: int
    spanH: int
    apps: list[str] = Field(max_length=64)

    @field_validator("id", "name")
    @classmethod
    def _check_non_empty(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("字段不能为空")
        return value

    @field_validator("id")
    @classmethod
    def _check_id_length(cls, value: str) -> str:
        if len(value) > 64:
            raise ValueError("文件夹 id 不能超过 64 个字符")
        return value

    @model_validator(mode="after")
    def _check_span(self) -> "HomeFolderConfig":
        if self.size == "small":
            if self.spanW != 1 or self.spanH != 1:
                raise ValueError("小文件夹跨度必须为 1x1")
        elif not (2 <= self.spanW <= 4) or not (2 <= self.spanH <= 3):
            raise ValueError("大文件夹跨度必须在 2-4 列、2-3 行之间")
        return self


class HomeLayoutConfig(_StrictModel):
    version: int = 3
    positions: dict[str, int] = Field(default_factory=dict)
    folders: dict[str, HomeFolderConfig] = Field(default_factory=dict)

    @field_validator("version")
    @classmethod
    def _check_version(cls, value: int) -> int:
        if value not in (2, 3):
            raise ValueError(f"不支持的首页布局版本: {value}")
        return value

    @field_validator("folders")
    @classmethod
    def _check_folders(
        cls, value: dict[str, HomeFolderConfig]
    ) -> dict[str, HomeFolderConfig]:
        for key, folder in value.items():
            if not isinstance(key, str) or not key.strip() or len(key) > 64:
                raise ValueError(f"无效的文件夹 id: {key!r}")
            if folder.id != key:
                raise ValueError(f"文件夹 id 不一致: {key!r} != {folder.id!r}")
        return value


class IdleAutonomyConfig(_StrictModel):
    enabled: bool = False
    interval_minutes: int = 120
    interval_min_minutes: int = 120
    interval_max_minutes: int = 120
    actions: dict[str, bool] = Field(default_factory=dict)


class ProactiveCompanionshipConfig(_StrictModel):
    aion_enabled: bool = False
    connor_enabled: bool = False


class CoreConfig(_StrictModel):
    temperature: float | None = None
    video_call_enabled: bool = True
    image_gen_enabled: bool = False
    song_gen_enabled: bool = False
    health_share_enabled: bool = False
    pet_enabled: bool = False
    kitchen_enabled: bool = False
    activity_tracking_enabled: bool = False
    web_search_enabled: bool = True
    model: str = ""
    main_memory_model: str = ""
    memory_model: str = ""
    memory_recall_backend: str = ""
    memory_extraction_enabled: bool = False
    mood_status_default_hours: float = 12.0
    home_layout: HomeLayoutConfig = Field(default_factory=HomeLayoutConfig)
    capabilities: dict[str, Any] = Field(default_factory=dict)
    edge_tts_favorites: list[str] = Field(default_factory=list)
    siliconflow_voice_aliases: dict[str, str] = Field(default_factory=dict)
    toy_profile: str | None = None
    ankni_custom_phases: Any = None
    idle_autonomy: IdleAutonomyConfig = Field(default_factory=IdleAutonomyConfig)
    proactive_companionship: ProactiveCompanionshipConfig = Field(
        default_factory=ProactiveCompanionshipConfig
    )


class TavilyConfig(_StrictModel):
    enabled: bool = True


class LocationConfig(_StrictModel):
    enabled: bool = False
    home: dict[str, Any] = Field(default_factory=dict)
    thresholds: dict[str, Any] = Field(default_factory=dict)
    poi: dict[str, Any] = Field(default_factory=dict)
    quiet_hours: dict[str, Any] = Field(default_factory=dict)


class XhsTargetConfig(_StrictModel):
    user_id: str = ""
    resolved_user_id: str = ""
    nickname: str = ""
    profile_url: str = ""


class XhsConfig(_StrictModel):
    enabled: bool = False
    auto_enabled: bool = False
    allow_write_comments: bool = False
    targets: list[XhsTargetConfig] = Field(default_factory=list)
    free_roam_enabled: bool = True
    share_interesting_to_chat: bool = True
    parse_user_shared_links: bool = True
    min_auto_roam_interval_minutes: int = 30
    max_auto_roams_per_day: int = 10
    max_writes_per_day: int = 10
    risk_cooldown_minutes: int = 120
    task_instruction: str = ""
    use_following_list: bool = False
    max_following_pages: int = 3
    no_proxy: bool = True
    actors: dict[str, Any] = Field(default_factory=dict)
    # Cadence knobs imported from the legacy xhs_lite_config.json (#39).
    read_delay_min_seconds: float = 2.5
    read_delay_max_seconds: float = 6.5
    write_delay_seconds: float = 8.0
    max_comments_for_prompt: int = 20
    max_images_for_prompt: int = 3
    comment_signature_template: str = " ——{actor_name}"
    mention_include_comment_replies: bool = True
    mention_in_auto_roam: bool = False


class HomeAssistantConfig(_StrictModel):
    control_enabled: bool = False
    events_enabled: bool = False
    url: str = ""
    dry_run: bool = True
    allowed_domains: list[str] = Field(default_factory=list)


class WechatConfig(_StrictModel):
    # Independent transport switches drive readiness (#45). The legacy
    # ``enabled`` / ``transport`` pair stays readable for compatibility and is
    # translated during import, but never decides readiness.
    webhook_enabled: bool = False
    openclaw_enabled: bool = False
    enabled: bool = False
    transport: str = "webhook"
    webhook_url: str = ""
    openclaw_home: str = ""
    # Account ids found under the external OpenClaw directory. Tokens stay
    # external-owned and are never copied into secrets.json (#39).
    openclaw_account_ids: list[str] = Field(default_factory=list)
    context_stale_seconds: int = 15 * 60
    # Runtime state (routes, bindings, pending handshakes/images, last send,
    # mode sessions) lives in ``wechat_runtime.json``, never here.


class McpConfig(_StrictModel):
    servers: list[dict[str, Any]] = Field(default_factory=list)


class QqConfig(_StrictModel):
    enabled: bool = False
    app_ids: dict[str, Any] = Field(default_factory=dict)


class LuckinConfig(_StrictModel):
    enabled: bool = False
    longitude: str = ""
    latitude: str = ""
    shop_keyword: str = ""


class FundConfig(_StrictModel):
    enabled: bool = False
    tendency: str = ""


class NeteaseConfig(_StrictModel):
    enabled: bool = True


class TaobaoConfig(_StrictModel):
    enabled: bool = False
    transport: str = "native_bridge"
    url: str = ""
    cli: dict[str, Any] = Field(default_factory=dict)


class CodexImageConfig(_StrictModel):
    enabled: bool = False


class FlowwallImageConfig(_StrictModel):
    enabled: bool = False


class LyriaSongConfig(_StrictModel):
    enabled: bool = False


class AsrConfig(_StrictModel):
    provider: str = "openai"
    base_url: str = ""
    model: str = ""


class DashscopeAsrConfig(_StrictModel):
    enabled: bool = False


class MinimaxExtraVoiceConfig(_StrictModel):
    name: str = ""
    voice_id: str = ""


class MinimaxTtsConfig(_StrictModel):
    enabled: bool = False
    model: str = "speech-2.8-hd"
    aion_voice_id: str = ""
    connor_voice_id: str = ""
    extra_voices: list[MinimaxExtraVoiceConfig] = Field(default_factory=list)


class ElevenLabsConfig(_StrictModel):
    enabled: bool = False
    expressive_voice_enabled: bool = False
    model: str = "eleven_v4"
    aion_voice_id: str = ""
    connor_voice_id: str = ""


class AiTownMcpConfig(_StrictModel):
    enabled: bool = False


class LoungeMcpConfig(_StrictModel):
    enabled: bool = False


class LoungeReceptionsConfig(_StrictModel):
    enabled: bool = False


class IpwhoIsConfig(_StrictModel):
    enabled: bool = True


class CodexConfig(_StrictModel):
    home: str = ""


class IntegrationsConfig(_StrictModel):
    tavily: TavilyConfig = Field(default_factory=TavilyConfig)
    location: LocationConfig = Field(default_factory=LocationConfig)
    xhs: XhsConfig = Field(default_factory=XhsConfig)
    home_assistant: HomeAssistantConfig = Field(default_factory=HomeAssistantConfig)
    wechat: WechatConfig = Field(default_factory=WechatConfig)
    mcp: McpConfig = Field(default_factory=McpConfig)
    qq: QqConfig = Field(default_factory=QqConfig)
    luckin: LuckinConfig = Field(default_factory=LuckinConfig)
    fund: FundConfig = Field(default_factory=FundConfig)
    netease: NeteaseConfig = Field(default_factory=NeteaseConfig)
    taobao: TaobaoConfig = Field(default_factory=TaobaoConfig)
    codex: CodexConfig = Field(default_factory=CodexConfig)
    codex_image: CodexImageConfig = Field(default_factory=CodexImageConfig)
    flowwall_image: FlowwallImageConfig = Field(default_factory=FlowwallImageConfig)
    lyria_song: LyriaSongConfig = Field(default_factory=LyriaSongConfig)
    asr: AsrConfig = Field(default_factory=AsrConfig)
    dashscope_asr: DashscopeAsrConfig = Field(default_factory=DashscopeAsrConfig)
    minimax_tts: MinimaxTtsConfig = Field(default_factory=MinimaxTtsConfig)
    elevenlabs: ElevenLabsConfig = Field(default_factory=ElevenLabsConfig)
    ai_town_mcp: AiTownMcpConfig = Field(default_factory=AiTownMcpConfig)
    lounge_mcp: LoungeMcpConfig = Field(default_factory=LoungeMcpConfig)
    lounge_receptions: LoungeReceptionsConfig = Field(
        default_factory=LoungeReceptionsConfig
    )
    ipwho_is: IpwhoIsConfig = Field(default_factory=IpwhoIsConfig)


class CustomRouteModel(_StrictModel):
    key: str = ""
    model: str = ""
    vision: bool = True
    audio: bool = False
    video: bool = False
    use_default_reasoning_effort: bool = True
    reasoning_effort: str = "high"


class CustomRouteConfig(_StrictModel):
    id: str
    name: str = ""
    base_url: str
    models: list[CustomRouteModel] = Field(default_factory=list)

    @field_validator("models", mode="before")
    @classmethod
    def _coerce_string_models(cls, value: Any) -> Any:
        if isinstance(value, str):
            value = [value]
        if not isinstance(value, list):
            return value
        coerced: list[Any] = []
        for item in value:
            if isinstance(item, str):
                model_id = item.strip()
                if model_id:
                    coerced.append({"key": model_id, "model": model_id})
            else:
                coerced.append(item)
        return coerced


class ImagePresetConfig(_StrictModel):
    id: str
    name: str = ""
    base_url: str
    model: str


class SentinelConfig(_StrictModel):
    route: str = "original"
    base_url: str = ""
    model: str = ""


class EmbeddingConfig(_StrictModel):
    base_url: str = ""
    model: str = ""


def default_vertex_credentials_path() -> str:
    base = os.environ.get("LOCALAPPDATA")
    if base:
        return str(Path(base) / "AionsHome" / "credentials" / "vertex.json")
    return str(Path.home() / ".local" / "share" / "AionsHome" / "credentials" / "vertex.json")


class ModelsConfig(_StrictModel):
    custom_routes: list[CustomRouteConfig] = Field(default_factory=list)
    image_presets: list[ImagePresetConfig] = Field(default_factory=list)
    image_active_preset_id: str = ""
    image_provider: str = "existing"
    flowai_image_model: str = DEFAULT_FLOWAI_IMAGE_MODEL
    sentinel: SentinelConfig = Field(default_factory=SentinelConfig)
    embedding: EmbeddingConfig = Field(default_factory=EmbeddingConfig)
    vertex_credentials_path: str = Field(default_factory=default_vertex_credentials_path)
    # Optional per-capability defaults (capability -> provider id; chat holds a
    # model key) and explicit fallbacks (capability -> ordered provider/model
    # list). Both stay empty unless an operator writes them into config.json;
    # empty means "use the existing core default" and never changes behavior.
    defaults: dict[str, str] = Field(default_factory=dict)
    fallbacks: dict[str, list[str]] = Field(default_factory=dict)
    # Optional operator allowlist for the visible model catalog. An empty list
    # keeps the historical behaviour (every composed model is visible); a
    # non-empty list hides models whose provider is not named here.
    visible_providers: list[str] = Field(default_factory=list)

    @field_validator("visible_providers")
    @classmethod
    def _check_visible_providers(cls, value: list[str]) -> list[str]:
        cleaned: list[str] = []
        for item in value:
            provider = str(item or "").strip()
            if not provider:
                raise ValueError("models.visible_providers 不能包含空值")
            if provider not in cleaned:
                cleaned.append(provider)
        return cleaned

    @field_validator("image_provider")
    @classmethod
    def _check_image_provider(cls, value: str) -> str:
        if value not in IMAGE_PROVIDERS:
            raise ValueError(f"不支持的生图线路: {value}")
        return value


class ConfigFileModel(_StrictModel):
    schema_version: int
    core: CoreConfig = Field(default_factory=CoreConfig)
    integrations: IntegrationsConfig = Field(default_factory=IntegrationsConfig)
    models: ModelsConfig = Field(default_factory=ModelsConfig)

    @field_validator("schema_version")
    @classmethod
    def _check_schema_version(cls, value: int) -> int:
        if value != SCHEMA_VERSION:
            raise ValueError(
                f"schema_version: 不支持的版本 {value}，仅支持 {SCHEMA_VERSION}"
            )
        return value


# ── Secret names ─────────────────────────────────────────────────────────────
_TOP_LEVEL_SECRET_NAMES: tuple[str, ...] = (
    "gemini_key",
    "gemini_free_key",
    "siliconflow_key",
    "minimax_tts_key",
    "elevenlabs_tts_key",
    "tavily_api_key",
    "netease_music_u",
    "sentinel_api_key",
    "embedding_api_key",
    "asr_api_key",
    "luckin_mcp_token",
    "openrouter_key",
    "wechat_bridge_webhook_token",
    "wechat_bridge_inbound_token",
)

# Stable nested secret names owned by other integrations. They are accepted in
# secrets.json even though this ticket does not import them yet (T3 does).
_EXTRA_EXACT_SECRET_NAMES: tuple[str, ...] = (
    "integrations.location.amap_key",
    "integrations.xhs.cookie",
    "integrations.xhs.target_xsec_token",
    "integrations.home_assistant.token",
    "integrations.qq.app_secret",
    "integrations.wechat.webhook_token",
    "integrations.wechat.inbound_token",
)

_SECRET_NAME_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"^custom_model_routes\.[A-Za-z0-9_.-]+\.api_key$"),
    re.compile(r"^image_gen_api_presets\.[A-Za-z0-9_-]+\.api_key$"),
    re.compile(r"^integrations\.mcp\.servers\.[^.]+\.headers\..+$"),
    re.compile(r"^integrations\.qq\.app_ids\.[^.]+\.app_secret$"),
)

KNOWN_EXACT_SECRET_NAMES = frozenset(
    _TOP_LEVEL_SECRET_NAMES + _EXTRA_EXACT_SECRET_NAMES
)

# Flat top-level secret names exposed to the facade for ``secrets_configured``
# and ``secret_sources``. Ordered for stable response payloads.
TOP_LEVEL_SECRET_NAMES: tuple[str, ...] = tuple(_TOP_LEVEL_SECRET_NAMES)


def is_known_secret_name(name: str) -> bool:
    if name in KNOWN_EXACT_SECRET_NAMES:
        return True
    return any(pattern.match(name) for pattern in _SECRET_NAME_PATTERNS)


class SecretFileModel(_StrictModel):
    schema_version: int
    secrets: dict[str, SecretStr] = Field(default_factory=dict)

    @field_validator("schema_version")
    @classmethod
    def _check_schema_version(cls, value: int) -> int:
        if value != SCHEMA_VERSION:
            raise ValueError(
                f"schema_version: 不支持的版本 {value}，仅支持 {SCHEMA_VERSION}"
            )
        return value

    @field_validator("secrets")
    @classmethod
    def _check_secret_names(cls, value: dict[str, SecretStr]) -> dict[str, SecretStr]:
        for name in value:
            if not is_known_secret_name(name):
                raise ValueError(f"secrets.{name}: 未知密钥名")
        return value


# ── Flat settings ↔ nested override mapping ──────────────────────────────────
_FLAT_CONFIG_PATHS: dict[str, tuple[str, ...]] = {
    "temperature": ("core", "temperature"),
    "video_call_enabled": ("core", "video_call_enabled"),
    "image_gen_enabled": ("core", "image_gen_enabled"),
    "song_gen_enabled": ("core", "song_gen_enabled"),
    "health_share_enabled": ("core", "health_share_enabled"),
    "pet_enabled": ("core", "pet_enabled"),
    "kitchen_enabled": ("core", "kitchen_enabled"),
    "activity_tracking_enabled": ("core", "activity_tracking_enabled"),
    "web_search_enabled": ("core", "web_search_enabled"),
    "model": ("core", "model"),
    "main_memory_model": ("core", "main_memory_model"),
    "memory_model": ("core", "memory_model"),
    "memory_recall_backend": ("core", "memory_recall_backend"),
    "memory_extraction_enabled": ("core", "memory_extraction_enabled"),
    "mood_status_default_hours": ("core", "mood_status_default_hours"),
    "home_layout": ("core", "home_layout"),
    "ai_prompt_capabilities": ("core", "capabilities"),
    "edge_tts_favorites": ("core", "edge_tts_favorites"),
    "siliconflow_voice_aliases": ("core", "siliconflow_voice_aliases"),
    "toy_profile": ("core", "toy_profile"),
    "ankni_custom_phases": ("core", "ankni_custom_phases"),
    "idle_autonomy_enabled": ("core", "idle_autonomy", "enabled"),
    "idle_autonomy_interval_minutes": ("core", "idle_autonomy", "interval_minutes"),
    "idle_autonomy_interval_min_minutes": (
        "core",
        "idle_autonomy",
        "interval_min_minutes",
    ),
    "idle_autonomy_interval_max_minutes": (
        "core",
        "idle_autonomy",
        "interval_max_minutes",
    ),
    "idle_autonomy_actions": ("core", "idle_autonomy", "actions"),
    "proactive_companionship_aion_enabled": (
        "core",
        "proactive_companionship",
        "aion_enabled",
    ),
    "proactive_companionship_connor_enabled": (
        "core",
        "proactive_companionship",
        "connor_enabled",
    ),
    "asr_provider": ("integrations", "asr", "provider"),
    "asr_base_url": ("integrations", "asr", "base_url"),
    "asr_model": ("integrations", "asr", "model"),
    "minimax_tts_model": ("integrations", "minimax_tts", "model"),
    "minimax_aion_voice_id": ("integrations", "minimax_tts", "aion_voice_id"),
    "minimax_connor_voice_id": ("integrations", "minimax_tts", "connor_voice_id"),
    "minimax_extra_voices": ("integrations", "minimax_tts", "extra_voices"),
    "elevenlabs_tts_model": ("integrations", "elevenlabs", "model"),
    "elevenlabs_aion_voice_id": ("integrations", "elevenlabs", "aion_voice_id"),
    "elevenlabs_connor_voice_id": ("integrations", "elevenlabs", "connor_voice_id"),
    "luckin_mcp_enabled": ("integrations", "luckin", "enabled"),
    "luckin_default_longitude": ("integrations", "luckin", "longitude"),
    "luckin_default_latitude": ("integrations", "luckin", "latitude"),
    "luckin_default_shop_keyword": ("integrations", "luckin", "shop_keyword"),
    # Location (#43). ``amap_key`` is a secret and has no flat config mapping.
    "home_lng": ("integrations", "location", "home", "lng"),
    "home_lat": ("integrations", "location", "home", "lat"),
    "home_threshold": ("integrations", "location", "thresholds", "home_threshold"),
    "movement_threshold": (
        "integrations",
        "location",
        "thresholds",
        "movement_threshold",
    ),
    "heartbeat_outdoor_min": (
        "integrations",
        "location",
        "thresholds",
        "heartbeat_outdoor_min",
    ),
    "heartbeat_home_min": (
        "integrations",
        "location",
        "thresholds",
        "heartbeat_home_min",
    ),
    "poi_types": ("integrations", "location", "poi", "types"),
    "poi_radius": ("integrations", "location", "poi", "radius"),
    "quiet_hours_enabled": (
        "integrations",
        "location",
        "quiet_hours",
        "enabled",
    ),
    "quiet_hours_start": ("integrations", "location", "quiet_hours", "start"),
    "quiet_hours_end": ("integrations", "location", "quiet_hours", "end"),
    # Xiaohongshu (#43). ``cookie`` / ``target_xsec_token`` are secrets, and
    # ``enabled`` / target identity are handled through the nested integration
    # facade to avoid a generic ``enabled`` flat key.
    "auto_enabled": ("integrations", "xhs", "auto_enabled"),
    "allow_write_comments": ("integrations", "xhs", "allow_write_comments"),
    "free_roam_enabled": ("integrations", "xhs", "free_roam_enabled"),
    "share_interesting_to_chat": (
        "integrations",
        "xhs",
        "share_interesting_to_chat",
    ),
    "parse_user_shared_links": ("integrations", "xhs", "parse_user_shared_links"),
    "min_auto_roam_interval_minutes": (
        "integrations",
        "xhs",
        "min_auto_roam_interval_minutes",
    ),
    "max_auto_roams_per_day": ("integrations", "xhs", "max_auto_roams_per_day"),
    "max_writes_per_day": ("integrations", "xhs", "max_writes_per_day"),
    "risk_cooldown_minutes": ("integrations", "xhs", "risk_cooldown_minutes"),
    "task_instruction": ("integrations", "xhs", "task_instruction"),
    "use_following_list": ("integrations", "xhs", "use_following_list"),
    "max_following_pages": ("integrations", "xhs", "max_following_pages"),
    "no_proxy": ("integrations", "xhs", "no_proxy"),
    "actors": ("integrations", "xhs", "actors"),
    "read_delay_min_seconds": ("integrations", "xhs", "read_delay_min_seconds"),
    "read_delay_max_seconds": ("integrations", "xhs", "read_delay_max_seconds"),
    "write_delay_seconds": ("integrations", "xhs", "write_delay_seconds"),
    "max_comments_for_prompt": ("integrations", "xhs", "max_comments_for_prompt"),
    "max_images_for_prompt": ("integrations", "xhs", "max_images_for_prompt"),
    "comment_signature_template": (
        "integrations",
        "xhs",
        "comment_signature_template",
    ),
    "mention_include_comment_replies": (
        "integrations",
        "xhs",
        "mention_include_comment_replies",
    ),
    "mention_in_auto_roam": ("integrations", "xhs", "mention_in_auto_roam"),
    "wechat_bridge_enabled": ("integrations", "wechat", "enabled"),
    "wechat_bridge_transport": ("integrations", "wechat", "transport"),
    "wechat_bridge_webhook_enabled": (
        "integrations",
        "wechat",
        "webhook_enabled",
    ),
    "wechat_bridge_openclaw_enabled": (
        "integrations",
        "wechat",
        "openclaw_enabled",
    ),
    "wechat_bridge_webhook_url": ("integrations", "wechat", "webhook_url"),
    "wechat_bridge_openclaw_home": ("integrations", "wechat", "openclaw_home"),
    "wechat_bridge_context_stale_seconds": (
        "integrations",
        "wechat",
        "context_stale_seconds",
    ),
    "image_gen_provider": ("models", "image_provider"),
    "flowai_image_model": ("models", "flowai_image_model"),
    "image_gen_active_preset_id": ("models", "image_active_preset_id"),
    "sentinel_route": ("models", "sentinel", "route"),
    "sentinel_base_url": ("models", "sentinel", "base_url"),
    "sentinel_model": ("models", "sentinel", "model"),
    "embedding_base_url": ("models", "embedding", "base_url"),
    "embedding_model": ("models", "embedding", "model"),
    # Operator-only capability defaults/fallbacks. No settings UI writes these;
    # the flat mapping exists so settings saves never drop hand-edited values.
    "models_defaults": ("models", "defaults"),
    "models_fallbacks": ("models", "fallbacks"),
    "models_visible_providers": ("models", "visible_providers"),
}

# Flat keys stored as nested collections. They need custom splitting because
# their ``api_key`` members belong in secrets.json.
_NESTED_LIST_KEYS = frozenset({"custom_model_routes", "image_gen_api_presets"})
_NESTED_LIST_PATHS: dict[str, tuple[str, ...]] = {
    "custom_model_routes": ("models", "custom_routes"),
    "image_gen_api_presets": ("models", "image_presets"),
}

SUPPORTED_CONFIG_KEYS = frozenset(_FLAT_CONFIG_PATHS) | _NESTED_LIST_KEYS
SUPPORTED_SECRET_NAMES = KNOWN_EXACT_SECRET_NAMES
# Integration sections accepted by the nested facade (#43). Derived from the
# model so T8/T9 cannot drift from the schema.
INTEGRATION_SECTIONS = frozenset(IntegrationsConfig.model_fields)

# Environment allowlist (spec §6). Secret variables win over secrets.json;
# config variables overlay the effective configuration and are never written.
_SECRET_ENV_MAP: dict[str, str] = {
    "tavily_api_key": "TAVILY_API_KEY",
    "integrations.home_assistant.token": "HA_TOKEN",
}


def _parse_env_bool(raw: str) -> bool:
    value = raw.strip().lower()
    if value in {"1", "true", "yes", "on"}:
        return True
    if value in {"0", "false", "no", "off"}:
        return False
    raise ValueError(f"无效的布尔值: {raw}")


_ENV_CONFIG_MAP: dict[str, tuple[tuple[str, ...], Callable[[str], Any]]] = {
    "HA_URL": (("integrations", "home_assistant", "url"), lambda v: v.strip().rstrip("/")),
    "HA_DRY_RUN": (("integrations", "home_assistant", "dry_run"), _parse_env_bool),
    "CODEX_HOME": (("integrations", "codex", "home"), lambda v: v.strip()),
    "OPENCLAW_HOME": (("integrations", "wechat", "openclaw_home"), lambda v: v.strip()),
    "VERTEX_CREDENTIALS_PATH": (("models", "vertex_credentials_path"), lambda v: v.strip()),
}


# ── Small helpers ────────────────────────────────────────────────────────────
def _environ(environ: Mapping[str, str] | None) -> Mapping[str, str]:
    return os.environ if environ is None else environ


def _as_text(value: Any) -> str:
    return "" if value is None else str(value)


def _secret_text(value: SecretStr | str | None) -> str:
    if isinstance(value, SecretStr):
        return value.get_secret_value()
    return _as_text(value)


def _set_path(target: dict[str, Any], path: tuple[str, ...], value: Any) -> None:
    cursor = target
    for key in path[:-1]:
        child = cursor.get(key)
        if not isinstance(child, dict):
            child = {}
            cursor[key] = child
        cursor = child
    cursor[path[-1]] = value


def _merge_mapping(target: dict[str, Any], updates: Mapping[str, Any]) -> None:
    """Recursively merge ``updates`` into ``target`` (lists/scalars replace)."""
    for key, value in updates.items():
        existing = target.get(key)
        if isinstance(value, Mapping) and isinstance(existing, dict):
            _merge_mapping(existing, value)
        else:
            target[key] = copy.deepcopy(value)


def _get_path(source: Mapping[str, Any], path: tuple[str, ...]) -> tuple[bool, Any]:
    cursor: Any = source
    for key in path:
        if not isinstance(cursor, Mapping) or key not in cursor:
            return False, None
        cursor = cursor[key]
    return True, cursor


def _normalize_sentinel_route(value: Any) -> str:
    route = str(value or "original").strip().lower()
    return route if route in SENTINEL_ROUTES else "original"


def _clean_flat_value(key: str, value: Any) -> Any:
    if key == "sentinel_route":
        return _normalize_sentinel_route(value)
    if key == "image_gen_provider":
        provider = str(value or "").strip()
        return provider if provider in IMAGE_PROVIDERS else "existing"
    if key == "flowai_image_model":
        model = str(value or "").strip()
        if not model:
            return DEFAULT_FLOWAI_IMAGE_MODEL
        if model in RETIRED_FLOWAI_MODELS:
            return "seedream_5_5"
        return model
    return value


def config_from_flat(flat: Mapping[str, Any]) -> dict[str, Any]:
    """Split non-secret flat settings into the nested override structure."""
    overrides: dict[str, Any] = {}
    for key, path in _FLAT_CONFIG_PATHS.items():
        if key not in flat:
            continue
        _set_path(overrides, path, _clean_flat_value(key, flat[key]))
    for key, path in _NESTED_LIST_PATHS.items():
        if key not in flat:
            continue
        raw_items = flat[key]
        if not isinstance(raw_items, list):
            _set_path(overrides, path, raw_items)
            continue
        items: list[Any] = []
        for item in raw_items:
            if not isinstance(item, dict):
                items.append(item)
                continue
            items.append({k: v for k, v in item.items() if k != "api_key"})
        overrides.setdefault(path[0], {})
        _set_path(overrides, path, items)

    # Legacy WeChat master switch -> independent transport switches. Explicit
    # split keys always win, so a new-style write is never overridden by the
    # retained compatibility pair.
    if (
        "wechat_bridge_enabled" in flat
        and "wechat_bridge_webhook_enabled" not in flat
        and "wechat_bridge_openclaw_enabled" not in flat
    ):
        legacy_enabled = bool(flat.get("wechat_bridge_enabled"))
        legacy_transport = (
            str(flat.get("wechat_bridge_transport") or "webhook").strip().lower()
        )
        _set_path(
            overrides,
            ("integrations", "wechat", "webhook_enabled"),
            legacy_enabled and legacy_transport != "openclaw",
        )
        _set_path(
            overrides,
            ("integrations", "wechat", "openclaw_enabled"),
            legacy_enabled and legacy_transport == "openclaw",
        )
    return overrides


def secrets_from_flat(flat: Mapping[str, Any]) -> dict[str, str]:
    """Extract every secret value (including explicit empty tombstones).

    Covers top-level names, nested preset/route ``api_key`` members, and any
    dotted secret name (integration / MCP header) passed directly in a flat
    update. Unknown keys are ignored; ``apply_settings`` validates them first.
    """
    secrets: dict[str, str] = {}
    for name in _TOP_LEVEL_SECRET_NAMES:
        if name in flat:
            secrets[name] = _as_text(flat.get(name))
    for key in _NESTED_LIST_KEYS:
        raw_items = flat.get(key)
        if not isinstance(raw_items, list):
            continue
        for item in raw_items:
            if not isinstance(item, dict) or "api_key" not in item:
                continue
            item_id = _as_text(item.get("id")).strip()
            if item_id:
                secrets[f"{key}.{item_id}.api_key"] = _as_text(item.get("api_key"))
    for name, value in flat.items():
        if isinstance(name, str) and is_known_secret_name(name):
            secrets[name] = _as_text(value)
    return secrets


def effective_flat_config(effective: Mapping[str, Any]) -> dict[str, Any]:
    """Flatten a fully-defaulted config tree into the settings-page keys.

    Only non-secret values are produced; nested presets/routes are returned
    without their ``api_key`` members (the caller hydrates those through the
    secret accessor).
    """
    flat: dict[str, Any] = {}
    for key, path in _FLAT_CONFIG_PATHS.items():
        found, value = _get_path(effective, path)
        if found:
            flat[key] = copy.deepcopy(value)
    for key, path in _NESTED_LIST_PATHS.items():
        found, items = _get_path(effective, path)
        if found:
            flat[key] = copy.deepcopy(items)
    return flat


def _overrides_to_flat(
    overrides: Mapping[str, Any], secrets: Mapping[str, str]
) -> dict[str, Any]:
    """Rebuild the flat compatibility view from stored overrides + secrets."""
    flat: dict[str, Any] = {}
    for key, path in _FLAT_CONFIG_PATHS.items():
        found, value = _get_path(overrides, path)
        if found:
            flat[key] = copy.deepcopy(value)

    for key, path in _NESTED_LIST_PATHS.items():
        found, items = _get_path(overrides, path)
        if not found:
            continue
        hydrated: list[Any] = []
        if isinstance(items, list):
            for item in items:
                if not isinstance(item, dict):
                    hydrated.append(copy.deepcopy(item))
                    continue
                clone = copy.deepcopy(item)
                item_id = _as_text(clone.get("id")).strip()
                clone["api_key"] = secrets.get(f"{key}.{item_id}.api_key", "")
                hydrated.append(clone)
        else:
            hydrated = copy.deepcopy(items)
        flat[key] = hydrated

    for name in _TOP_LEVEL_SECRET_NAMES:
        if name in secrets:
            flat[name] = secrets[name]
    return flat


# ── Validation ───────────────────────────────────────────────────────────────
def _read_json_file(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError) as exc:
        raise ConfigValidationError(
            f"{path.name}: 无法读取或解析 JSON（{exc}）"
        ) from None


_LEGACY_MODEL_FIELDS = (
    "image_base_url",
    "image_model",
    "image_gen_base_url",
    "image_gen_model",
    "image_gen_api_key",
)
_LEGACY_TOP_LEVEL_CONFIG_FIELDS = (
    "image_base_url",
    "image_model",
    "image_gen_base_url",
    "image_gen_model",
    "image_gen_api_key",
    # Removed in P1; never reintroduce.
    "model_transport_modes",
)
_LEGACY_IDLE_AUTONOMY_RUNTIME_FIELDS = ("next_delay_minutes", "last_actor")
_LEGACY_IMAGE_SECRET_NAMES = ("image_gen_api_key",)


def _scrub_legacy_fields(
    raw_config: Mapping[str, Any] | None,
    raw_secrets: Mapping[str, Any] | None,
) -> None:
    """Remove fields retired before T11 so an old config still loads.

    ``extra="forbid"`` stays strict for every *new* write; only these known
    retired paths are silently dropped (with a warning) so a file written by a
    previous build does not brick startup.
    """
    if isinstance(raw_config, dict):
        for key in _LEGACY_TOP_LEVEL_CONFIG_FIELDS:
            if raw_config.pop(key, None) is not None:
                logger.warning("config.json: 已移除废弃字段 %s", key)
        models = raw_config.get("models")
        if isinstance(models, dict):
            for key in _LEGACY_MODEL_FIELDS:
                if models.pop(key, None) is not None:
                    logger.warning("config.json: 已移除废弃字段 models.%s", key)
        core = raw_config.get("core")
        if isinstance(core, dict):
            idle = core.get("idle_autonomy")
            if isinstance(idle, dict):
                for key in _LEGACY_IDLE_AUTONOMY_RUNTIME_FIELDS:
                    if idle.pop(key, None) is not None:
                        logger.warning(
                            "config.json: 已移除运行期字段 core.idle_autonomy.%s",
                            key,
                        )
    if isinstance(raw_secrets, dict):
        secrets = raw_secrets.get("secrets")
        if isinstance(secrets, dict):
            for name in _LEGACY_IMAGE_SECRET_NAMES:
                if secrets.pop(name, None) is not None:
                    logger.warning("secrets.json: 已移除废弃密钥 %s", name)


def _validate_config_file(raw: Mapping[str, Any]) -> ConfigFileModel:
    try:
        return ConfigFileModel.model_validate(raw)
    except ValidationError as exc:
        raise ConfigValidationError.from_pydantic("config.json", exc) from None


def _validate_secret_file(raw: Mapping[str, Any]) -> SecretFileModel:
    try:
        return SecretFileModel.model_validate(raw)
    except ValidationError as exc:
        raise ConfigValidationError.from_pydantic("secrets.json", exc) from None


def _config_overrides(model: ConfigFileModel) -> dict[str, Any]:
    dumped = model.model_dump(exclude_defaults=True)
    dumped.pop("schema_version", None)
    return dumped


def _plain_secrets(model: SecretFileModel) -> dict[str, str]:
    return {name: value.get_secret_value() for name, value in model.secrets.items()}


def _validate_cross_domain(
    config: ConfigFileModel, secrets: Mapping[str, str]
) -> None:
    """Cross-field rules that the pre-P2 endpoint layer enforced."""
    asr = config.integrations.asr
    asr_key = secrets.get("asr_api_key", "")
    values = [asr.base_url.strip(), asr_key.strip(), asr.model.strip()]
    if any(values) and not all(values):
        raise ConfigValidationError(
            "integrations.asr: 请完整填写语音转文字的地址、Key 和模型名；"
            "三项全空时使用硅基流动"
        )
    if asr.provider not in ("openai", "dashscope"):
        raise ConfigValidationError("integrations.asr.provider: 语音转文字接口类型无效")

    preset_ids = [preset.id for preset in config.models.image_presets]
    if len(preset_ids) != len(set(preset_ids)):
        raise ConfigValidationError("models.image_presets: 生图线路 id 重复")
    active = config.models.image_active_preset_id.strip()
    if active and active not in preset_ids:
        raise ConfigValidationError(
            "models.image_active_preset_id: 所选自定义生图线路不存在"
        )

    for route in config.models.custom_routes:
        if not route.models:
            raise ConfigValidationError(
                f"models.custom_routes.{route.id}.models: 自定义线路至少需要一个模型"
            )
        for item in route.models:
            if not item.model.strip():
                raise ConfigValidationError(
                    f"models.custom_routes.{route.id}.models: 模型 ID 不能为空"
                )


# ── Environment overlays ─────────────────────────────────────────────────────
def _env_secret(name: str, environ: Mapping[str, str] | None) -> str | None:
    variable = _SECRET_ENV_MAP.get(name)
    if not variable:
        return None
    raw = _environ(environ).get(variable)
    if raw is None or raw == "":
        return None
    return raw


def _apply_env_config(
    config: dict[str, Any], environ: Mapping[str, str] | None
) -> dict[str, Any]:
    env = _environ(environ)
    for variable, (path, parser) in _ENV_CONFIG_MAP.items():
        raw = env.get(variable)
        if raw is None or str(raw).strip() == "":
            continue
        try:
            value = parser(str(raw))
        except ValueError:
            logger.warning("环境变量 %s 无效，已忽略", variable)
            continue
        _set_path(config, path, value)
    return config


# ── In-memory snapshot ───────────────────────────────────────────────────────
@dataclass(frozen=True)
class StoreState:
    """A validated snapshot of both files plus code defaults.

    ``repr`` deliberately omits every secret value and any legacy flat copy
    that might still contain one.
    """

    config: dict[str, Any]
    config_overrides: dict[str, Any]
    _secrets: dict[str, SecretStr] = field(repr=False)
    legacy: bool = False
    _legacy_flat: dict[str, Any] = field(default_factory=dict, repr=False)
    # Unknown legacy keys are preserved verbatim during the expand phase so a
    # shadow write never silently drops a setting this ticket has not mapped.
    passthrough: dict[str, Any] = field(default_factory=dict, repr=False)

    def __repr__(self) -> str:
        return (
            f"StoreState(config={self.config!r}, "
            f"config_overrides={self.config_overrides!r}, "
            f"secrets=<{len(self._secrets)} configured>, legacy={self.legacy!r})"
        )

    def plain_secrets(self) -> dict[str, str]:
        return {name: value.get_secret_value() for name, value in self._secrets.items()}

    def secret_names(self, prefix: str = "") -> tuple[str, ...]:
        """Configured secret names, without any values (for hydration)."""
        return tuple(
            sorted(name for name in self._secrets if name.startswith(prefix))
        )

    def effective_config(
        self, *, environ: Mapping[str, str] | None = None
    ) -> dict[str, Any]:
        """Return the defaults+file config with the current env overlays."""
        effective = copy.deepcopy(self.config)
        _apply_env_config(effective, environ)
        return effective

    def get_secret(
        self, name: str, *, environ: Mapping[str, str] | None = None
    ) -> str:
        env_value = _env_secret(name, environ)
        if env_value is not None:
            return env_value
        value = self._secrets.get(name)
        if value is not None:
            return value.get_secret_value()
        return ""

    def secret_sources(
        self, *, environ: Mapping[str, str] | None = None
    ) -> dict[str, str]:
        names = set(KNOWN_EXACT_SECRET_NAMES) | set(self._secrets)
        sources: dict[str, str] = {}
        for name in names:
            if _env_secret(name, environ) is not None:
                sources[name] = "env"
            elif name in self._secrets and self._secrets[name].get_secret_value():
                sources[name] = "file"
            else:
                sources[name] = "none"
        return sources

    def secret_configured(
        self, name: str, *, environ: Mapping[str, str] | None = None
    ) -> bool:
        return bool(self.get_secret(name, environ=environ))

    def to_flat_settings(self) -> dict[str, Any]:
        if self.legacy:
            return copy.deepcopy(self._legacy_flat)
        flat = copy.deepcopy(self.passthrough)
        flat.update(_overrides_to_flat(self.config_overrides, self.plain_secrets()))
        return flat


def _sync_expressive_voice_effective(effective: dict[str, Any]) -> dict[str, Any]:
    """Make the registry mirror the capability switch that gates synthesis.

    The capability key wins when present; without it, an explicit integration
    flag (for example from a hand-written config) is preserved.
    """
    core = effective.get("core")
    integrations = effective.get("integrations")
    if not isinstance(core, dict) or not isinstance(integrations, dict):
        return effective
    capabilities = core.get("capabilities")
    if not isinstance(capabilities, dict) or "expressive_voice" not in capabilities:
        return effective
    elevenlabs = integrations.get("elevenlabs")
    if not isinstance(elevenlabs, dict):
        elevenlabs = {}
        integrations["elevenlabs"] = elevenlabs
    elevenlabs["expressive_voice_enabled"] = bool(
        capabilities.get("expressive_voice")
    )
    return effective


def _build_state(
    config: ConfigFileModel,
    secrets: SecretFileModel,
    *,
    legacy: bool,
    legacy_flat: Mapping[str, Any] | None,
    environ: Mapping[str, str] | None,
    passthrough: Mapping[str, Any] | None = None,
) -> StoreState:
    effective = copy.deepcopy(config.model_dump())
    effective.pop("schema_version", None)
    effective = _sync_expressive_voice_effective(effective)
    return StoreState(
        config=effective,
        config_overrides=_config_overrides(config),
        _secrets=dict(secrets.secrets),
        legacy=legacy,
        _legacy_flat=dict(legacy_flat or {}),
        passthrough=dict(passthrough or {}),
    )


# ── Locking ──────────────────────────────────────────────────────────────────
_LOCK_REGISTRY_GUARD = threading.Lock()
_LOCK_REGISTRY: dict[str, threading.Lock] = {}


def _thread_lock_for(root: Path) -> threading.Lock:
    key = os.path.normcase(os.path.abspath(str(root)))
    with _LOCK_REGISTRY_GUARD:
        lock = _LOCK_REGISTRY.get(key)
        if lock is None:
            lock = threading.Lock()
            _LOCK_REGISTRY[key] = lock
        return lock


class _StoreLock:
    def __init__(self, root: Path, timeout: float):
        self.root = root
        self.timeout = timeout
        self._thread_lock: threading.Lock | None = None
        self._fd: int | None = None
        self._os_locked = False

    def __enter__(self) -> "_StoreLock":
        timeout = self.timeout if self.timeout is not None else DEFAULT_LOCK_TIMEOUT
        timeout = max(0.0, float(timeout))
        deadline = time.monotonic() + timeout
        self.root.mkdir(parents=True, exist_ok=True)

        self._thread_lock = _thread_lock_for(self.root)
        remaining = max(0.0, deadline - time.monotonic())
        if not self._thread_lock.acquire(timeout=remaining):
            self._thread_lock = None
            raise ConfigLockTimeout(f"获取配置锁超时（{timeout:g} 秒）")

        try:
            self._fd = os.open(
                self.root / LOCK_FILENAME, os.O_RDWR | os.O_CREAT, 0o600
            )
            if os.name == "nt" and os.fstat(self._fd).st_size == 0:
                os.write(self._fd, b"0")
                os.lseek(self._fd, 0, os.SEEK_SET)
            while True:
                try:
                    self._acquire_os()
                    self._os_locked = True
                    break
                except OSError:
                    if time.monotonic() >= deadline:
                        raise ConfigLockTimeout(
                            f"获取配置锁超时（{timeout:g} 秒）"
                        ) from None
                    time.sleep(0.01)
        except BaseException:
            self._release()
            raise
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        self._release()
        return False

    def _acquire_os(self) -> None:
        if os.name == "nt":
            import msvcrt

            msvcrt.locking(self._fd, msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(self._fd, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def _release_os(self) -> None:
        if not self._os_locked or self._fd is None:
            return
        try:
            if os.name == "nt":
                import msvcrt

                os.lseek(self._fd, 0, os.SEEK_SET)
                msvcrt.locking(self._fd, msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(self._fd, fcntl.LOCK_UN)
        except OSError:
            pass
        finally:
            self._os_locked = False

    def _release(self) -> None:
        self._release_os()
        if self._fd is not None:
            try:
                os.close(self._fd)
            except OSError:
                pass
            self._fd = None
        if self._thread_lock is not None:
            try:
                self._thread_lock.release()
            except RuntimeError:
                pass
            self._thread_lock = None


def locked(data_root: str | Path, *, timeout: float = DEFAULT_LOCK_TIMEOUT) -> _StoreLock:
    """Acquire the cross-process + in-process store lock for ``data_root``."""
    return _StoreLock(Path(data_root), timeout)


# ── Atomic writing ───────────────────────────────────────────────────────────
def _current_windows_user() -> str:
    return os.environ.get("USERNAME") or getpass.getuser()


def _apply_windows_acl_icacls(path: Path) -> None:
    import subprocess

    result = subprocess.run(
        [
            "icacls",
            str(path),
            "/inheritance:r",
            "/grant:r",
            f"{_current_windows_user()}:F",
        ],
        capture_output=True,
        text=True,
        timeout=10,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "icacls failed").strip()
        raise OSError(detail)


def _apply_windows_acl(path: Path) -> None:
    """Best-effort "current user only" DACL for ``secrets.json``.

    pywin32 is used when present because it needs no subprocess; otherwise we
    fall back to ``icacls``. Both paths are optional and never required.
    """
    try:
        import ntsecuritycon
        import win32security
    except ImportError:
        _apply_windows_acl_icacls(path)
        return

    try:
        token = win32security.OpenProcessToken(
            win32security.GetCurrentProcess(), win32security.TOKEN_QUERY
        )
        try:
            user_sid = win32security.GetTokenInformation(
                token, win32security.TokenUser
            )[0]
        finally:
            win32security.CloseHandle(token)
        dacl = win32security.ACL()
        dacl.AddAccessAllowedAce(
            win32security.ACL_REVISION, ntsecuritycon.FILE_ALL_ACCESS, user_sid
        )
        win32security.SetNamedSecurityInfo(
            str(path),
            win32security.SE_FILE_OBJECT,
            win32security.DACL_SECURITY_INFORMATION
            | win32security.PROTECTED_DACL_SECURITY_INFORMATION,
            None,
            None,
            dacl,
            None,
        )
    except Exception:
        # Any pywin32 error (missing privilege, unusual FS) falls back to the
        # CLI; the caller still treats total failure as warning-only.
        _apply_windows_acl_icacls(path)


def _restrict_secret_permissions(path: Path) -> None:
    """Apply 0600 / current-user ACL; failure is a warning, never fatal."""
    try:
        if os.name == "nt":
            _apply_windows_acl(path)
        else:
            os.chmod(path, 0o600)
    except Exception as exc:
        logger.warning("无法限制 %s 的文件权限（不影响保存）: %s", path.name, exc)


def _write_files_atomically(
    items: list[tuple[Path, bytes, bool]],
) -> None:
    """Write every ``(path, bytes, is_secret)`` pair or restore all of them.

    The first failing ``os.replace`` rolls back every file already replaced,
    so a validation or disk failure never leaves a half-written pair.
    """
    snapshots: list[tuple[Path, bytes | None, int | None]] = []
    temporary: list[Path] = []
    replaced = 0
    try:
        for path, payload, is_secret in items:
            path.parent.mkdir(parents=True, exist_ok=True)
            old = path.read_bytes() if path.exists() else None
            old_mode = (
                _stat_mode(path) if path.exists() else None
            )
            snapshots.append((path, old, old_mode))
            fd, temp_name = tempfile.mkstemp(
                dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp"
            )
            temp_path = Path(temp_name)
            temporary.append(temp_path)
            try:
                with os.fdopen(fd, "wb") as handle:
                    handle.write(payload)
                    handle.flush()
                    os.fsync(handle.fileno())
                if is_secret:
                    _restrict_secret_permissions(temp_path)
            except BaseException:
                raise

        for (path, _payload, _is_secret), temp_path in zip(items, temporary):
            os.replace(temp_path, path)
            replaced += 1
    except BaseException:
        # Roll back direct writes (not os.replace) so a monkeypatched replace
        # still lets restoration succeed.
        for index, (path, old, old_mode) in enumerate(snapshots):
            if index >= replaced:
                break
            try:
                if old is None:
                    path.unlink(missing_ok=True)
                else:
                    path.write_bytes(old)
                    if old_mode is not None and os.name != "nt":
                        os.chmod(path, old_mode)
            except OSError:
                logger.warning("回滚配置文件失败: %s", path.name)
        raise
    finally:
        for temp_path in temporary:
            try:
                temp_path.unlink(missing_ok=True)
            except OSError:
                pass
        _fsync_directories({path.parent for path, _p, _s in items})


def _stat_mode(path: Path) -> int:
    return os.stat(path).st_mode & 0o777


def _fsync_directories(directories: set[Path]) -> None:
    if os.name == "nt":
        return
    for directory in directories:
        try:
            fd = os.open(directory, os.O_RDONLY)
        except OSError:
            continue
        try:
            os.fsync(fd)
        except OSError:
            pass
        finally:
            os.close(fd)


def _json_bytes(payload: Any) -> bytes:
    return json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")


# ── Public loader / writer API ───────────────────────────────────────────────
def load_state(
    data_root: str | Path,
    *,
    environ: Mapping[str, str] | None = None,
    legacy_settings_path: str | Path | None = None,
    timeout: float = DEFAULT_LOCK_TIMEOUT,
) -> StoreState:
    """Load both new files, or code defaults.

    The legacy flat file is only read when a caller passes
    ``legacy_settings_path`` explicitly (the one-time import and its tests);
    runtime callers never do.
    """
    root = Path(data_root)
    with locked(root, timeout=timeout):
        return _load_state_unlocked(
            root, environ=environ, legacy_settings_path=legacy_settings_path
        )


def _load_state_unlocked(
    root: Path,
    *,
    environ: Mapping[str, str] | None,
    legacy_settings_path: str | Path | None,
) -> StoreState:
    config_path = root / CONFIG_FILENAME
    secrets_path = root / SECRETS_FILENAME

    if config_path.exists() or secrets_path.exists():
        raw_config: Mapping[str, Any]
        if config_path.exists():
            loaded = _read_json_file(config_path)
            if not isinstance(loaded, dict):
                raise ConfigValidationError("config.json: 顶层必须是 JSON 对象")
            raw_config = loaded
        else:
            raw_config = {"schema_version": SCHEMA_VERSION}

        loaded_secrets: Mapping[str, Any] | None = None
        if secrets_path.exists():
            loaded_secrets = _read_json_file(secrets_path)
            if not isinstance(loaded_secrets, dict):
                raise ConfigValidationError("secrets.json: 顶层必须是 JSON 对象")

        _scrub_legacy_fields(raw_config, loaded_secrets)
        config_model = _validate_config_file(raw_config)

        if loaded_secrets is not None:
            secret_model = _validate_secret_file(loaded_secrets)
        else:
            secret_model = _validate_secret_file(
                {"schema_version": SCHEMA_VERSION, "secrets": {}}
            )

        passthrough: dict[str, Any] = {}
        legacy_path = (
            Path(legacy_settings_path) if legacy_settings_path is not None else None
        )
        if legacy_path is not None and legacy_path.exists():
            try:
                legacy_raw = _read_json_file(legacy_path)
            except ConfigValidationError:
                legacy_raw = None
            if isinstance(legacy_raw, dict):
                passthrough = _unknown_flat_keys(legacy_raw)
        return _build_state(
            config_model,
            secret_model,
            legacy=False,
            legacy_flat=None,
            environ=environ,
            passthrough=passthrough,
        )

    legacy_path = (
        Path(legacy_settings_path) if legacy_settings_path is not None else None
    )
    legacy_flat: dict[str, Any] = {}
    if legacy_path is not None and legacy_path.exists():
        loaded = _read_json_file(legacy_path)
        if not isinstance(loaded, dict):
            raise ConfigValidationError("settings.json: 顶层必须是 JSON 对象")
        legacy_flat = loaded

    # Legacy data is tolerated: unknown or malformed historical values must not
    # stop the service. The raw dict is preserved in the flat compatibility
    # view, while state.config is best-effort for future consumers.
    try:
        config_model = _validate_config_file(
            {"schema_version": SCHEMA_VERSION, **config_from_flat(legacy_flat)}
        )
        secret_model = _validate_secret_file(
            {
                "schema_version": SCHEMA_VERSION,
                "secrets": secrets_from_flat(legacy_flat),
            }
        )
    except ConfigValidationError as exc:
        logger.warning("旧 settings.json 校验失败，按原样加载: %s", exc)
        config_model = _validate_config_file({"schema_version": SCHEMA_VERSION})
        secret_model = _validate_secret_file(
            {"schema_version": SCHEMA_VERSION, "secrets": {}}
        )

    return _build_state(
        config_model,
        secret_model,
        legacy=legacy_path is not None,
        legacy_flat=legacy_flat,
        environ=environ,
    )


def _unknown_flat_keys(flat: Mapping[str, Any]) -> dict[str, Any]:
    return {
        key: value
        for key, value in flat.items()
        if key not in SUPPORTED_CONFIG_KEYS and not is_known_secret_name(key)
    }


_NESTED_SECRET_PREFIXES = (
    "custom_model_routes.",
    "image_gen_api_presets.",
)


def _reconcile_nested_secret_orphans(
    config_model: ConfigFileModel, secrets: Mapping[str, str]
) -> tuple[dict[str, str], tuple[str, ...]]:
    """Drop preset/route keys whose id no longer exists.

    Renaming or deleting a route/preset used to leave its dotted secret in
    ``secrets.json`` forever. The current ids come from the validated config
    model, so the two files always describe the same entries. Only names are
    logged, never values.
    """
    current_ids = {
        "custom_model_routes": {route.id for route in config_model.models.custom_routes},
        "image_gen_api_presets": {
            preset.id for preset in config_model.models.image_presets
        },
    }
    allowed = {
        f"{prefix}.{item_id}.api_key"
        for prefix, ids in current_ids.items()
        for item_id in ids
    }
    cleaned: dict[str, str] = {}
    orphaned: list[str] = []
    for name, value in secrets.items():
        if (
            name.startswith(_NESTED_SECRET_PREFIXES)
            and name.endswith(".api_key")
            and name not in allowed
        ):
            orphaned.append(name)
            continue
        cleaned[name] = value
    if orphaned:
        logger.info("已清理孤儿密钥（仅名称）: %s", ", ".join(sorted(orphaned)))
    return cleaned, tuple(sorted(orphaned))


def _persist_state(
    root: Path,
    overrides: Mapping[str, Any],
    secrets: Mapping[str, str],
    *,
    environ: Mapping[str, str] | None,
    legacy_settings_path: str | Path | None,
    legacy_flat: Mapping[str, Any] | None,
    strict_cross_domain: bool,
    passthrough: Mapping[str, Any] | None = None,
) -> StoreState:
    config_model = _validate_config_file(
        {"schema_version": SCHEMA_VERSION, **dict(overrides)}
    )
    secret_model = _validate_secret_file(
        {"schema_version": SCHEMA_VERSION, "secrets": dict(secrets)}
    )
    plain_secrets, _orphaned = _reconcile_nested_secret_orphans(
        config_model, _plain_secrets(secret_model)
    )
    if len(plain_secrets) != len(secret_model.secrets):
        secret_model = _validate_secret_file(
            {"schema_version": SCHEMA_VERSION, "secrets": plain_secrets}
        )
    if strict_cross_domain:
        _validate_cross_domain(config_model, plain_secrets)

    config_payload = {"schema_version": SCHEMA_VERSION, **_config_overrides(config_model)}
    secrets_payload = {
        "schema_version": SCHEMA_VERSION,
        "secrets": plain_secrets,
    }
    items: list[tuple[Path, bytes, bool]] = [
        (root / CONFIG_FILENAME, _json_bytes(config_payload), False),
        (root / SECRETS_FILENAME, _json_bytes(secrets_payload), True),
    ]
    if legacy_settings_path is not None and legacy_flat is not None:
        items.append((Path(legacy_settings_path), _json_bytes(legacy_flat), False))

    _write_files_atomically(items)
    return _build_state(
        config_model,
        secret_model,
        legacy=False,
        legacy_flat=None,
        environ=environ,
        passthrough=passthrough,
    )


def _existing_file_secrets(root: Path) -> dict[str, str]:
    """Read the secrets currently on disk so a shadow write can preserve them."""
    path = root / SECRETS_FILENAME
    if not path.exists():
        return {}
    raw = _read_json_file(path)
    if not isinstance(raw, dict):
        raise ConfigValidationError("secrets.json: 顶层必须是 JSON 对象")
    _scrub_legacy_fields(None, raw)
    return _plain_secrets(_validate_secret_file(raw))


def write_from_flat(
    data_root: str | Path,
    flat: Mapping[str, Any],
    *,
    environ: Mapping[str, str] | None = None,
    legacy_settings_path: str | Path | None = None,
    timeout: float = DEFAULT_LOCK_TIMEOUT,
) -> StoreState:
    """Transitional shadow/test writer: split a flat settings dict into files.

    Kept because the store test suite uses it to exercise flat-key splitting
    and the retired legacy shadow file. Runtime code calls ``apply_settings``
    or ``update_config`` instead; ``legacy_settings_path`` only supports the
    one-time import tests.

    ``legacy_settings_path`` keeps the legacy ``settings.json`` write during
    the expand phase (removed in T11). The legacy payload is the exact flat
    dict, matching the pre-P2 whole-file rewrite behaviour.

    Secrets that already exist in ``secrets.json`` but are not represented in
    the flat input (store-only names such as
    ``integrations.home_assistant.token`` or nested preset/route keys) are
    preserved. Flat top-level secret keys still overwrite, and an explicit
    empty string still clears.
    """
    if not isinstance(flat, Mapping):
        raise ConfigValidationError("settings: 顶层必须是字典")
    root = Path(data_root)
    overrides = config_from_flat(flat)
    flat_secrets = secrets_from_flat(flat)
    with locked(root, timeout=timeout):
        secrets = {**_existing_file_secrets(root), **flat_secrets}
        return _persist_state(
            root,
            overrides,
            secrets,
            environ=environ,
            legacy_settings_path=legacy_settings_path,
            legacy_flat=dict(flat) if legacy_settings_path is not None else None,
            strict_cross_domain=False,
            passthrough=_unknown_flat_keys(flat),
        )


def _merge_integration_updates(
    overrides: dict[str, Any], integration_updates: Mapping[str, Any] | None
) -> None:
    if not integration_updates:
        return
    if not isinstance(integration_updates, Mapping):
        raise ConfigValidationError("integrations: 顶层必须是字典")
    for section, values in integration_updates.items():
        if section not in INTEGRATION_SECTIONS:
            raise ConfigValidationError(f"integrations.{section}: 未知集成")
        if not isinstance(values, Mapping):
            raise ConfigValidationError(f"integrations.{section}: 顶层必须是字典")
        integrations = overrides.setdefault("integrations", {})
        current = integrations.get(section)
        if not isinstance(current, dict):
            current = {}
        _merge_mapping(current, values)
        integrations[section] = current


def apply_settings(
    data_root: str | Path,
    updates: Mapping[str, Any],
    *,
    clear_secrets: "list[str] | tuple[str, ...] | None" = None,
    integration_updates: Mapping[str, Any] | None = None,
    environ: Mapping[str, str] | None = None,
    legacy_settings_path: str | Path | None = None,
    timeout: float = DEFAULT_LOCK_TIMEOUT,
) -> StoreState:
    """Validate and persist a combined non-secret + secret update atomically.

    The settings endpoint uses this instead of ``update_config`` followed by
    ``write_secret``: both files are built and validated under one lock, then
    written together, so a validation failure cannot half-apply a request.
    ``updates`` uses flat settings names and may contain top-level secret
    values, dotted secret names, and nested preset/route items;
    ``clear_secrets`` lists flat secret names (top-level or dotted) to remove
    from ``secrets.json``. ``integration_updates`` carries nested non-secret
    integration changes (for example enabling an adapter) in the same write.
    """
    if not isinstance(updates, Mapping):
        raise ConfigValidationError("settings: 顶层必须是字典")
    clears = list(clear_secrets or ())
    for name in clears:
        _validate_secret_name(name)
    for key in updates:
        if is_known_secret_name(key):
            continue
        if key not in SUPPORTED_CONFIG_KEYS:
            raise ConfigValidationError(f"{key}: 未知配置字段")

    root = Path(data_root)
    with locked(root, timeout=timeout):
        current = _load_state_unlocked(
            root, environ=environ, legacy_settings_path=legacy_settings_path
        )
        flat = current.to_flat_settings()
        for key, value in updates.items():
            flat[key] = copy.deepcopy(value)
        overrides = config_from_flat(flat)
        _merge_integration_updates(overrides, integration_updates)
        secrets = {**_existing_file_secrets(root), **secrets_from_flat(flat)}
        for name in clears:
            secrets.pop(name, None)
            flat.pop(name, None)
        return _persist_state(
            root,
            overrides,
            secrets,
            environ=environ,
            legacy_settings_path=legacy_settings_path,
            legacy_flat=dict(flat) if legacy_settings_path is not None else None,
            strict_cross_domain=True,
            passthrough=_unknown_flat_keys(flat),
        )


def update_config(
    data_root: str | Path,
    updates: Mapping[str, Any],
    *,
    environ: Mapping[str, str] | None = None,
    timeout: float = DEFAULT_LOCK_TIMEOUT,
) -> StoreState:
    """Explicit non-secret update (flat key names)."""
    if not isinstance(updates, Mapping):
        raise ConfigValidationError("updates: 顶层必须是字典")
    for key in updates:
        if key in _TOP_LEVEL_SECRET_NAMES or is_known_secret_name(key):
            raise ConfigValidationError(f"{key}: 这是密钥，请使用 set_secret/clear_secret")
        if key not in SUPPORTED_CONFIG_KEYS:
            raise ConfigValidationError(f"{key}: 未知配置字段")

    root = Path(data_root)
    with locked(root, timeout=timeout):
        current = _load_state_unlocked(
            root, environ=environ, legacy_settings_path=None
        )
        flat = current.to_flat_settings()
        flat.update(updates)
        overrides = config_from_flat(flat)
        # Preserve secrets this flat view cannot represent (domain-scoped and
        # nested names). ``updates`` never carries secrets on this API.
        secrets = {**current.plain_secrets(), **secrets_from_flat(flat)}
        return _persist_state(
            root,
            overrides,
            secrets,
            environ=environ,
            legacy_settings_path=None,
            legacy_flat=None,
            strict_cross_domain=True,
            passthrough=_unknown_flat_keys(flat),
        )


def update_integration(
    data_root: str | Path,
    section: str,
    updates: Mapping[str, Any],
    *,
    environ: Mapping[str, str] | None = None,
    timeout: float = DEFAULT_LOCK_TIMEOUT,
) -> StoreState:
    """Merge nested non-secret updates into one integration section (#43).

    ``updates`` is a nested dict (for example
    ``{"enabled": True, "home": {"lng": 120.1}}``). The merged state is
    validated against the whole config schema before one atomic write of both
    files. Secret-shaped fields are absent from the schemas, so passing e.g.
    ``amap_key`` or ``cookie`` fails validation instead of leaking into
    ``config.json``.
    """
    if not isinstance(section, str) or section not in INTEGRATION_SECTIONS:
        raise ConfigValidationError(f"integrations.{section}: 未知集成")
    if not isinstance(updates, Mapping):
        raise ConfigValidationError(f"integrations.{section}: 顶层必须是字典")

    root = Path(data_root)
    with locked(root, timeout=timeout):
        current = _load_state_unlocked(
            root, environ=environ, legacy_settings_path=None
        )
        overrides = copy.deepcopy(current.config_overrides)
        integrations = overrides.setdefault("integrations", {})
        current_section = integrations.get(section)
        if not isinstance(current_section, dict):
            current_section = {}
        _merge_mapping(current_section, updates)
        integrations[section] = current_section
        return _persist_state(
            root,
            overrides,
            current.plain_secrets(),
            environ=environ,
            legacy_settings_path=None,
            legacy_flat=None,
            strict_cross_domain=True,
            passthrough=current.passthrough,
        )


def _validate_secret_name(name: str) -> None:
    if not isinstance(name, str) or not is_known_secret_name(name):
        raise ConfigValidationError(f"secrets.{name}: 未知密钥名")


def _mutate_secret(
    data_root: str | Path,
    name: str,
    value: str | None,
    *,
    environ: Mapping[str, str] | None,
    timeout: float,
) -> StoreState:
    _validate_secret_name(name)
    root = Path(data_root)
    with locked(root, timeout=timeout):
        current = _load_state_unlocked(
            root, environ=environ, legacy_settings_path=None
        )
        flat = current.to_flat_settings()
        overrides = current.config_overrides
        secrets = current.plain_secrets()
        if value is None:
            secrets.pop(name, None)
        else:
            secrets[name] = value
        return _persist_state(
            root,
            overrides,
            secrets,
            environ=environ,
            legacy_settings_path=None,
            legacy_flat=None,
            strict_cross_domain=True,
            passthrough=_unknown_flat_keys(flat),
        )


def write_secret(
    data_root: str | Path,
    name: str,
    value: str,
    *,
    environ: Mapping[str, str] | None = None,
    timeout: float = DEFAULT_LOCK_TIMEOUT,
) -> StoreState:
    """Explicit secret write for future callers."""
    return _mutate_secret(
        data_root, name, _as_text(value), environ=environ, timeout=timeout
    )


def clear_secret(
    data_root: str | Path,
    name: str,
    *,
    environ: Mapping[str, str] | None = None,
    timeout: float = DEFAULT_LOCK_TIMEOUT,
) -> StoreState:
    return _mutate_secret(
        data_root, name, None, environ=environ, timeout=timeout
    )


def write_state(
    data_root: str | Path,
    config: Mapping[str, Any],
    secrets: Mapping[str, Any],
    *,
    environ: Mapping[str, str] | None = None,
    timeout: float = DEFAULT_LOCK_TIMEOUT,
) -> StoreState:
    """Write a caller-supplied nested config + flat secret map (#39 import).

    This is the file-level entry point for the one-time legacy import: it
    validates the whole proposed state with the same schema used by the
    runtime loader, then atomically writes **only** ``config.json`` and
    ``secrets.json``. The legacy ``settings.json`` is never created or
    rewritten here.
    """
    if not isinstance(config, Mapping):
        raise ConfigValidationError("config: 顶层必须是字典")
    if not isinstance(secrets, Mapping):
        raise ConfigValidationError("secrets: 顶层必须是字典")
    overrides = dict(config)
    overrides.pop("schema_version", None)
    # Sort secret names so repeated imports (in separate processes) produce
    # byte-identical files; config ordering already comes from the models.
    plain_secrets = {
        str(name): _as_text(secrets[name]) for name in sorted(secrets, key=str)
    }
    root = Path(data_root)
    with locked(root, timeout=timeout):
        return _persist_state(
            root,
            overrides,
            plain_secrets,
            environ=environ,
            legacy_settings_path=None,
            legacy_flat=None,
            strict_cross_domain=False,
        )
