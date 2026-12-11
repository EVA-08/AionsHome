"""One-time import of legacy configuration files into the new store (#39).

The public entry point is :func:`build_plan`: it reads the legacy files under
an explicit data directory and returns a plain ``dict`` with the keys
``config``, ``secrets``, ``unmapped``, ``conflicts`` and ``sources``. It never
writes anything, so the CLI can use it for a dry run.

:func:`apply_plan` is the only writing step. It validates the proposed state
with the same models as :mod:`config_store`, then atomically writes
``config.json`` and ``secrets.json``. Legacy sources are never modified,
renamed or deleted, and the legacy ``settings.json`` is never created.

This module is intentionally not imported by any runtime module.
"""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Any, Mapping

import config_store
from mcp_headers import is_secret_header as _header_is_secret
from mcp_headers import sanitize_server_id as _sanitize_server_id

SETTINGS_FILENAME = "settings.json"
LOCATION_FILENAME = "location_config.json"
XHS_FILENAME = "xhs_lite_config.json"
HOME_ASSISTANT_FILENAME = "home_assistant_mcp.json"
HOME_ASSISTANT_EVENTS_FILENAME = "home_assistant_events.json"
MCP_FILENAME = "mcp_servers.json"
QQ_CREDENTIALS_PATH = Path("qq_social") / "credentials.json"
FUND_FILENAME = "fund_config.json"
TAOBAO_FILENAME = "taobao.sqlite3"
OPENCLAW_SOURCE = "openclaw"

# Runtime state that historically lived in settings.json but must not move into
# config.json (spec §2). Reported so nothing disappears silently.
_RUNTIME_SETTINGS_KEYS = frozenset(
    {
        "idle_autonomy_next_delay_minutes",
        "idle_autonomy_last_actor",
        "wechat_last_route",
        "wechat_bridge_bindings",
        "wechat_bridge_pending_bindings",
        "wechat_bridge_pending_images",
        "wechat_bridge_last_send",
        "wechat_mode_sessions",
    }
)

_LOCATION_HOME_KEYS = {"home_lng": "lng", "home_lat": "lat"}
_LOCATION_THRESHOLD_KEYS = (
    "home_threshold",
    "movement_threshold",
    "heartbeat_outdoor_min",
    "heartbeat_home_min",
)
_LOCATION_POI_KEYS = {"poi_types": "types", "poi_radius": "radius"}
_LOCATION_QUIET_KEYS = {
    "quiet_hours_enabled": "enabled",
    "quiet_hours_start": "start",
    "quiet_hours_end": "end",
}

_XHS_DIRECT_KEYS = frozenset(
    {
        "enabled",
        "auto_enabled",
        "allow_write_comments",
        "free_roam_enabled",
        "share_interesting_to_chat",
        "parse_user_shared_links",
        "min_auto_roam_interval_minutes",
        "max_auto_roams_per_day",
        "max_writes_per_day",
        "risk_cooldown_minutes",
        "task_instruction",
        "use_following_list",
        "max_following_pages",
        "no_proxy",
        "actors",
        "read_delay_min_seconds",
        "read_delay_max_seconds",
        "write_delay_seconds",
        "max_comments_for_prompt",
        "max_images_for_prompt",
        "comment_signature_template",
        "mention_include_comment_replies",
        "mention_in_auto_roam",
    }
)
_XHS_TARGET_KEYS = {
    "target_user_id": "user_id",
    "target_resolved_user_id": "resolved_user_id",
    "target_nickname": "nickname",
    "target_profile_url": "profile_url",
}
_XHS_RUNTIME_KEYS = frozenset(
    {
        "logged_in_user_id",
        "logged_in_nickname",
        "logged_in_red_id",
        "last_login_check_at",
    }
)
_XHS_TARGET_SECRET_KEYS = {"target_xsec_token": "integrations.xhs.target_xsec_token"}

_HOME_ASSISTANT_KEYS = frozenset({"ha_url", "ha_token", "dry_run", "allowed_domains"})

_FUND_KEYS = frozenset({"enabled", "tendency"})
_TAOBAO_KEYS = {
    "transport": "transport",
    "url": "url",
    "autonomy_enabled": "enabled",
}

_MISSING = object()


class ImportTargetExistsError(RuntimeError):
    """The import would overwrite existing target files without ``--force``."""


# ── Small helpers ────────────────────────────────────────────────────────────
def _read_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return _MISSING


def _as_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    return str(value).strip().lower() in {"1", "true", "yes", "on"}


def _clean_url(value: Any) -> str:
    return str(value or "").strip().rstrip("/")


def _clean_domains(value: Any) -> list[str]:
    if isinstance(value, str):
        return [item.strip() for item in value.split(",") if item.strip()]
    if isinstance(value, list):
        return [str(item).strip() for item in value if str(item).strip()]
    return []


def _get_nested(target: Mapping[str, Any], path: tuple[str, ...]) -> tuple[bool, Any]:
    cursor: Any = target
    for key in path:
        if not isinstance(cursor, Mapping) or key not in cursor:
            return False, None
        cursor = cursor[key]
    return True, cursor


def _set_nested(target: dict[str, Any], path: tuple[str, ...], value: Any) -> None:
    cursor = target
    for key in path[:-1]:
        child = cursor.get(key)
        if not isinstance(child, dict):
            child = {}
            cursor[key] = child
        cursor = child
    cursor[path[-1]] = value


# ── Plan builder ─────────────────────────────────────────────────────────────
class _Plan:
    """Accumulates mapped values and keeps enough origin data for conflicts."""

    def __init__(self) -> None:
        self.config: dict[str, Any] = {}
        self.secrets: dict[str, str] = {}
        self.unmapped: list[dict[str, Any]] = []
        self.conflicts: list[dict[str, Any]] = []
        self.sources: list[str] = []
        self._config_origins: dict[str, str] = {}
        self._secret_origins: dict[str, str] = {}

    def add_source(self, name: str) -> None:
        if name not in self.sources:
            self.sources.append(name)

    def add_unmapped(self, source: str, key: str, *, reason: str | None = None) -> None:
        item: dict[str, Any] = {"source": source, "key": key}
        if reason:
            item["reason"] = reason
        self.unmapped.append(item)

    def add_conflict(self, target: str, first: str, second: str) -> None:
        sources: list[str] = []
        for source in (first, second):
            if source not in sources:
                sources.append(source)
        self.conflicts.append({"target": target, "sources": sources})

    def set_config(self, path: tuple[str, ...], value: Any, source: str) -> None:
        target = "config." + ".".join(path)
        found, existing = _get_nested(self.config, path)
        if found:
            if existing != value:
                self.add_conflict(target, self._config_origins.get(target, source), source)
            return
        _set_nested(self.config, path, value)
        self._config_origins[target] = source

    def set_secret(self, name: str, value: Any, source: str) -> None:
        text = "" if value is None else str(value)
        if not text:
            return
        target = f"secrets.{name}"
        if name in self.secrets:
            if self.secrets[name] != text:
                self.add_conflict(target, self._secret_origins.get(target, source), source)
            return
        self.secrets[name] = text
        self._secret_origins[target] = source

    def merge_config(self, value: Any, source: str, path: tuple[str, ...] = ()) -> None:
        if isinstance(value, dict):
            for key, child in value.items():
                self.merge_config(child, source, path + (key,))
        else:
            self.set_config(path, value, source)

    def to_dict(self) -> dict[str, Any]:
        return {
            "config": self.config,
            "secrets": self.secrets,
            "unmapped": self.unmapped,
            "conflicts": self.conflicts,
            "sources": self.sources,
        }


# ── settings.json ────────────────────────────────────────────────────────────
_LEGACY_IMAGE_TRIPLE = (
    "image_gen_base_url",
    "image_gen_api_key",
    "image_gen_model",
)


def _maybe_synthesize_image_preset(plan: _Plan, flat: dict[str, Any]) -> None:
    """Collapse the legacy image triple into one ``default`` preset.

    When presets already exist the triple is not written anywhere: each
    leftover field is reported as unmapped so operator can drop it manually.
    """
    existing = flat.get("image_gen_api_presets")
    if isinstance(existing, list) and existing:
        for key in _LEGACY_IMAGE_TRIPLE:
            if key in flat:
                plan.add_unmapped(
                    SETTINGS_FILENAME,
                    key,
                    reason="legacy_image_field_ignored",
                )
                flat.pop(key, None)
        return
    base_url = str(flat.get("image_gen_base_url") or "").strip()
    model = str(flat.get("image_gen_model") or "").strip()
    if not base_url or not model:
        return
    api_key = str(flat.get("image_gen_api_key") or "").strip()
    for key in (*_LEGACY_IMAGE_TRIPLE, "image_gen_active_preset_id"):
        flat.pop(key, None)
    plan.set_config(
        ("models", "image_presets"),
        [{"id": "default", "name": model, "base_url": base_url, "model": model}],
        SETTINGS_FILENAME,
    )
    plan.set_config(("models", "image_active_preset_id"), "default", SETTINGS_FILENAME)
    if api_key:
        plan.set_secret(
            "image_gen_api_presets.default.api_key", api_key, SETTINGS_FILENAME
        )


_ELEVENLABS_EVIDENCE = (
    "elevenlabs_tts_key",
    "elevenlabs_tts_model",
    "elevenlabs_aion_voice_id",
    "elevenlabs_connor_voice_id",
)
_MINIMAX_EVIDENCE = (
    "minimax_tts_key",
    "minimax_tts_model",
    "minimax_aion_voice_id",
    "minimax_connor_voice_id",
)


def _enable_configured_adapters(
    plan: _Plan, flat: Mapping[str, Any], source: str
) -> None:
    """Turn on optional integrations whose legacy config shows real use.

    Evidence is a stored key, provider, voice/model, or capability switch. A
    key that is later cleared keeps the integration on; readiness then reports
    the missing key instead of silently reverting to "not enabled".
    """

    def enable(section: str) -> None:
        plan.set_config(("integrations", section, "enabled"), True, source)

    if any(str(flat.get(field) or "").strip() for field in _ELEVENLABS_EVIDENCE):
        enable("elevenlabs")
    if any(str(flat.get(field) or "").strip() for field in _MINIMAX_EVIDENCE):
        enable("minimax_tts")
    if str(flat.get("asr_provider") or "").strip() == "dashscope":
        enable("dashscope_asr")
    provider = str(flat.get("image_gen_provider") or "").strip()
    if provider == "codex":
        enable("codex_image")
    elif provider == "flowai":
        enable("flowwall_image")
    if _as_bool(flat.get("song_gen_enabled")) and str(
        flat.get("gemini_key") or ""
    ).strip():
        enable("lyria_song")

    capabilities = flat.get("ai_prompt_capabilities")
    if isinstance(capabilities, Mapping) and _as_bool(
        capabilities.get("expressive_voice")
    ):
        plan.set_config(
            ("integrations", "elevenlabs", "expressive_voice_enabled"),
            True,
            source,
        )


def _import_settings(root: Path, plan: _Plan) -> None:
    path = root / SETTINGS_FILENAME
    if not path.exists():
        return
    data = _read_json(path)
    plan.add_source(SETTINGS_FILENAME)
    if data is _MISSING or not isinstance(data, dict):
        plan.add_unmapped(SETTINGS_FILENAME, "<root>", reason="unreadable")
        return

    flat = dict(data)
    _maybe_synthesize_image_preset(plan, flat)

    for key in list(flat):
        if key in _RUNTIME_SETTINGS_KEYS:
            plan.add_unmapped(SETTINGS_FILENAME, key, reason="runtime_state")
            flat.pop(key)

    plan.merge_config(config_store.config_from_flat(flat), SETTINGS_FILENAME)
    for name, value in config_store.secrets_from_flat(flat).items():
        plan.set_secret(name, value, SETTINGS_FILENAME)
    _enable_configured_adapters(plan, flat, SETTINGS_FILENAME)

    for key in flat:
        if key in config_store.SUPPORTED_CONFIG_KEYS:
            continue
        if config_store.is_known_secret_name(key):
            continue
        plan.add_unmapped(SETTINGS_FILENAME, key)


# ── location_config.json ─────────────────────────────────────────────────────
def _import_location(root: Path, plan: _Plan) -> None:
    path = root / LOCATION_FILENAME
    if not path.exists():
        return
    data = _read_json(path)
    plan.add_source(LOCATION_FILENAME)
    if data is _MISSING or not isinstance(data, dict):
        plan.add_unmapped(LOCATION_FILENAME, "<root>", reason="unreadable")
        return

    known: set[str] = set()
    if "amap_key" in data:
        plan.set_secret(
            "integrations.location.amap_key", data["amap_key"], LOCATION_FILENAME
        )
        known.add("amap_key")
    if "enabled" in data:
        plan.set_config(
            ("integrations", "location", "enabled"), data["enabled"], LOCATION_FILENAME
        )
        known.add("enabled")
    for old, new in _LOCATION_HOME_KEYS.items():
        if old in data:
            plan.set_config(
                ("integrations", "location", "home", new), data[old], LOCATION_FILENAME
            )
            known.add(old)
    for old in _LOCATION_THRESHOLD_KEYS:
        if old in data:
            plan.set_config(
                ("integrations", "location", "thresholds", old),
                data[old],
                LOCATION_FILENAME,
            )
            known.add(old)
    for old, new in _LOCATION_POI_KEYS.items():
        if old in data:
            plan.set_config(
                ("integrations", "location", "poi", new), data[old], LOCATION_FILENAME
            )
            known.add(old)
    for old, new in _LOCATION_QUIET_KEYS.items():
        if old in data:
            plan.set_config(
                ("integrations", "location", "quiet_hours", new),
                data[old],
                LOCATION_FILENAME,
            )
            known.add(old)

    for key in data:
        if key not in known:
            plan.add_unmapped(LOCATION_FILENAME, key)


# ── xhs_lite_config.json ─────────────────────────────────────────────────────
def _import_xhs(root: Path, plan: _Plan) -> None:
    path = root / XHS_FILENAME
    if not path.exists():
        return
    data = _read_json(path)
    plan.add_source(XHS_FILENAME)
    if data is _MISSING or not isinstance(data, dict):
        plan.add_unmapped(XHS_FILENAME, "<root>", reason="unreadable")
        return

    known: set[str] = set()
    if "cookie" in data:
        plan.set_secret("integrations.xhs.cookie", data["cookie"], XHS_FILENAME)
        known.add("cookie")
    for old, secret_name in _XHS_TARGET_SECRET_KEYS.items():
        if old in data:
            plan.set_secret(secret_name, data[old], XHS_FILENAME)
            known.add(old)

    for key in _XHS_DIRECT_KEYS:
        if key not in data:
            continue
        target_key = "no_proxy" if key == "no_proxy" else key
        plan.set_config(("integrations", "xhs", target_key), data[key], XHS_FILENAME)
        known.add(key)

    if "browser_no_proxy" in data:
        if "no_proxy" not in data:
            plan.set_config(
                ("integrations", "xhs", "no_proxy"),
                _as_bool(data["browser_no_proxy"]),
                XHS_FILENAME,
            )
        known.add("browser_no_proxy")

    target = {
        new: data[old]
        for old, new in _XHS_TARGET_KEYS.items()
        if old in data
    }
    if target:
        plan.set_config(("integrations", "xhs", "targets"), [target], XHS_FILENAME)
    known.update(_XHS_TARGET_KEYS)
    known.update(_XHS_RUNTIME_KEYS)
    known.update(_XHS_TARGET_SECRET_KEYS)

    for key in data:
        if key in known:
            continue
        plan.add_unmapped(XHS_FILENAME, key)
    for key in _XHS_RUNTIME_KEYS:
        if key in data:
            plan.add_unmapped(XHS_FILENAME, key, reason="runtime_state")


# ── home_assistant_mcp.json (+ events enabled) ───────────────────────────────
def _import_home_assistant(root: Path, plan: _Plan) -> None:
    path = root / HOME_ASSISTANT_FILENAME
    if path.exists():
        data = _read_json(path)
        plan.add_source(HOME_ASSISTANT_FILENAME)
        if data is _MISSING or not isinstance(data, dict):
            plan.add_unmapped(HOME_ASSISTANT_FILENAME, "<root>", reason="unreadable")
        else:
            known: set[str] = set()
            if "ha_url" in data:
                plan.set_config(
                    ("integrations", "home_assistant", "url"),
                    _clean_url(data["ha_url"]),
                    HOME_ASSISTANT_FILENAME,
                )
                known.add("ha_url")
            if "ha_token" in data:
                plan.set_secret(
                    "integrations.home_assistant.token",
                    data["ha_token"],
                    HOME_ASSISTANT_FILENAME,
                )
                known.add("ha_token")
            if "dry_run" in data:
                plan.set_config(
                    ("integrations", "home_assistant", "dry_run"),
                    data["dry_run"],
                    HOME_ASSISTANT_FILENAME,
                )
                known.add("dry_run")
            if "allowed_domains" in data:
                plan.set_config(
                    ("integrations", "home_assistant", "allowed_domains"),
                    _clean_domains(data["allowed_domains"]),
                    HOME_ASSISTANT_FILENAME,
                )
                known.add("allowed_domains")
            for key in data:
                if key not in known:
                    plan.add_unmapped(HOME_ASSISTANT_FILENAME, key)

    events_path = root / HOME_ASSISTANT_EVENTS_FILENAME
    if events_path.exists():
        events = _read_json(events_path)
        plan.add_source(HOME_ASSISTANT_EVENTS_FILENAME)
        if events is _MISSING or not isinstance(events, dict):
            plan.add_unmapped(
                HOME_ASSISTANT_EVENTS_FILENAME, "<root>", reason="unreadable"
            )
        elif "enabled" in events:
            # Only the integration switch migrates; entities/rules stay put.
            plan.set_config(
                ("integrations", "home_assistant", "events_enabled"),
                _as_bool(events["enabled"]),
                HOME_ASSISTANT_EVENTS_FILENAME,
            )


# ── mcp_servers.json ─────────────────────────────────────────────────────────
def _import_mcp(root: Path, plan: _Plan) -> None:
    path = root / MCP_FILENAME
    if not path.exists():
        return
    data = _read_json(path)
    plan.add_source(MCP_FILENAME)
    if data is _MISSING or not isinstance(data, dict):
        plan.add_unmapped(MCP_FILENAME, "<root>", reason="unreadable")
        return

    raw_servers = data.get("servers")
    if not isinstance(raw_servers, list):
        plan.add_unmapped(MCP_FILENAME, "servers", reason="not_a_list")
        raw_servers = []

    used_ids: set[str] = set()
    servers: list[dict[str, Any]] = []
    for index, raw in enumerate(raw_servers):
        if not isinstance(raw, dict):
            plan.add_unmapped(MCP_FILENAME, f"servers[{index}]", reason="not_an_object")
            continue
        server_id = _sanitize_server_id(
            raw.get("id") or raw.get("name"), index, used_ids
        )
        server = {key: value for key, value in raw.items() if key != "headers"}
        server["id"] = server_id
        headers = raw.get("headers")
        plain_headers: dict[str, Any] = {}
        if isinstance(headers, dict):
            for header_name, header_value in headers.items():
                name = str(header_name)
                if _header_is_secret(name):
                    plan.set_secret(
                        f"integrations.mcp.servers.{server_id}.headers.{name}",
                        header_value,
                        MCP_FILENAME,
                    )
                else:
                    plain_headers[name] = header_value
        elif headers not in (None, {}):
            plan.add_unmapped(
                MCP_FILENAME, f"servers[{index}].headers", reason="not_an_object"
            )
        server["headers"] = plain_headers
        servers.append(server)

    plan.set_config(("integrations", "mcp", "servers"), servers, MCP_FILENAME)
    for key in data:
        if key != "servers":
            plan.add_unmapped(MCP_FILENAME, key)


# ── qq_social/credentials.json ───────────────────────────────────────────────
def _import_qq(root: Path, plan: _Plan) -> None:
    path = root / QQ_CREDENTIALS_PATH
    if not path.exists():
        return
    data = _read_json(path)
    source = QQ_CREDENTIALS_PATH.as_posix()
    plan.add_source(source)
    if data is _MISSING or not isinstance(data, dict):
        plan.add_unmapped(source, "<root>", reason="unreadable")
        return

    preferred = [actor for actor in ("aion", "connor") if actor in data]
    ordered = preferred + sorted(actor for actor in data if actor not in preferred)
    for actor in ordered:
        entry = data[actor]
        if not isinstance(entry, dict):
            plan.add_unmapped(source, str(actor), reason="not_an_object")
            continue
        app_id = entry.get("app_id")
        if app_id not in (None, ""):
            plan.set_config(
                ("integrations", "qq", "app_ids", str(actor)),
                str(app_id),
                source,
            )
            plan.set_config(("integrations", "qq", "enabled"), True, source)
        secret = entry.get("secret")
        if secret not in (None, ""):
            # Legacy credentials are evidence that QQ was configured/used.
            plan.set_config(("integrations", "qq", "enabled"), True, source)
            # One stable dotted secret per actor keeps both bots lossless.
            plan.set_secret(
                f"integrations.qq.app_ids.{actor}.app_secret",
                secret,
                f"{source}:{actor}",
            )
        for key in entry:
            if key not in ("app_id", "secret"):
                plan.add_unmapped(source, f"{actor}.{key}")


# ── OpenClaw directory (probe only, never copy tokens) ───────────────────────
def _import_openclaw(
    plan: _Plan,
    *,
    environ: Mapping[str, str] | None,
    openclaw_home: str | Path | None,
) -> None:
    if openclaw_home is not None:
        home = Path(openclaw_home).expanduser()
    else:
        env_home = (environ if environ is not None else os.environ).get(
            "OPENCLAW_HOME", ""
        ).strip()
        home = (
            Path(env_home).expanduser()
            if env_home
            else Path.home() / ".openclaw"
        )
    if not home.is_dir():
        return

    plan.add_source(OPENCLAW_SOURCE)
    plan.set_config(
        ("integrations", "wechat", "openclaw_home"), str(home), OPENCLAW_SOURCE
    )

    accounts_dir = home / "openclaw-weixin" / "accounts"
    if not accounts_dir.is_dir():
        return
    account_ids: list[str] = []
    for account_path in sorted(accounts_dir.glob("*.json")):
        name = account_path.name
        if (
            name == "accounts.json"
            or name.endswith(".context-tokens.json")
            or name.endswith(".sync.json")
        ):
            continue
        data = _read_json(account_path)
        if data is _MISSING or not isinstance(data, dict):
            continue
        account_id = str(data.get("accountId") or account_path.stem).strip()
        token = str(data.get("token") or data.get("botToken") or "").strip()
        if account_id and token and account_id not in account_ids:
            account_ids.append(account_id)
    if account_ids:
        plan.set_config(
            ("integrations", "wechat", "openclaw_account_ids"),
            account_ids,
            OPENCLAW_SOURCE,
        )


# ── fund + taobao integration knobs ──────────────────────────────────────────
def _import_fund(root: Path, plan: _Plan) -> None:
    path = root / FUND_FILENAME
    if not path.exists():
        return
    data = _read_json(path)
    plan.add_source(FUND_FILENAME)
    if data is _MISSING or not isinstance(data, dict):
        plan.add_unmapped(FUND_FILENAME, "<root>", reason="unreadable")
        return
    for key in _FUND_KEYS:
        if key in data:
            plan.set_config(("integrations", "fund", key), data[key], FUND_FILENAME)
    for key in data:
        if key not in _FUND_KEYS:
            plan.add_unmapped(FUND_FILENAME, key)


def _import_taobao(root: Path, plan: _Plan) -> None:
    path = root / TAOBAO_FILENAME
    if not path.exists():
        return
    plan.add_source(TAOBAO_FILENAME)
    try:
        uri = path.resolve().as_uri() + "?mode=ro"
        connection = sqlite3.connect(uri, uri=True)
        try:
            row = connection.execute(
                "SELECT value FROM settings WHERE id = 1"
            ).fetchone()
        finally:
            connection.close()
    except sqlite3.Error:
        plan.add_unmapped(TAOBAO_FILENAME, "settings", reason="unreadable")
        return
    if not row:
        return
    try:
        settings = json.loads(row[0])
    except (TypeError, ValueError):
        plan.add_unmapped(TAOBAO_FILENAME, "settings", reason="unreadable")
        return
    if not isinstance(settings, dict):
        plan.add_unmapped(TAOBAO_FILENAME, "settings", reason="not_an_object")
        return

    for legacy_key, target_key in _TAOBAO_KEYS.items():
        if legacy_key not in settings:
            continue
        value = settings[legacy_key]
        if target_key == "enabled":
            value = _as_bool(value)
        plan.set_config(("integrations", "taobao", target_key), value, TAOBAO_FILENAME)
    for key in settings:
        if key not in _TAOBAO_KEYS:
            plan.add_unmapped(TAOBAO_FILENAME, key)


# ── Public API ───────────────────────────────────────────────────────────────
def build_plan(
    data_dir: str | Path,
    *,
    environ: Mapping[str, str] | None = None,
    openclaw_home: str | Path | None = None,
) -> dict[str, Any]:
    """Read the legacy files under ``data_dir`` and return an import plan.

    Nothing is created or modified, so this is the safe dry-run entry point.
    """
    root = Path(data_dir)
    plan = _Plan()
    _import_settings(root, plan)
    _import_location(root, plan)
    _import_xhs(root, plan)
    _import_home_assistant(root, plan)
    _import_mcp(root, plan)
    _import_qq(root, plan)
    _import_openclaw(plan, environ=environ, openclaw_home=openclaw_home)
    _import_fund(root, plan)
    _import_taobao(root, plan)
    return plan.to_dict()


def _backup_path(path: Path, timestamp: str) -> Path:
    candidate = path.with_name(f"{path.name}.bak-{timestamp}")
    suffix = 2
    while candidate.exists():
        candidate = path.with_name(f"{path.name}.bak-{timestamp}-{suffix}")
        suffix += 1
    return candidate


def apply_plan(
    plan: Mapping[str, Any],
    data_dir: str | Path,
    *,
    force: bool = False,
    timestamp: str | None = None,
) -> dict[str, Any]:
    """Write the plan through the store, refusing to clobber without ``force``.

    With ``force`` the existing target files are copied to timestamped
    ``*.bak-<timestamp>`` files before the atomic replacement. Sources are
    never touched.
    """
    root = Path(data_dir)
    config_path = root / config_store.CONFIG_FILENAME
    secrets_path = root / config_store.SECRETS_FILENAME
    existing = [path for path in (config_path, secrets_path) if path.exists()]
    if existing and not force:
        names = ", ".join(path.name for path in existing)
        raise ImportTargetExistsError(
            f"目标文件已存在（{names}）。使用 --force 先备份再覆盖。"
        )

    backups: list[str] = []
    if existing:
        stamp = timestamp or datetime.now().strftime("%Y%m%d-%H%M%S-%f")
        for path in existing:
            backup = _backup_path(path, stamp)
            shutil.copy2(path, backup)
            backups.append(str(backup))

    config_store.write_state(
        root,
        plan.get("config", {}),
        plan.get("secrets", {}),
        environ={},
    )
    return {
        "config": str(config_path),
        "secrets": str(secrets_path),
        "backups": backups,
    }


def summarize_plan(
    plan: Mapping[str, Any],
    *,
    applied: bool = False,
    result: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Build a machine-readable summary that never contains secret values."""
    summary: dict[str, Any] = {
        "applied": applied,
        "sources": list(plan.get("sources", [])),
        "config": plan.get("config", {}),
        "secret_names": sorted(plan.get("secrets", {})),
        "unmapped": list(plan.get("unmapped", [])),
        "conflicts": list(plan.get("conflicts", [])),
    }
    if result is not None:
        summary.update(
            {
                "config_path": result.get("config", ""),
                "secrets_path": result.get("secrets", ""),
                "backups": list(result.get("backups", [])),
            }
        )
    return summary


def format_summary(summary: Mapping[str, Any]) -> str:
    """Render a human-readable summary (secret names only, never values)."""
    lines: list[str] = []
    sources = summary.get("sources", [])
    lines.append("旧配置来源: " + (", ".join(sources) if sources else "（无）"))
    lines.append("配置覆盖项: " + json.dumps(summary.get("config", {}), ensure_ascii=False))
    secret_names = summary.get("secret_names", [])
    lines.append("密钥（仅名称）: " + (", ".join(secret_names) if secret_names else "（无）"))
    for item in summary.get("unmapped", []):
        reason = f" [{item['reason']}]" if item.get("reason") else ""
        lines.append(f"未映射: {item['source']}:{item['key']}{reason}")
    for item in summary.get("conflicts", []):
        lines.append(
            f"冲突: {item['target']} <- " + ", ".join(item.get("sources", []))
        )
    if summary.get("applied"):
        lines.append(f"已写入: {summary.get('config_path')}, {summary.get('secrets_path')}")
        for backup in summary.get("backups", []):
            lines.append(f"备份: {backup}")
    else:
        lines.append("dry-run：未写入任何文件。加 --apply 才会写入。")
    return "\n".join(lines)
