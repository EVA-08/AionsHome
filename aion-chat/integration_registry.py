"""Pure-local readiness registry for the optional integrations (#40).

Every entry declares its enable switch, required secrets/config, optional
local dependencies (file / directory / binary) and the Chinese reason shown
when a requirement is missing. Python modules come from the shared dependency
table (``dependency_groups``): an incomplete optional group is reported before
the integration's own requirements. ``integration_statuses`` only
reads the effective config snapshot, the secret accessor, and filesystem /
module / PATH metadata: no sockets, no subprocesses, no optional imports.

``ready`` means the switch is on *and* every declared requirement is present.
The reason is the first missing requirement in declaration order; a disabled
integration always reports exactly ``未开启``.
"""

from __future__ import annotations

import importlib.util
import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping

import dependency_groups


__all__ = [
    "INTEGRATION_DISPLAY_NAMES",
    "INTEGRATION_IDS",
    "integration_statuses",
]


@dataclass(frozen=True)
class _Context:
    config: Mapping[str, Any]
    get_secret: Callable[[str], str]
    data_root: Path
    source_dir: Path
    home_dir: Path
    find_spec: Callable[[str], Any]
    which: Callable[[str], Any]


@dataclass(frozen=True)
class Requirement:
    """One cheap local condition plus its displayable Chinese reason."""

    check: Callable[[_Context], bool]
    reason: Callable[[], str]
    applies: Callable[[_Context], bool] | None = None


@dataclass(frozen=True)
class IntegrationSpec:
    integration_id: str
    display_name: str
    enabled_path: tuple[str, ...]
    requirements: tuple[Requirement, ...] = ()


# ── Small readers ────────────────────────────────────────────────────────────
def _get(config: Mapping[str, Any], path: tuple[str, ...]) -> Any:
    cursor: Any = config
    for key in path:
        if not isinstance(cursor, Mapping) or key not in cursor:
            return None
        cursor = cursor[key]
    return cursor


def _text(value: Any) -> str:
    return "" if value is None else str(value).strip()


def _has_value(value: Any) -> bool:
    if isinstance(value, str):
        return bool(value.strip())
    return bool(value)


def _bool_at(config: Mapping[str, Any], path: tuple[str, ...]) -> bool:
    return bool(_get(config, path))


def _require_config(
    path: tuple[str, ...],
    label: str,
    *,
    when: Callable[[_Context], bool] | None = None,
) -> Requirement:
    return Requirement(
        check=lambda ctx: _has_value(_get(ctx.config, path)),
        reason=lambda: f"缺少配置：{label}",
        applies=when,
    )


def _require_secret(*names: str, label: str) -> Requirement:
    """Satisfied by any of ``names``; the reason names the human label only."""

    return Requirement(
        check=lambda ctx: any(bool(ctx.get_secret(name)) for name in names),
        reason=lambda: f"缺少{label}",
    )


def _require_binary(
    binary: str, *, when: Callable[[_Context], bool] | None = None
) -> Requirement:
    return Requirement(
        check=lambda ctx: bool(ctx.which(binary)),
        reason=lambda: f"未找到本地命令：{binary}",
        applies=when,
    )


def _require_path(
    path_fn: Callable[[_Context], Path],
    label: str,
    *,
    directory: bool = False,
    when: Callable[[_Context], bool] | None = None,
) -> Requirement:
    def present(ctx: _Context) -> bool:
        try:
            path = path_fn(ctx)
        except OSError:
            return False
        return path.is_dir() if directory else path.is_file()

    missing = "未找到目录" if directory else "未找到文件"
    return Requirement(
        check=present,
        reason=lambda: f"{missing}：{label}",
        applies=when,
    )


# ── Path helpers ─────────────────────────────────────────────────────────────
def _codex_home(ctx: _Context) -> Path:
    configured = _text(_get(ctx.config, ("integrations", "codex", "home")))
    return Path(configured).expanduser() if configured else ctx.home_dir / ".codex"


def _openclaw_home(ctx: _Context) -> Path:
    configured = _text(_get(ctx.config, ("integrations", "wechat", "openclaw_home")))
    return (
        Path(configured).expanduser()
        if configured
        else ctx.home_dir / ".openclaw"
    )


def _lounge_database(ctx: _Context) -> Path:
    return (
        ctx.source_dir.parent
        / "AionsHome-Visitor-Lounge"
        / "data"
        / "visitor-lounge.sqlite3"
    )


def _taobao_native(ctx: _Context) -> bool:
    transport = _text(_get(ctx.config, ("integrations", "taobao", "transport")))
    return (transport or "native_bridge") == "native_bridge"


def _taobao_http(ctx: _Context) -> bool:
    transport = _text(_get(ctx.config, ("integrations", "taobao", "transport")))
    return transport == "http"


def _taobao_cli(ctx: _Context) -> Mapping[str, Any]:
    cli = _get(ctx.config, ("integrations", "taobao", "cli"))
    return cli if isinstance(cli, Mapping) else {}


def _taobao_node_configured(ctx: _Context) -> bool:
    return _has_value(_taobao_cli(ctx).get("node"))


def _taobao_node_file(ctx: _Context) -> bool:
    return Path(_text(_taobao_cli(ctx).get("node"))).expanduser().is_file()


def _taobao_cli_script_configured(ctx: _Context) -> bool:
    return _has_value(_taobao_cli(ctx).get("script"))


def _taobao_cli_script(ctx: _Context) -> Path:
    return Path(_text(_taobao_cli(ctx).get("script"))).expanduser()


# ── Registry ─────────────────────────────────────────────────────────────────
_SPECS: tuple[IntegrationSpec, ...] = (
    IntegrationSpec(
        "dashscope_asr",
        "DashScope 语音转写",
        ("integrations", "dashscope_asr", "enabled"),
        (_require_secret("asr_api_key", label="语音转文字 API Key"),),
    ),
    IntegrationSpec(
        "minimax_tts",
        "MiniMax 克隆语音",
        ("integrations", "minimax_tts", "enabled"),
        (_require_secret("minimax_tts_key", label="MiniMax API Key"),),
    ),
    IntegrationSpec(
        "elevenlabs",
        "ElevenLabs 语音",
        ("integrations", "elevenlabs", "enabled"),
        (_require_secret("elevenlabs_tts_key", label="ElevenLabs API Key"),),
    ),
    IntegrationSpec(
        "expressive_voice",
        "ElevenLabs 主动语音",
        ("integrations", "elevenlabs", "expressive_voice_enabled"),
        (_require_secret("elevenlabs_tts_key", label="ElevenLabs API Key"),),
    ),
    IntegrationSpec(
        "codex_image",
        "Codex 生图",
        ("integrations", "codex_image", "enabled"),
        (
            _require_binary("node"),
            _require_path(_codex_home, "Codex 登录目录", directory=True),
        ),
    ),
    IntegrationSpec(
        "flowwall_image",
        "FlowWall 生图",
        ("integrations", "flowwall_image", "enabled"),
        (
            _require_binary("node"),
            _require_path(_codex_home, "Codex 登录目录", directory=True),
        ),
    ),
    IntegrationSpec(
        "lyria_song",
        "Lyria 写歌",
        ("integrations", "lyria_song", "enabled"),
        (_require_secret("gemini_key", label="Gemini API Key"),),
    ),
    IntegrationSpec(
        "tavily",
        "Tavily 联网搜索",
        ("integrations", "tavily", "enabled"),
        (_require_secret("tavily_api_key", label="Tavily API Key"),),
    ),
    IntegrationSpec(
        "location",
        "高德位置服务",
        ("integrations", "location", "enabled"),
        (
            _require_secret(
                "integrations.location.amap_key", label="高德 API Key"
            ),
        ),
    ),
    IntegrationSpec(
        "fund",
        "基金行情",
        ("integrations", "fund", "enabled"),
        # ``akshare`` / ``chinese_calendar`` are owned by the finance
        # dependency group; its reason is reported first.
    ),
    IntegrationSpec(
        "netease",
        "网易云音乐",
        ("integrations", "netease", "enabled"),
        # NetEase works anonymously; MUSIC_U only unlocks account features and
        # must not gate readiness (#47). ``pyncm`` is owned by the music
        # dependency group.
    ),
    IntegrationSpec(
        "xhs",
        "小红书",
        ("integrations", "xhs", "enabled"),
        (
            _require_secret("integrations.xhs.cookie", label="小红书 Cookie"),
            _require_binary("node"),
            _require_path(
                lambda ctx: ctx.source_dir / "xhs_lite_worker_runner.mjs",
                "xhs_lite_worker_runner.mjs",
            ),
        ),
    ),
    IntegrationSpec(
        "taobao",
        "淘宝",
        ("integrations", "taobao", "enabled"),
        (
            # The runtime accepts an absolute configured node path and only
            # falls back to PATH when ``cli.node`` is unset.
            Requirement(
                check=_taobao_node_file,
                reason=lambda: "未找到文件：淘宝 Node",
                applies=lambda ctx: _taobao_native(ctx)
                and _taobao_node_configured(ctx),
            ),
            Requirement(
                check=lambda ctx: bool(ctx.which("node")),
                reason=lambda: "未找到本地命令：node",
                applies=lambda ctx: _taobao_native(ctx)
                and not _taobao_node_configured(ctx),
            ),
            _require_config(
                ("integrations", "taobao", "url"),
                "淘宝 HTTP MCP 地址",
                when=_taobao_http,
            ),
            _require_path(
                _taobao_cli_script,
                "淘宝 CLI 脚本",
                when=_taobao_cli_script_configured,
            ),
        ),
    ),
    IntegrationSpec(
        "luckin",
        "瑞幸咖啡",
        ("integrations", "luckin", "enabled"),
        (_require_secret("luckin_mcp_token", label="瑞幸 MCP Token"),),
    ),
    IntegrationSpec(
        "home_assistant_control",
        "Home Assistant 控制",
        ("integrations", "home_assistant", "control_enabled"),
        (
            _require_config(
                ("integrations", "home_assistant", "url"), "Home Assistant 地址"
            ),
            _require_secret(
                "integrations.home_assistant.token", label="Home Assistant Token"
            ),
        ),
    ),
    IntegrationSpec(
        "home_assistant_events",
        "Home Assistant 事件",
        ("integrations", "home_assistant", "events_enabled"),
        (
            _require_config(
                ("integrations", "home_assistant", "url"), "Home Assistant 地址"
            ),
            _require_secret(
                "integrations.home_assistant.token", label="Home Assistant Token"
            ),
            _require_path(
                lambda ctx: ctx.data_root / "home_assistant_events.json",
                "home_assistant_events.json",
            ),
        ),
    ),
    IntegrationSpec(
        "ai_town_mcp",
        "AI 小镇 MCP",
        ("integrations", "ai_town_mcp", "enabled"),
    ),
    IntegrationSpec(
        "lounge_mcp",
        "好友会客室 MCP",
        ("integrations", "lounge_mcp", "enabled"),
        (
            _require_path(
                lambda ctx: ctx.data_root / "lounge_friends.json",
                "lounge_friends.json",
            ),
        ),
    ),
    IntegrationSpec(
        "lounge_receptions",
        "会客室 SQLite 直读",
        ("integrations", "lounge_receptions", "enabled"),
        (_require_path(_lounge_database, "visitor-lounge.sqlite3"),),
    ),
    IntegrationSpec(
        "qq",
        "QQ",
        ("integrations", "qq", "enabled"),
        (
            _require_secret(
                "integrations.qq.app_ids.aion.app_secret",
                "integrations.qq.app_ids.connor.app_secret",
                "integrations.qq.app_secret",
                label="QQ App Secret",
            ),
            _require_config(("integrations", "qq", "app_ids"), "QQ App ID"),
            _require_path(
                lambda ctx: ctx.data_root / "qq_social" / "management.key",
                "QQ 管理密钥文件",
            ),
        ),
    ),
    IntegrationSpec(
        "wechat_webhook",
        "微信 Webhook",
        ("integrations", "wechat", "webhook_enabled"),
        (
            _require_config(
                ("integrations", "wechat", "webhook_url"), "微信 Webhook 地址"
            ),
            _require_secret(
                "wechat_bridge_webhook_token",
                "integrations.wechat.webhook_token",
                label="微信 Webhook Token",
            ),
        ),
    ),
    IntegrationSpec(
        "wechat_openclaw",
        "微信 OpenClaw",
        ("integrations", "wechat", "openclaw_enabled"),
        (
            _require_config(
                ("integrations", "wechat", "openclaw_home"), "OpenClaw 目录"
            ),
            _require_path(
                _openclaw_home, "OpenClaw 目录", directory=True
            ),
        ),
    ),
    IntegrationSpec(
        "ipwho_is",
        "IP 归属地",
        ("integrations", "ipwho_is", "enabled"),
    ),
)


INTEGRATION_IDS: tuple[str, ...] = tuple(spec.integration_id for spec in _SPECS)
INTEGRATION_DISPLAY_NAMES: dict[str, str] = {
    spec.integration_id: spec.display_name for spec in _SPECS
}

# Reverse view of the dependency table: an integration backed by an optional
# group reports that group's reason before its own requirements.
_INTEGRATION_GROUPS: dict[str, dependency_groups.DependencyGroup] = {
    integration_id: group
    for group in dependency_groups.DEPENDENCY_GROUPS
    for integration_id in group.integrations
}


def _enabled(spec: IntegrationSpec, config: Mapping[str, Any]) -> bool:
    return _bool_at(config, spec.enabled_path)


def _first_missing(
    spec: IntegrationSpec, ctx: _Context
) -> str:
    for requirement in spec.requirements:
        if requirement.applies is not None and not requirement.applies(ctx):
            continue
        if not requirement.check(ctx):
            return requirement.reason()
    return ""


def integration_statuses(
    *,
    config_snapshot: Mapping[str, Any] | None = None,
    get_secret: Callable[[str], str] | None = None,
    data_root: str | Path | None = None,
    source_dir: str | Path | None = None,
    home_dir: str | Path | None = None,
    find_spec: Callable[[str], Any] | None = None,
    which: Callable[[str], Any] | None = None,
) -> dict[str, dict[str, Any]]:
    """Return ``{integration_id: {enabled, ready, reason}}`` per integration.

    ``enabled`` is read from the effective config snapshot. ``ready`` is true
    only when the switch is on and every requirement is present. The reason is
    the first missing requirement in Chinese, or exactly ``未开启`` when the
    integration is off. Secret values are never included in a reason.
    """
    if config_snapshot is None or get_secret is None or data_root is None:
        import config as config_module

        if config_snapshot is None:
            config_snapshot = config_module.config_snapshot()
        if get_secret is None:
            get_secret = config_module.get_secret
        if data_root is None:
            data_root = config_module.DATA_DIR

    context = _Context(
        config=config_snapshot,
        get_secret=get_secret,
        data_root=Path(data_root),
        source_dir=Path(source_dir) if source_dir is not None else Path(__file__).resolve().parent,
        home_dir=Path(home_dir) if home_dir is not None else Path.home(),
        find_spec=find_spec or importlib.util.find_spec,
        which=which or shutil.which,
    )

    group_missing = {
        group.group_id: dependency_groups.missing_modules(group, context.find_spec)
        for group in dependency_groups.DEPENDENCY_GROUPS
    }

    statuses: dict[str, dict[str, Any]] = {}
    for spec in _SPECS:
        enabled = _enabled(spec, context.config)
        if not enabled:
            statuses[spec.integration_id] = {
                "enabled": False,
                "ready": False,
                "reason": "未开启",
            }
            continue
        group = _INTEGRATION_GROUPS.get(spec.integration_id)
        reason = (
            dependency_groups.group_reason(group, group_missing[group.group_id])
            if group is not None
            else ""
        )
        if not reason:
            reason = _first_missing(spec, context)
        statuses[spec.integration_id] = {
            "enabled": True,
            "ready": not reason,
            "reason": reason,
        }
    return statuses
