"""Package-level characterization tests for the xhs package (#67).

These lock the public surface that the settings page, chat routes and the
package root rely on, and pin the end of the migration: the ``xhs_lite``
compatibility shim is gone, so every caller imports ``xhs``. They intentionally
call package-level public names (no private submodule layout) wherever the
behaviour is observable at that seam.
"""

from __future__ import annotations

import asyncio
import importlib
import json

import pytest


_PACKAGE_NAMES = (
    "load_config",
    "save_config",
    "public_config",
    "is_ready_for_auto",
    "check_login",
    "has_xhs_auth",
    "extract_note_id_from_url",
    "is_xhs_url",
    "extract_xhs_urls",
    "strip_xhs_share_text",
    "build_xhs_note_card",
    "resolve_xhs_share_card",
    "build_xhs_share_attachments",
    "list_followings",
    "check_mentions",
    "run_actor_mention_reply",
    "load_mentions_state",
    "save_mentions_state",
    "mark_mention_handled",
    "filter_mentions",
    "MENTIONS_STATE_PATH",
    "run_actor_roam",
    "_ask_actor_roam_plan",
    "_ask_actor_decision",
    "_run_target_profile_roam",
    "_run_free_search_roam",
    "post_comment",
    "reply_comment",
    "record_comment_write",
    "append_log",
    "read_logs",
    "LOG_PATH",
    "NOTE_CACHE_PATH",
    "_download_xhs_images_as_attachments",
)


def test_compatibility_shim_is_gone_and_package_exposes_migrated_names():
    import xhs

    with pytest.raises(ModuleNotFoundError):
        importlib.import_module("xhs_lite")

    for name in _PACKAGE_NAMES:
        assert hasattr(xhs, name), name


def test_package_config_round_trip_public_mask_and_readiness(isolated_data_dir):
    import xhs

    xhs.save_config(
        {
            "enabled": True,
            "auto_enabled": True,
            "cookie": "a1=secret_cookie",
            "target_xsec_token": "XSEC-SECRET-0123456789",
        }
    )

    loaded = xhs.load_config()
    assert loaded["enabled"] is True
    assert loaded["auto_enabled"] is True
    assert loaded["cookie"] == "a1=secret_cookie"
    assert xhs.has_xhs_auth(loaded) is True
    assert xhs.is_ready_for_auto("aion") is True

    public = xhs.public_config()
    serialized = json.dumps(public, ensure_ascii=False)
    assert "cookie" not in public
    assert "target_xsec_token" not in public
    assert public["cookie_configured"] is True
    assert public["target_xsec_token_configured"] is True
    assert "a1=secret_cookie" not in serialized
    assert "XSEC-SECRET-0123456789" not in serialized
    assert public["target_xsec_token_masked"] == "XSEC" + "*" * 14 + "6789"


def test_package_pure_parsing_and_share_card_contract():
    import xhs

    url = (
        "https://www.xiaohongshu.com/explore/6b8888880000000000000001"
        "?xsec_token=tok_share&xsec_source=app_share"
    )
    assert xhs.is_xhs_url(url) is True
    assert xhs.extract_note_id_from_url(url) == "6b8888880000000000000001"
    assert xhs.extract_note_id_from_url("https://xhslink.com/o/abc123") == ""

    share_text = (
        "小狗日记 http://xhslink.com/o/abc123 "
        "复制后打开【小红书】查看笔记！"
    )
    assert xhs.extract_xhs_urls(share_text, limit=1) == [
        "http://xhslink.com/o/abc123"
    ]

    card = xhs.build_xhs_note_card(
        note_id="6b8888880000000000000001",
        url=url,
        source_url="http://xhslink.com/o/abc123",
        title="小狗日记",
        author="养狗人",
        desc="小狗今天晒太阳了",
        shared_by="user",
        fetched=True,
    )
    assert card["type"] == "xhs_note_card"
    assert card["note_id"] == "6b8888880000000000000001"
    assert card["title"] == "小狗日记"
    assert xhs.strip_xhs_share_text(
        "老公快看这个 http://xhslink.com/o/abc123", [card]
    ) == "老公快看这个"


def test_package_login_without_cookie_keeps_its_reason(isolated_data_dir):
    import xhs

    with pytest.raises(RuntimeError, match="未配置小红书 cookie"):
        asyncio.run(xhs.check_login())


def test_run_once_route_keeps_manual_roam_contract(app_client, monkeypatch):
    """HTTP seam: /api/xhs-lite/run-once still triggers a manual roam entry."""
    import xhs.roam as xhs_roam

    seen = {}

    async def fake_roam(actor, *, manual=False, mode="auto", deliver_outputs=False):
        seen.update(
            actor=actor, manual=manual, mode=mode, deliver_outputs=deliver_outputs,
        )
        return {"mode": "free_search", "status": "browsed", "wrote": False}

    # Patch the defining submodule, not the package-root re-export.
    monkeypatch.setattr(xhs_roam, "run_actor_roam", fake_roam)

    resp = app_client.post(
        "/api/xhs-lite/run-once", json={"actor": "connor", "mode": "free"},
    )

    assert resp.status_code == 200
    assert resp.json() == {
        "ok": True,
        "result": {"mode": "free_search", "status": "browsed", "wrote": False},
    }
    assert seen == {
        "actor": "connor", "manual": True, "mode": "free", "deliver_outputs": True,
    }
