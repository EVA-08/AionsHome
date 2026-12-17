"""Pure music command pattern shared by the core and music modules (#102).

``schedule``, ``services.chat_commands``, ``routes.music`` and
``context_builder`` all strip the same ``[MUSIC:...]`` tag.  Keeping the
expression in this dependency-free module means they share one definition
without importing the optional music routes (and therefore ``pyncm``).
"""

import re

MUSIC_CMD_PATTERN = re.compile(r"\[MUSIC:(.+?)\]")


def music_event_data(
    *,
    msg_id: str,
    cards: list[dict],
    desktop_handled: bool,
    source: str = "",
) -> dict:
    """Build the shared music-card event payload with autoplay fallback."""
    data = {
        "type": "music",
        "msg_id": msg_id,
        "cards": cards,
        "autoplay": not desktop_handled,
        "desktop_handled": desktop_handled,
    }
    if source:
        data["source"] = source
    return data
