"""
全局配置：路径、常量、settings / worldbook / chat_status 读写
"""

import atexit, copy, json, os, re, shutil, sys, tempfile, time
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import config_store

# ── 路径 ─────────────────────────────────────────
BASE_DIR = Path(__file__).parent
PUBLIC_DIR = BASE_DIR.parent / "public"

# The checked-in production data directory. Tests must never touch it.
LIVE_DATA_DIR = BASE_DIR / "data"

# Every runtime data path derives from DATA_DIR. AIONSHOME_DATA_DIR is a
# transitional seam read at import time, before any path is created, so tests
# can redirect settings/DB/uploads/caches in one place.
_DATA_DIR_ENV = "AIONSHOME_DATA_DIR"

# Directory-valued paths; parents are created before children.
_DATA_DIR_NAMES = (
    "DATA_DIR",
    "UPLOADS_DIR",
    "IMAGE_ANCHORS_DIR",
    "ALBUM_DIR",
    "ALBUM_IMAGES_DIR",
    "IMAGE_STUDIO_DIR",
    "SONGS_DIR",
    "CHATS_DIR",
    "SCREENSHOTS_DIR",
    "MONITOR_LOGS_DIR",
    "TTS_CACHE_DIR",
    "EXPRESSIVE_VOICE_DIR",
    "THEATER_TTS_CACHE_DIR",
    "DIARY_TTS_CACHE_DIR",
    "ALARM_TTS_DIR",
)

# File-valued paths, relative to the data root.
_DATA_FILE_PATHS = {
    "DB_PATH": "chat.db",
    "SETTINGS_PATH": "settings.json",
    "CONFIG_PATH": "config.json",
    "SECRETS_PATH": "secrets.json",
    "WECHAT_RUNTIME_PATH": "wechat_runtime.json",
    "WORLDBOOK_PATH": "worldbook.json",
    "CHAT_STATUS_PATH": "chat_status.json",
    "CAM_CONFIG_PATH": "cam_config.json",
    "DIGEST_ANCHOR_PATH": "digest_anchor.json",
    "DEFAULT_ROUTINE_PATH": "default_routine.json",
    "INDEX_PATH": "chats/_index.json",
    "ANTIGRAVITY_MODELS_PATH": "antigravity_models.json",
    # Runtime scheduling state, deliberately outside config.json (#46).
    "IDLE_AUTONOMY_STATE_PATH": "idle_autonomy_state.json",
    # Xiaohongshu logged-in display state (#47); not configuration.
    "XHS_LITE_RUNTIME_PATH": "xhs_lite_runtime.json",
}

DATA_PATH_NAMES = _DATA_DIR_NAMES + tuple(_DATA_FILE_PATHS)


def data_paths_for(root: Path) -> dict[str, Path]:
    """Return every runtime data path derived from ``root``.

    The test per-directory fixture reuses this so it cannot drift from the
    import-time derivation.
    """
    root = Path(root)
    paths = {
        "DATA_DIR": root,
        "UPLOADS_DIR": root / "uploads",
        "IMAGE_ANCHORS_DIR": root / "image_anchors",
        "ALBUM_DIR": root / "album",
        "ALBUM_IMAGES_DIR": root / "album" / "images",
        "IMAGE_STUDIO_DIR": root / "image_studio",
        "SONGS_DIR": root / "songs",
        "CHATS_DIR": root / "chats",
        "SCREENSHOTS_DIR": root / "screenshots",
        "MONITOR_LOGS_DIR": root / "monitor_logs",
        "TTS_CACHE_DIR": root / "tts_cache",
        "EXPRESSIVE_VOICE_DIR": root / "voice_keepsakes",
        "THEATER_TTS_CACHE_DIR": root / "theater_tts_cache",
        "DIARY_TTS_CACHE_DIR": root / "diary_tts_cache",
        "ALARM_TTS_DIR": root / "alarm_tts",
    }
    paths.update({name: root / relative for name, relative in _DATA_FILE_PATHS.items()})
    return paths


def _is_test_process() -> bool:
    entrypoint = Path(str(sys.argv[0] or "")).name.lower()
    return (
        "unittest" in sys.modules
        or "pytest" in sys.modules
        or entrypoint.startswith("test_")
        or "pytest" in entrypoint
        or "unittest" in entrypoint
    )


def _resolve_data_root() -> tuple[Path, bool]:
    """Return ``(data_root, owned)``.

    ``owned`` means this process created the directory and may delete it on
    exit. A caller-supplied AIONSHOME_DATA_DIR is never deleted: it may point
    at real user data.
    """
    override = os.environ.get(_DATA_DIR_ENV, "").strip()
    if override:
        return Path(override).expanduser(), False
    if _is_test_process():
        return Path(tempfile.mkdtemp(prefix=f"aionshome-tests-{os.getpid()}-")), True
    return LIVE_DATA_DIR, False


_data_root, _OWNS_DATA_DIR = _resolve_data_root()
_data_paths = data_paths_for(_data_root)

# Explicit module attributes keep the paths visible to static analysis.  The
# names mirror _DATA_DIR_NAMES / _DATA_FILE_PATHS; tests assert the full set via
# DATA_PATH_NAMES.
DATA_DIR = _data_paths["DATA_DIR"]
UPLOADS_DIR = _data_paths["UPLOADS_DIR"]
IMAGE_ANCHORS_DIR = _data_paths["IMAGE_ANCHORS_DIR"]
ALBUM_DIR = _data_paths["ALBUM_DIR"]
ALBUM_IMAGES_DIR = _data_paths["ALBUM_IMAGES_DIR"]
IMAGE_STUDIO_DIR = _data_paths["IMAGE_STUDIO_DIR"]
SONGS_DIR = _data_paths["SONGS_DIR"]
CHATS_DIR = _data_paths["CHATS_DIR"]
SCREENSHOTS_DIR = _data_paths["SCREENSHOTS_DIR"]
MONITOR_LOGS_DIR = _data_paths["MONITOR_LOGS_DIR"]
TTS_CACHE_DIR = _data_paths["TTS_CACHE_DIR"]
EXPRESSIVE_VOICE_DIR = _data_paths["EXPRESSIVE_VOICE_DIR"]
THEATER_TTS_CACHE_DIR = _data_paths["THEATER_TTS_CACHE_DIR"]
DIARY_TTS_CACHE_DIR = _data_paths["DIARY_TTS_CACHE_DIR"]
ALARM_TTS_DIR = _data_paths["ALARM_TTS_DIR"]
DB_PATH = _data_paths["DB_PATH"]
SETTINGS_PATH = _data_paths["SETTINGS_PATH"]
CONFIG_PATH = _data_paths["CONFIG_PATH"]
SECRETS_PATH = _data_paths["SECRETS_PATH"]
WECHAT_RUNTIME_PATH = _data_paths["WECHAT_RUNTIME_PATH"]
WORLDBOOK_PATH = _data_paths["WORLDBOOK_PATH"]
CHAT_STATUS_PATH = _data_paths["CHAT_STATUS_PATH"]
CAM_CONFIG_PATH = _data_paths["CAM_CONFIG_PATH"]
DIGEST_ANCHOR_PATH = _data_paths["DIGEST_ANCHOR_PATH"]
DEFAULT_ROUTINE_PATH = _data_paths["DEFAULT_ROUTINE_PATH"]
INDEX_PATH = _data_paths["INDEX_PATH"]
ANTIGRAVITY_MODELS_PATH = _data_paths["ANTIGRAVITY_MODELS_PATH"]
IDLE_AUTONOMY_STATE_PATH = _data_paths["IDLE_AUTONOMY_STATE_PATH"]
XHS_LITE_RUNTIME_PATH = _data_paths["XHS_LITE_RUNTIME_PATH"]

for _path in (
    DATA_DIR,
    UPLOADS_DIR,
    IMAGE_ANCHORS_DIR,
    ALBUM_DIR,
    ALBUM_IMAGES_DIR,
    IMAGE_STUDIO_DIR,
    SONGS_DIR,
    CHATS_DIR,
    SCREENSHOTS_DIR,
    MONITOR_LOGS_DIR,
    TTS_CACHE_DIR,
    EXPRESSIVE_VOICE_DIR,
    THEATER_TTS_CACHE_DIR,
    DIARY_TTS_CACHE_DIR,
    ALARM_TTS_DIR,
):
    _path.mkdir(parents=True, exist_ok=True)
if _OWNS_DATA_DIR:
    atexit.register(shutil.rmtree, _data_root, ignore_errors=True)

CODEX_UPLOADS_DIR = BASE_DIR.parent / "Connor-Codex" / "uploads"
CODEX_UPLOADS_DIR.mkdir(parents=True, exist_ok=True)
TTS_CACHE_MAX_BYTES = 500 * 1024 * 1024
DEFAULT_ALARM_AUDIO_URL = "/public/alarm_default.mp3"
DEFAULT_ALARM_VOICE_TEXT = "小鬣狗，闹铃响了，快起来看看，别耽误事儿了。"
# Directed speech is a keepsake, not an evictable playback cache.
THEATER_TTS_SEGMENT_DELETE_DELAY_SECONDS = 2 * 60 * 60

# ── Settings ─────────────────────────────────────
RETIRED_FLOWAI_MODELS = config_store.RETIRED_FLOWAI_MODELS
CONFIG_SCHEMA_VERSION = config_store.SCHEMA_VERSION
TOP_LEVEL_SECRET_NAMES = config_store.TOP_LEVEL_SECRET_NAMES
ConfigValidationError = config_store.ConfigValidationError
ConfigLockTimeout = config_store.ConfigLockTimeout

# Legacy files that signal "run the one-time import" while config.json is
# absent. Detection only checks existence; values are never read.
_LEGACY_CONFIG_FILENAMES = (
    "settings.json",
    "location_config.json",
    "xhs_lite_config.json",
    "home_assistant_mcp.json",
    "mcp_servers.json",
)
_LEGACY_QQ_CREDENTIALS = Path("qq_social") / "credentials.json"


def is_known_secret_name(name: str) -> bool:
    return config_store.is_known_secret_name(name)


def legacy_import_detected() -> bool:
    """True when config.json is missing but any legacy config file exists."""
    if CONFIG_PATH.exists():
        return False
    if any((DATA_DIR / name).exists() for name in _LEGACY_CONFIG_FILENAMES):
        return True
    return (DATA_DIR / _LEGACY_QQ_CREDENTIALS).exists()


def validate_flowai_model(model: str) -> str:
    model = model.strip()
    if not model:
        raise ValueError('请填写 Flow AI 生图模型 ID')
    if model in RETIRED_FLOWAI_MODELS:
        raise ValueError('该 Flow AI 模型已移除，请选择其他生图模型')
    return model


# Snapshot produced by the store. ``SETTINGS`` is a read-only, secret-free view
# over a private dict that every refresh mutates in place, so the many modules
# holding ``from config import SETTINGS`` keep seeing the current snapshot
# without rebinding.
_STORE_STATE: config_store.StoreState | None = None
_SETTINGS_DATA: dict[str, Any] = {}


class _ReadOnlySettings(Mapping):
    """Read-only compatibility view of the effective non-secret config.

    Object identity is stable for the life of the process: refreshes mutate the
    backing dict in place. Every mutation method raises ``TypeError`` so any
    remaining direct item assignment fails loudly instead of silently writing
    a second source of truth.
    """

    __slots__ = ("_data",)

    def __init__(self, data: dict[str, Any]):
        self._data = data

    def __getitem__(self, key: str) -> Any:
        # Nested dicts/lists are copied so a caller cannot mutate the live
        # snapshot through ``SETTINGS["home_layout"]["positions"][...] = ...``.
        value = self._data[key]
        if isinstance(value, (dict, list, set)):
            return copy.deepcopy(value)
        return value

    def __iter__(self):
        return iter(self._data)

    def __len__(self) -> int:
        return len(self._data)

    def __repr__(self) -> str:
        return repr(self._data)

    def get(self, key: str, default: Any = None) -> Any:
        try:
            return self[key]
        except KeyError:
            return default

    def copy(self) -> dict[str, Any]:
        return copy.deepcopy(self._data)

    def _read_only(self, *args, **kwargs):
        raise TypeError(
            "SETTINGS 是只读配置视图；请使用 config.apply_settings / "
            "config.update_config / config.update_integration / "
            "config.set_secret / config.clear_secret"
        )

    __setitem__ = _read_only
    __delitem__ = _read_only
    clear = _read_only
    update = _read_only
    pop = _read_only
    popitem = _read_only
    setdefault = _read_only


SETTINGS = _ReadOnlySettings(_SETTINGS_DATA)


def _apply_legacy_settings_migrations(settings: dict) -> dict:
    if settings.get('flowai_image_model') in RETIRED_FLOWAI_MODELS:
        settings['flowai_image_model'] = 'seedream_5_5'
    if settings.get('image_gen_provider') == 'grok':
        settings['image_gen_provider'] = 'existing'
    return settings


def _effective_flat_view(state: config_store.StoreState) -> dict:
    """Non-secret effective config in the legacy flat key shape.

    Never contains a top-level secret or a nested preset/route ``api_key``;
    those are only reachable through :func:`get_secret`.
    """
    settings = config_store.effective_flat_config(
        state.effective_config(environ=os.environ)
    )
    return _apply_legacy_settings_migrations(settings)


def _refresh_settings_view(state: config_store.StoreState) -> dict:
    """Mutate the shared read-only view in place after a store change."""
    flat = _effective_flat_view(state)
    _SETTINGS_DATA.clear()
    _SETTINGS_DATA.update(flat)
    return flat


def load_settings() -> dict:
    """Load ``config.json`` / ``secrets.json`` (or code defaults).

    The legacy ``settings.json`` is never read or created here; only the
    one-time import script opts into the legacy file explicitly. Returns a
    plain dict copy of the secret-free view.
    """
    global _STORE_STATE
    state = config_store.load_state(
        DATA_DIR, environ=os.environ, legacy_settings_path=None
    )
    _STORE_STATE = state
    return _refresh_settings_view(state)


def reload_settings() -> dict:
    """Refresh the shared view in place for long-lived processes (QQ worker).

    Re-reads the store from disk into the same ``SETTINGS`` object. The model
    catalog is computed on demand from this view, so no separate refresh step
    is needed. Consumers must call this instead of mutating ``SETTINGS`` from
    ``load_settings()`` across process boundaries.
    """
    return load_settings()


def get_secret(name: str) -> str:
    """Resolve one secret through the store (env > secrets.json > empty).

    ``SETTINGS`` deliberately never carries secrets, so this is the only
    secret accessor; there is no compatibility fallback.
    """
    if _STORE_STATE is None:
        return ""
    return _STORE_STATE.get_secret(name, environ=os.environ)


def config_snapshot() -> dict:
    """Return the effective non-secret nested config for read-only consumers.

    Defaults are merged, environment allowlist overrides are applied, and no
    secret value is present. Callers receive a deep copy and cannot mutate the
    live store snapshot.
    """
    if _STORE_STATE is None:
        return {}
    return _STORE_STATE.effective_config(environ=os.environ)


def config_snapshot_flat() -> dict:
    """Effective non-secret config expressed as flat settings-page keys."""
    return config_store.effective_flat_config(config_snapshot())


def configured_default(capability: str) -> str:
    """The optional ``models.defaults.<capability>`` value (empty when unset).

    ``chat`` holds a model key; every other capability holds a provider id.
    Callers fall back to their existing core default when this is empty, so an
    absent value never changes behavior.
    """
    models = config_snapshot().get("models") or {}
    defaults = models.get("defaults") if isinstance(models, dict) else None
    if not isinstance(defaults, dict):
        return ""
    return str(defaults.get(str(capability or "").strip()) or "").strip()


def configured_fallbacks(capability: str) -> tuple[str, ...]:
    """The optional explicit fallback order for one capability (never implicit)."""
    models = config_snapshot().get("models") or {}
    fallbacks = models.get("fallbacks") if isinstance(models, dict) else None
    if not isinstance(fallbacks, dict):
        return ()
    value = fallbacks.get(str(capability or "").strip())
    if not isinstance(value, list):
        return ()
    return tuple(str(item).strip() for item in value if str(item).strip())


def get_integration(section: str) -> dict:
    """Return the effective non-secret config for one integration (#43).

    The result is a deep copy, so callers cannot mutate the live snapshot.
    Unknown sections raise :class:`ConfigValidationError`.
    """
    if section not in config_store.INTEGRATION_SECTIONS:
        raise ConfigValidationError(f"integrations.{section}: 未知集成")
    integrations = config_snapshot().get("integrations") or {}
    value = integrations.get(section)
    if not isinstance(value, dict):
        return {}
    return copy.deepcopy(value)


def update_integration(section: str, updates: dict) -> dict:
    """Validate and persist nested non-secret changes for one integration.

    One atomic write of ``config.json`` + ``secrets.json``; secrets already on
    disk are preserved. Returns the updated effective section. Business
    modules must call this facade, never ``config_store`` directly.
    """
    global _STORE_STATE
    _STORE_STATE = config_store.update_integration(
        DATA_DIR, section, updates, environ=os.environ
    )
    _refresh_settings_view(_STORE_STATE)
    return get_integration(section)


def secret_names(prefix: str = "") -> tuple[str, ...]:
    """Names (never values) of secrets configured in ``secrets.json``.

    MCP header hydration needs the header names because secret names are not
    duplicated into ``config.json``. Values still come exclusively from
    :func:`get_secret`.
    """
    if _STORE_STATE is None:
        return ()
    return _STORE_STATE.secret_names(prefix)


def integration_enabled(name: str, *, default: bool = False) -> bool:
    """Whether one integration switch is on (code default when absent)."""
    return bool(get_integration(name).get("enabled", default))


def secrets_configured() -> dict[str, bool]:
    """Top-level secret names mapped to whether a value is effectively set."""
    return {
        name: bool(get_secret(name))
        for name in config_store.TOP_LEVEL_SECRET_NAMES
    }


def secret_sources() -> dict[str, str]:
    """Top-level secret names mapped to ``"env" | "file" | "none"``."""
    names = config_store.TOP_LEVEL_SECRET_NAMES
    if _STORE_STATE is None:
        return {name: "none" for name in names}
    sources = _STORE_STATE.secret_sources(environ=os.environ)
    return {name: sources.get(name, "none") for name in names}


def update_config(updates: dict) -> None:
    """Explicit non-secret update for future callers (flat key names)."""
    global _STORE_STATE
    _STORE_STATE = config_store.update_config(
        DATA_DIR, updates, environ=os.environ
    )
    _refresh_settings_view(_STORE_STATE)


def apply_settings(
    updates: dict,
    *,
    clear_secrets: "list[str] | tuple[str, ...] | None" = None,
    integration_updates: dict | None = None,
) -> config_store.StoreState:
    """Validate and persist a combined settings request in one store write.

    Used by ``PUT /api/settings`` and the small settings toggles so both
    config.json and secrets.json change together or not at all.
    ``integration_updates`` carries nested integration changes (for example
    enabling an adapter) in the same atomic write. The in-memory flat view is
    swapped only after the write succeeds.
    """
    global _STORE_STATE
    state = config_store.apply_settings(
        DATA_DIR,
        updates,
        clear_secrets=clear_secrets,
        integration_updates=integration_updates,
        environ=os.environ,
        legacy_settings_path=None,
    )
    _STORE_STATE = state
    # Rebuild from the effective snapshot: values that returned to their code
    # default disappear from the overrides and must not stay stale.
    _refresh_settings_view(state)
    return state


def set_secret(name: str, value: str) -> None:
    """Explicit secret write for future callers."""
    global _STORE_STATE
    _STORE_STATE = config_store.write_secret(
        DATA_DIR, name, value, environ=os.environ
    )
    _refresh_settings_view(_STORE_STATE)


def clear_secret(name: str) -> None:
    """Explicit secret clear for future callers (env overrides still win)."""
    global _STORE_STATE
    _STORE_STATE = config_store.clear_secret(DATA_DIR, name, environ=os.environ)
    _refresh_settings_view(_STORE_STATE)


load_settings()

# Gemini 安全设置（全局关闭内容过滤）。chat / sentinel 文本 / sentinel 视觉 /
# 生图共用这一份定义，避免各自漂移。
GEMINI_SAFETY_SETTINGS = [
    {"category": "HARM_CATEGORY_HARASSMENT", "threshold": "BLOCK_NONE"},
    {"category": "HARM_CATEGORY_HATE_SPEECH", "threshold": "BLOCK_NONE"},
    {"category": "HARM_CATEGORY_SEXUALLY_EXPLICIT", "threshold": "BLOCK_NONE"},
    {"category": "HARM_CATEGORY_DANGEROUS_CONTENT", "threshold": "BLOCK_NONE"},
]


def openai_compatible_url(base_url: str, endpoint: str = "/chat/completions") -> str:
    """Build one OpenAI-compatible endpoint URL, normalizing ``/v1`` once.

    ``base_url`` may already contain the concrete endpoint (used as-is),
    stop at the version segment (append only the path), or be a bare origin
    (append ``/v1`` plus the path).
    """
    base = (base_url or "").strip().rstrip("/")
    if not base:
        return ""
    path = "/" + endpoint.strip("/")
    if base.endswith(path):
        return base
    if base.endswith("/v1"):
        return f"{base}{path}"
    return f"{base}/v1{path}"

SENTINEL_ROUTES = set(config_store.SENTINEL_ROUTES)


def normalize_sentinel_route(value) -> str:
    route = str(value or "original").strip().lower()
    return route if route in SENTINEL_ROUTES else "original"

def get_key(provider: str) -> str:
    if provider == "elevenlabs":
        return get_secret("elevenlabs_tts_key")
    if provider == "gemini":
        return get_secret("gemini_key")
    if provider == "gemini_free":
        return get_secret("gemini_free_key") or get_secret("gemini_key")
    if provider == "minimax":
        return get_secret("minimax_tts_key")
    return get_secret("siliconflow_key")

def get_sentinel_config() -> dict:
    """
    返回哨兵模型配置。Luna 使用本机 Codex 登录态；原线路保持兼容。
    """
    route = normalize_sentinel_route(SETTINGS.get("sentinel_route"))
    if route == "codex_luna":
        return {
            "route": "codex_luna",
            "provider": "codex",
            "base_url": "",
            "api_key": "",
            "model": "gpt-6-luna",
            "reasoning_effort": "none",
            "use_openai": False,
            "ready": True,
        }

    base_url = SETTINGS.get("sentinel_base_url", "").strip()
    api_key = get_secret("sentinel_api_key").strip()
    model = SETTINGS.get("sentinel_model", "").strip()
    if base_url and api_key:
        # 自定义中转站 / 硅基流动等 OpenAI 兼容
        return {
            "route": "original",
            "provider": "openai_compatible",
            "base_url": base_url.rstrip("/"),
            "api_key": api_key,
            "model": model or "Qwen/Qwen3.6-35B-A3B",
            "use_openai": True,
            "ready": True,
        }
    # 默认走 Gemini 原生
    gemini_key = get_key("gemini_free")
    return {
        "route": "original",
        "provider": "gemini",
        "base_url": "",
        "api_key": gemini_key,
        "model": model or "gemini-3.1-flash-lite",
        "use_openai": False,
        "ready": bool(gemini_key),
    }

def get_embedding_config() -> dict:
    """
    返回向量模型配置。
    若用户配置了自定义 URL，走 OpenAI 兼容格式；否则走 Gemini 原生 API。
    返回: {"base_url": str, "api_key": str, "model": str, "use_openai": bool}
    """
    base_url = SETTINGS.get("embedding_base_url", "").strip()
    api_key = get_secret("embedding_api_key").strip()
    model = SETTINGS.get("embedding_model", "").strip()
    embedding_default = configured_default("embedding")
    if embedding_default == "gemini":
        # Explicit operator default: never silently switch to the custom route.
        base_url = ""
    if base_url and api_key:
        return {
            "base_url": base_url.rstrip("/"),
            "api_key": api_key,
            "model": model or "Qwen/Qwen3-Embedding-8B",
            "use_openai": True,
        }
    # 默认走 Gemini 原生
    return {
        "base_url": "",
        "api_key": get_key("gemini_free"),
        "model": model or "gemini-embedding-001",
        "use_openai": False,
    }

# ── Worldbook ────────────────────────────────────
def _default_worldbook() -> dict:
    return {
        "ai_persona": "",
        "user_persona": "",
        "system_prompt": "",
        "system_prompt_enabled": True,
        "ai_name": "AI",
        "user_name": "你",
        "persona_schema_version": 1,
        "ai_persona_sections": {},
        "user_persona_sections": {},
        "creative_rules": "",
        "persona_section_locks": {},
        "persona_evolution_enabled": False,
    }

def load_worldbook():
    defaults = _default_worldbook()
    if WORLDBOOK_PATH.exists():
        try:
            data = json.loads(WORLDBOOK_PATH.read_text(encoding='utf-8'))
            if isinstance(data, dict):
                defaults.update(data)
                return defaults
        except Exception:
            pass
    return defaults

def save_worldbook(data: dict):
    WORLDBOOK_PATH.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding='utf-8')

# ── Chat Status ──────────────────────────────────
def load_chat_status() -> dict:
    if CHAT_STATUS_PATH.exists():
        try:
            return json.loads(CHAT_STATUS_PATH.read_text(encoding='utf-8'))
        except Exception:
            pass
    return {"status": "", "updated_at": 0}

def save_chat_status(status: str):
    data = {"status": status, "updated_at": time.time()}
    CHAT_STATUS_PATH.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding='utf-8')

# ── Digest Anchor ────────────────────────────────
def load_digest_anchor() -> float:
    """返回上次总结的时间戳锚点，0.0 表示从未总结过"""
    if DIGEST_ANCHOR_PATH.exists():
        try:
            data = json.loads(DIGEST_ANCHOR_PATH.read_text(encoding='utf-8'))
            return float(data.get("last_digest_ts", 0.0))
        except Exception:
            pass
    return 0.0

def save_digest_anchor(ts: float):
    data = {"last_digest_ts": ts, "updated_at": time.time()}
    DIGEST_ANCHOR_PATH.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding='utf-8')

# ── 文件索引 ─────────────────────────────────────
def load_file_index():
    if INDEX_PATH.exists():
        try:
            return json.loads(INDEX_PATH.read_text(encoding='utf-8'))
        except Exception:
            return {}
    return {}

def save_file_index(idx):
    INDEX_PATH.write_text(json.dumps(idx, ensure_ascii=False, indent=2), encoding='utf-8')

def sanitize_filename(name):
    return re.sub(r'[\\/:*?"<>|\n\r]', '_', name).strip().rstrip('.')

# ── 模型配置 ─────────────────────────────────────
CUSTOM_OPENAI_PROVIDER = "custom_openai"
CUSTOM_REASONING_EFFORTS = {"low", "medium", "high", "max"}
DEPRECATED_MODEL_PROVIDERS = {"gemini_cli"}
DEPRECATED_MODEL_KEYS = {"CLI-3.1pro", "AGY-3.1pro"}

# AGY 只走 ACP 线路。开关：只展示列出的官方 slug，修改后重启服务器、刷新页面。
# antigravity_models.json 是自动生成的缓存，不要在那里修改开关。
ANTIGRAVITY_ACP_ENABLED_MODELS = (
    "gemini-4-neon-low", "gemini-4-neon-high","gemini-4-carbon-low",
    "gemini-helium-high",
    "gemini-4-hydrogen-low", "gemini-4-hydrogen-high",
    "claude-opus-5-5-medium","claude-sonnet-5-5-medium",
)
ANTIGRAVITY_CATALOG_MODELS = set(ANTIGRAVITY_ACP_ENABLED_MODELS)


def antigravity_model_supports_vision(model: str) -> bool:
    return model.startswith(("gemini-", "claude-"))


def antigravity_model_supports_audio(model: str) -> bool:
    return model.startswith("gemini-")


def _read_antigravity_models() -> dict:
    try:
        rows = json.loads(ANTIGRAVITY_MODELS_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(rows, dict):
        return {}
    return {
        key: {**value, "vision": antigravity_model_supports_vision(value.get("model", "")),
              "audio": antigravity_model_supports_audio(value.get("model", ""))}
        for key, value in rows.items()
        if isinstance(key, str) and key.startswith("AGY · ")
        and isinstance(value, dict) and value.get("provider") == "antigravity_cli"
        and value.get("model") in ANTIGRAVITY_CATALOG_MODELS
    }


ANTIGRAVITY_MODELS = _read_antigravity_models()

# Reuse the store's default + env allowlist so this compatibility constant
# cannot drift from the effective ``models.vertex_credentials_path``.
VERTEX_CREDENTIALS_PATH = Path(
    config_snapshot().get("models", {}).get("vertex_credentials_path")
    or config_store.default_vertex_credentials_path()
).expanduser()

BUILTIN_MODELS = {
    # "硅基GLM-5.2":      {"provider": "siliconflow", "model": "zai-org/GLM-5.2", "vision": False},
    # Gemini 和 Vertex 的 thinking_level 可填 low、medium 或 high，省略或留空时使用模型默认档位。
    "官3.8h":  {"provider": "gemini", "model": "gemini-3.8-flash", "vision": True, "audio": True, "thinking_level": "high"},
    "官hydrogen":  {"provider": "gemini", "model": "gemini-4-hydrogen", "vision": True, "audio": True, "thinking_level": "medium"},
    "官neon":  {"provider": "gemini", "model": "gemini-4-neon", "vision": True, "audio": True, "thinking_level": "low"},
    "官Argon":  {"provider": "gemini", "model": "gemini-4-argon", "vision": True, "audio": True, "thinking_level": "low"},
    "官Carbon":  {"provider": "gemini", "model": "gemini-4-carbon", "vision": True, "audio": True, "thinking_level": "low"},
    # Vertex 在这里添加模型；vision 表示看图，audio 表示接收音频。
    "Ver·3.8h": {"provider": "vertex", "model": "gemini-3.8-flash", "vision": True, "audio": True,  "thinking_level": "high"},
    "Ver·Hydrogen(M)": {"provider": "vertex", "model": "gemini-4-hydrogen", "vision": True, "audio": True,  "thinking_level": "medium"},
    "Ver·Argon": {"provider": "vertex", "model": "gemini-4-argon", "vision": True, "audio": True,  "thinking_level": "low"},
    "Ver·Carbon": {"provider": "vertex", "model": "gemini-4-carbon", "vision": True, "audio": True, "thinking_level": "low"},
    "Ver·Neon(H)": {"provider": "vertex", "model": "gemini-4-neon", "vision": True, "audio": True, "thinking_level": "high"},
    "Ver·Neon(L)": {"provider": "vertex", "model": "gemini-4-neon", "vision": True, "audio": True, "thinking_level": "low"},
    "Codex-5.6-Sol":      {"provider": "codex_cli",  "model": "gpt-5.6-sol", "vision": True, "transport_mode": "safe_live"},
    "Codex-6.1-Sol":   {"provider": "codex_cli",  "model": "gpt-6.1-sol", "vision": True, "transport_mode": "safe_live"},
    "Codex-6.3-Astra": {"provider": "codex_cli",  "model": "gpt-6.3-astra", "vision": True, "audio": True, "transport_mode": "safe_live"},
    "Codex-6.2-Sol":   {"provider": "codex_cli",  "model": "gpt-6.2-sol", "vision": True, "transport_mode": "safe_live"},
}

# 本机配置好凭证后启用 Vertex 线路。
if not VERTEX_CREDENTIALS_PATH.is_file():
    BUILTIN_MODELS = {
        key: cfg for key, cfg in BUILTIN_MODELS.items()
        if cfg["provider"] != "vertex"
    }


def _clean_text(value) -> str:
    return str(value or "").strip()


def normalize_custom_model_routes(value, *, hydrate_keys: bool = True) -> list[dict]:
    """把设置页保存的自定义 OpenAI 兼容线路清洗成稳定结构。

    Runtime refreshes (the default) resolve each route's API key through
    :func:`get_secret` by stable route id; the flat/nested snapshot's
    ``api_key`` is never trusted. The settings write path passes
    ``hydrate_keys=False`` because its submitted items already carry the
    validated (possibly brand-new) key.
    """
    if not isinstance(value, list):
        return []
    routes: list[dict] = []
    seen_route_ids: set[str] = set()
    seen_model_keys: set[str] = set()
    for idx, item in enumerate(value, start=1):
        if not isinstance(item, dict):
            continue
        base_url = _clean_text(item.get("base_url")).rstrip("/")
        raw_models = item.get("models")
        if not base_url or not isinstance(raw_models, list):
            continue
        route_id = _clean_text(item.get("id")) or f"custom_route_{idx}"
        route_id = sanitize_filename(route_id).replace(" ", "_") or f"custom_route_{idx}"
        while route_id in seen_route_ids:
            route_id = f"{route_id}_{idx}"
        seen_route_ids.add(route_id)
        if hydrate_keys:
            api_key = get_secret(f"custom_model_routes.{route_id}.api_key")
        else:
            api_key = _clean_text(item.get("api_key"))
        route_name = _clean_text(item.get("name")) or f"自定义线路 {idx}"
        models: list[dict] = []
        for raw_model in raw_models:
            if isinstance(raw_model, str):
                model_id = _clean_text(raw_model)
                model_key = model_id
                vision = True
                audio = False
                video = False
                use_default_reasoning_effort = True
                reasoning_effort = "high"
            elif isinstance(raw_model, dict):
                model_id = _clean_text(raw_model.get("model") or raw_model.get("model_id"))
                model_key = _clean_text(raw_model.get("key") or raw_model.get("name") or model_id)
                vision = bool(raw_model.get("vision", True))
                audio = raw_model.get("audio") is True
                video = raw_model.get("video") is True
                use_default_reasoning_effort = raw_model.get("use_default_reasoning_effort") is not False
                reasoning_effort = _clean_text(raw_model.get("reasoning_effort")).lower()
                if reasoning_effort not in CUSTOM_REASONING_EFFORTS:
                    reasoning_effort = "high"
            else:
                continue
            if not model_id or not model_key:
                continue
            if model_key in BUILTIN_MODELS or model_key in seen_model_keys:
                continue
            seen_model_keys.add(model_key)
            models.append({
                "key": model_key,
                "model": model_id,
                "vision": vision,
                "audio": audio,
                "video": video,
                "use_default_reasoning_effort": use_default_reasoning_effort,
                "reasoning_effort": reasoning_effort,
            })
        if models:
            routes.append({
                "id": route_id,
                "name": route_name,
                "base_url": base_url,
                "api_key": api_key,
                "models": models,
            })
    return routes


_ANTIGRAVITY_KEY_PREFIXES = ("AGY ACP · ", "AGY · ", "ACP · ")


def format_antigravity_acp_key(key: str) -> str:
    cleaned = _clean_text(key)
    for prefix in _ANTIGRAVITY_KEY_PREFIXES:
        if cleaned.startswith(prefix):
            body = cleaned[len(prefix):].strip()
            if re.match(r"^Gemini\s+", body, flags=re.IGNORECASE):
                body = re.sub(r"^Gemini\s+", "", body, count=1, flags=re.IGNORECASE)
                body = re.sub(r"^(\d+(?:\.\d+)?)\s+([A-Za-z])", r"\1\2", body)
                body = re.sub(r"\s+\(", "(", body)
            return f"ACP · {body}"
    return cleaned


def _antigravity_routes() -> dict:
    return {
        format_antigravity_acp_key(key): {**cfg, "provider": "antigravity_acp"}
        for key, cfg in ANTIGRAVITY_MODELS.items()
        if cfg["model"] in ANTIGRAVITY_ACP_ENABLED_MODELS
    }


def replace_antigravity_models(models: dict, *, persist: bool = False) -> None:
    """Apply the AGY switches; save the whole catalog so newly enabled switches work after restart.

    This only updates the source catalog (:data:`ANTIGRAVITY_MODELS`); the
    effective model view is derived from it on demand.
    """
    if persist:
        temporary = ANTIGRAVITY_MODELS_PATH.with_suffix(".tmp")
        temporary.write_text(json.dumps(models, ensure_ascii=False, indent=2), encoding="utf-8")
        temporary.replace(ANTIGRAVITY_MODELS_PATH)
    models = {key: {**value, "vision": antigravity_model_supports_vision(value.get("model", "")),
                   "audio": antigravity_model_supports_audio(value.get("model", ""))}
              for key, value in models.items()
              if value.get("model") in ANTIGRAVITY_CATALOG_MODELS}
    ANTIGRAVITY_MODELS.clear()
    ANTIGRAVITY_MODELS.update(models)


def _effective_models() -> dict[str, dict]:
    """Compose the effective model catalog from the current config snapshot.

    Built on demand from :data:`BUILTIN_MODELS`, the saved ACP catalog and the
    custom OpenAI-compatible routes in ``SETTINGS``. Every call returns fresh
    dicts, so callers cannot mutate the source state through the result.
    """
    models: dict[str, dict] = {
        key: dict(cfg) for key, cfg in BUILTIN_MODELS.items()
    }
    models.update({key: dict(cfg) for key, cfg in _antigravity_routes().items()})
    for route in normalize_custom_model_routes(SETTINGS.get("custom_model_routes")):
        for item in route.get("models", []):
            models[item["key"]] = {
                "provider": CUSTOM_OPENAI_PROVIDER,
                "model": item["model"],
                "vision": bool(item.get("vision", True)),
                "audio": item.get("audio") is True,
                "video": item.get("video") is True,
                "use_default_reasoning_effort": item.get("use_default_reasoning_effort") is not False,
                "reasoning_effort": item.get("reasoning_effort", "high"),
                "base_url": route["base_url"],
                "api_key": route.get("api_key", ""),
                "route_id": route["id"],
                "route_name": route["name"],
            }
    visible = SETTINGS.get("models_visible_providers")
    if isinstance(visible, str):
        visible = [visible]
    if isinstance(visible, (list, tuple)):
        allowed = {str(item).strip() for item in visible if str(item).strip()}
        if allowed:
            models = {
                key: cfg
                for key, cfg in models.items()
                if str(cfg.get("provider") or "").strip() in allowed
            }
    return models


def codex_model_supports_audio(model: str) -> bool:
    """Whether an effective Codex CLI route with this API model accepts audio."""
    return any(
        cfg.get("provider") == "codex_cli"
        and cfg.get("model") == model
        and cfg.get("audio") is True
        for cfg in _effective_models().values()
    )


def model_config(model_key: str | None) -> dict | None:
    """Return one effective model entry, including the route API key.

    Runtime dispatch needs the relay key; every display/readiness consumer
    should use :func:`model_catalog_entries` or :func:`visible_models`, which
    never expose it.
    """
    return _effective_models().get(_clean_text(model_key))


def model_catalog_entries() -> dict[str, dict]:
    """Secret-free effective model catalog for read-only consumers."""
    return {
        key: {name: value for name, value in cfg.items() if name != "api_key"}
        for key, cfg in _effective_models().items()
    }


def model_supports_safe_live(model_key: str | None) -> bool:
    """Every registered route uses the same checked text stream."""
    return _clean_text(model_key) in _effective_models()


def resolve_model_transport_mode(model_key: str | None) -> str:
    """Ignore historical overrides, including those saved by older clients."""
    return "safe_live"


def _is_deprecated_entry(key: str, cfg: dict) -> bool:
    if key in DEPRECATED_MODEL_KEYS:
        return True
    return (cfg.get("provider") or "") in DEPRECATED_MODEL_PROVIDERS


def is_model_deprecated(model_key: str | dict | None) -> bool:
    if isinstance(model_key, dict):
        return (model_key.get("provider") or "") in DEPRECATED_MODEL_PROVIDERS
    key = _clean_text(model_key)
    if key in DEPRECATED_MODEL_KEYS:
        return True
    cfg = _effective_models().get(key) or {}
    return (cfg.get("provider") or "") in DEPRECATED_MODEL_PROVIDERS


def visible_models():
    """Iterate the effective, non-deprecated catalog (secret-free)."""
    for key, cfg in model_catalog_entries().items():
        if not _is_deprecated_entry(key, cfg):
            yield key, cfg


def default_model_key() -> str:
    """Operator default when configured, else the first visible model key."""
    return resolve_model_key("")


def resolve_model_key(model_key: str | None) -> str:
    key = _clean_text(model_key)
    models = _effective_models()
    if key and key not in models and key.startswith(_ANTIGRAVITY_KEY_PREFIXES):
        key = format_antigravity_acp_key(key)
    # ``models.defaults.chat`` is an operator override for an absent/unknown
    # saved key; an explicit visible key still wins.
    configured = configured_default("chat")
    for candidate in (key, configured):
        cfg = models.get(candidate)
        if cfg is not None and not _is_deprecated_entry(candidate, cfg):
            return candidate
    for candidate, cfg in models.items():
        if not _is_deprecated_entry(candidate, cfg):
            return candidate
    return key or configured

# ── 摄像头默认配置 ───────────────────────────────
DEFAULT_CAM_CFG = {
    "camera_index": 0,
    "active_source": "local",
    "esp32_cam_url": "",
    "auto_interval_min": 10,
    "auto_interval_max": 20,
    "max_screenshots": 200,
    "include_pc_screen": False,
    "monitor_enabled": False,
    "quiet_hours_enabled": False,
    "quiet_hours_start": "00:00",
    "quiet_hours_end": "09:00",
    "alert_sound_quiet_enabled": False,
    "alert_sound_quiet_start": "23:00",
    "alert_sound_quiet_end": "08:00",
    "wake_mode": "aion",
}

CAM_WAKE_MODES = {"aion", "connor", "smart"}


def normalize_hhmm(value: object, default: str) -> str:
    parts = str(value or "").strip().split(":")
    if len(parts) != 2:
        return default
    try:
        hour, minute = int(parts[0]), int(parts[1])
    except ValueError:
        return default
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        return default
    return f"{hour:02d}:{minute:02d}"


def normalize_camera_wake_mode(value: object) -> str:
    mode = str(value or "").strip().lower()
    return mode if mode in CAM_WAKE_MODES else "aion"

def load_cam_config() -> dict:
    if CAM_CONFIG_PATH.exists():
        with open(CAM_CONFIG_PATH, "r", encoding="utf-8") as f:
            cfg = json.load(f)
        # 兼容旧配置：将 auto_interval（秒）迁移为 min/max（分钟）
        if "auto_interval" in cfg and "auto_interval_min" not in cfg:
            old_minutes = max(1, cfg.pop("auto_interval", 600) // 60)
            cfg["auto_interval_min"] = old_minutes
            cfg["auto_interval_max"] = old_minutes
        elif "auto_interval" in cfg:
            cfg.pop("auto_interval", None)
        for k, v in DEFAULT_CAM_CFG.items():
            cfg.setdefault(k, v)
        cfg["wake_mode"] = normalize_camera_wake_mode(cfg.get("wake_mode"))
        cfg["alert_sound_quiet_enabled"] = bool(cfg.get("alert_sound_quiet_enabled", False))
        for key in ("alert_sound_quiet_start", "alert_sound_quiet_end"):
            cfg[key] = normalize_hhmm(cfg.get(key), DEFAULT_CAM_CFG[key])
        return cfg
    return dict(DEFAULT_CAM_CFG)

def save_cam_config(cfg: dict):
    with open(CAM_CONFIG_PATH, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)

# ── 允许上传的文件类型 ────────────────────────────
ALLOWED_TYPES = {'image/jpeg', 'image/png', 'image/gif', 'image/webp',
                 'video/mp4', 'video/webm', 'video/quicktime',
                 'audio/webm', 'audio/ogg', 'audio/wav', 'audio/mp4',
                 'audio/mpeg', 'audio/x-wav'}
