"""Attachment HTTP boundary for private-chat routes.

The send/regenerate request models keep ``attachments`` as an untyped list, so
the only responsibility here is normalizing that request field before it
reaches ``services.chat_attachments``.  Decoding, voice handling, image paths
and link previews are service concerns.
"""

from __future__ import annotations

from typing import Any


def parse_request_attachments(value: Any) -> list:
    """Return the request's ``attachments`` field as a plain list.

    Entries are deliberately left untouched: the external contract accepts
    both URL strings and attachment objects, and de-duplication is owned by the
    attachment service.
    """
    return list(value) if isinstance(value, list) else []
