"""HTTP characterization for the chatroom Connor status endpoint.

The Connor status route is part of the chatroom package split; these tests pin
the observable HTTP contract so the move into ``routes.chatroom.connor`` keeps
the same status code and response shape behind ``_protect_peer_history``.
"""

from unittest.mock import AsyncMock, patch


def _get_connor_status(app_client, *, online: bool):
    with patch(
        "services.chatroom_connor.check_connor_online",
        new=AsyncMock(return_value=online),
    ):
        return app_client.get("/api/chatroom/connor-status")


def test_connor_status_returns_online_state(app_client):
    response = _get_connor_status(app_client, online=True)

    assert response.status_code == 200
    assert response.json() == {"online": True}


def test_connor_status_returns_offline_state(app_client):
    response = _get_connor_status(app_client, online=False)

    assert response.status_code == 200
    assert response.json() == {"online": False}
