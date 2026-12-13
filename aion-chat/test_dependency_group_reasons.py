"""Integration and provider readiness reuse the dependency-group text (#93).

Both registries must derive a missing optional group's Chinese reason from the
same table used by ``GET /api/settings``. Everything runs through the existing
injection seams: ``integration_statuses(find_spec=...)`` and
``build_registry(probes={"find_spec": ...})``.
"""

from __future__ import annotations

import pytest

pytestmark = pytest.mark.unit

MCP_GROUP_REASON = "缺少依赖组：MCP（mcp）"


def _integration_statuses(tmp_path, config, *, find_spec, secrets=None, which=None):
    import integration_registry

    return integration_registry.integration_statuses(
        config_snapshot=config,
        get_secret=lambda name: (secrets or {}).get(name, ""),
        data_root=tmp_path / "data",
        source_dir=tmp_path / "aion-chat",
        home_dir=tmp_path / "home",
        find_spec=find_spec,
        which=which or (lambda _name: "/usr/bin/node"),
    )


def _default_config() -> dict:
    import config_store

    return config_store.ConfigFileModel(schema_version=1).model_dump()


def test_missing_mcp_marks_every_mcp_backed_integration_not_ready(tmp_path):
    config = _default_config()
    for integration_id in ("ai_town_mcp", "lounge_mcp", "luckin", "taobao"):
        config["integrations"][integration_id]["enabled"] = True

    statuses = _integration_statuses(
        tmp_path,
        config,
        find_spec=lambda name: None if name == "mcp" else object(),
    )

    for integration_id in ("ai_town_mcp", "lounge_mcp", "luckin", "taobao"):
        status = statuses[integration_id]
        assert status["enabled"] is True
        assert status["ready"] is False
        assert status["reason"] == MCP_GROUP_REASON, integration_id


def test_non_mcp_integrations_keep_their_own_reason_when_mcp_is_missing(tmp_path):
    config = _default_config()
    config["integrations"]["location"]["enabled"] = True

    statuses = _integration_statuses(
        tmp_path,
        config,
        find_spec=lambda name: None if name == "mcp" else object(),
    )

    assert statuses["location"]["reason"] == "缺少高德 API Key"


def test_missing_finance_group_reuses_the_group_reason(tmp_path):
    config = _default_config()
    config["integrations"]["fund"]["enabled"] = True

    statuses = _integration_statuses(
        tmp_path,
        config,
        find_spec=lambda name: None if name == "akshare" else object(),
    )

    assert statuses["fund"]["reason"] == "缺少依赖组：基金（akshare）"


def _vertex_registry(find_spec):
    from providers import build_registry

    return build_registry({}, lambda _name: "", probes={"find_spec": find_spec})


def test_missing_google_auth_marks_vertex_not_ready_with_group_reason():
    registry = _vertex_registry(
        lambda name: None if name == "google.auth" else object()
    )

    vertex = {status.provider: status for status in registry.statuses()}["vertex"]
    assert vertex.ready is False
    assert vertex.reason == "缺少依赖组：Google 登录（google.auth）"


def test_missing_edge_tts_reuses_the_voice_group_reason():
    registry = _vertex_registry(
        lambda name: None if name == "edge_tts" else object()
    )

    statuses = {status.provider: status for status in registry.statuses()}
    assert statuses["edge"].ready is False
    assert statuses["edge"].reason == "缺少依赖组：语音（edge_tts）"
    # Other providers are unaffected by the voice group being incomplete.
    assert statuses["gemini"].reason == "缺少 Gemini 密钥"
