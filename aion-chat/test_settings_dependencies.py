"""GET /api/settings exposes dependency-group readiness (#93).

The payload shape is asserted at the HTTP boundary. Installed/missing specific
values are covered hermetically in ``test_dependency_groups.py`` with an
injected ``find_spec``; this test only fixes the response contract so it stays
valid on any installation.
"""

from __future__ import annotations

import json

import pytest

pytestmark = pytest.mark.unit

EXPECTED_GROUP_IDS = (
    "core",
    "voice",
    "camera",
    "reading",
    "music",
    "finance",
    "mcp",
    "google",
)


def test_get_settings_reports_every_dependency_group(app_client):
    response = app_client.get("/api/settings")
    assert response.status_code == 200
    body = response.json()

    dependencies = body["dependencies"]
    assert tuple(dependencies) == EXPECTED_GROUP_IDS

    for group_id, status in dependencies.items():
        assert set(status) == {
            "display_name",
            "installed",
            "missing_modules",
            "requirement_file",
            "install",
            "reason",
        }, group_id
        assert isinstance(status["display_name"], str) and status["display_name"]
        assert isinstance(status["installed"], bool)
        assert isinstance(status["missing_modules"], list)
        assert all(isinstance(item, str) for item in status["missing_modules"])
        assert status["requirement_file"] == (
            "requirements.txt"
            if group_id == "core"
            else f"requirements-optional/{group_id}.txt"
        )
        assert status["install"] == (
            "python -m pip install -r aion-chat/" + status["requirement_file"]
        )
        assert isinstance(status["reason"], str)

        if status["installed"]:
            assert status["missing_modules"] == []
            assert status["reason"] == ""
        else:
            assert status["missing_modules"]
            assert status["display_name"] in status["reason"]
            for module in status["missing_modules"]:
                assert module in status["reason"]

    # The status block never leaks a local absolute path.
    text = json.dumps(dependencies, ensure_ascii=False)
    assert ":/" not in text
    assert ":\\" not in text
