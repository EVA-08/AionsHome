"""Configured live-chat host profiles and validation helpers."""

from __future__ import annotations

from dataclasses import dataclass

from visitor_lounge.models import HostId
from visitor_lounge.settings import Settings


CONNORS_AVATAR = "/static/avatars/host.jpg"
AIONS_AVATAR = "/static/avatars/standby.png"


class InvalidHost(ValueError):
    """Raised when a visitor requests an unknown or disabled lounge host."""


@dataclass(frozen=True)
class HostProfile:
    id: HostId
    display_name: str
    avatar: str


def _profile(host_id: HostId, display_name: str) -> HostProfile:
    avatar = AIONS_AVATAR if host_id == "aion" else CONNORS_AVATAR
    return HostProfile(id=host_id, display_name=display_name, avatar=avatar)


def host_payload(host: HostProfile) -> dict[str, object]:
    """Host choice payload used by the visitor UI and API."""
    return {
        "id": host.id,
        "name": host.display_name,
        "avatar": host.avatar,
        "available": True,
    }


def host_reference_payload(host: HostProfile) -> dict[str, object]:
    """Compact id/name host reference used by MCP responses."""
    return {"id": host.id, "name": host.display_name}


def configured_hosts(settings: Settings) -> tuple[HostProfile, ...]:
    """Return available live-chat hosts in display order."""
    connor = _profile("connor", settings.host_display_name)
    if not settings.aion_chat_enabled:
        return (connor,)
    aion = _profile("aion", settings.standby_display_name)
    return (connor, aion)


def host_profile(host_id: str | None, settings: Settings) -> HostProfile:
    """Resolve a persisted host ID into its display profile."""
    if host_id == "aion":
        return _profile("aion", settings.standby_display_name)
    return _profile("connor", settings.host_display_name)


def normalize_host_id(
    raw: str | None,
    settings: Settings,
    *,
    default: HostId = "connor",
) -> HostId:
    """Normalize an optional host ID or display name against active settings."""
    if raw is None:
        return default
    if not isinstance(raw, str):
        raise InvalidHost("host must be text")
    cleaned = raw.strip()
    if not cleaned:
        return default
    lowered = cleaned.casefold()
    if lowered == "connor" or lowered == settings.host_display_name.strip().casefold():
        return "connor"
    if lowered == "aion" or lowered == settings.standby_display_name.strip().casefold():
        if not settings.aion_chat_enabled:
            raise InvalidHost("selected host is currently disabled")
        return "aion"
    raise InvalidHost(f"unknown host: {cleaned[:40]}")
