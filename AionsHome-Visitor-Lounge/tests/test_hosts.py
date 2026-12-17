from datetime import datetime, timezone
from pathlib import Path

from cryptography.fernet import Fernet
import pytest

from visitor_lounge.hosts import (
    AIONS_AVATAR,
    CONNORS_AVATAR,
    InvalidHost,
    configured_hosts,
    host_profile,
    normalize_host_id,
)
from visitor_lounge.settings import Settings


NOW = datetime(2026, 8, 6, 10, 0, tzinfo=timezone.utc)


def _settings(tmp_path: Path, **overrides) -> Settings:
    (tmp_path / "config").mkdir(parents=True, exist_ok=True)
    (tmp_path / "config" / "persona.md").write_text("友好。", encoding="utf-8")
    values = dict(
        root=tmp_path,
        database_path=tmp_path / "lounge.sqlite3",
        visitor_host="127.0.0.1",
        visitor_port=8001,
        admin_host="127.0.0.1",
        admin_port=8002,
        max_generations=1,
        max_generations_hard_limit=2,
        max_waiting=3,
        queue_timeout_seconds=120,
        generation_timeout_seconds=120,
        key_pepper=b"pepper",
        master_key=Fernet.generate_key(),
        session_secret=b"secret",
        codex_workdir=tmp_path / "workdir",
        host_display_name="Connor",
        standby_display_name="Aion",
    )
    values.update(overrides)
    return Settings(**values)


def test_configured_hosts_include_aion_only_when_enabled(tmp_path):
    enabled = configured_hosts(_settings(tmp_path))
    assert [(host.id, host.display_name, host.avatar) for host in enabled] == [
        ("connor", "Connor", CONNORS_AVATAR),
        ("aion", "Aion", AIONS_AVATAR),
    ]

    disabled = configured_hosts(_settings(tmp_path, aion_chat_enabled=False))
    assert [(host.id, host.display_name) for host in disabled] == [("connor", "Connor")]


def test_host_profile_maps_legacy_missing_or_unknown_host_to_connor(tmp_path):
    settings = _settings(tmp_path)
    assert host_profile(None, settings).id == "connor"
    assert host_profile("connor", settings).id == "connor"
    assert host_profile("aion", settings).display_name == "Aion"
    assert host_profile("unknown", settings).id == "connor"


def test_normalize_host_id_accepts_ids_and_display_names(tmp_path):
    settings = _settings(tmp_path)
    assert normalize_host_id(None, settings) == "connor"
    assert normalize_host_id("  ", settings) == "connor"
    assert normalize_host_id(" CONNOR ", settings) == "connor"
    assert normalize_host_id("aion", settings) == "aion"
    assert normalize_host_id("  AION  ", settings) == "aion"
    assert normalize_host_id("connor", settings, default="connor") == "connor"
    assert normalize_host_id("Connor", settings) == "connor"


def test_normalize_host_id_rejects_disabled_unknown_and_non_text(tmp_path):
    settings = _settings(tmp_path)
    with pytest.raises(InvalidHost, match="host must be text"):
        normalize_host_id(123, settings)  # type: ignore[arg-type]
    with pytest.raises(InvalidHost, match="unknown host: nobody"):
        normalize_host_id(" nobody ", settings)
    with pytest.raises(InvalidHost, match="selected host is currently disabled"):
        normalize_host_id("aion", _settings(tmp_path, aion_chat_enabled=False))


def test_build_visitor_wires_aion_bridge_adapter_only_when_enabled(tmp_path):
    from visitor_lounge.container import Container

    enabled = Container.build_visitor(_settings(tmp_path))
    assert enabled.aion_adapter is not None
    assert enabled.aion_adapter._actor_id == "aion"

    disabled = Container.build_visitor(
        _settings(tmp_path, aion_chat_enabled=False)
    )
    assert disabled.aion_adapter is None
