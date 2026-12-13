"""HTTP-boundary parsing for private-chat attachment fields.

The external contract accepts both URL strings and attachment objects, so this
module only normalizes the request field to a plain list.  Attachment
de-duplication, decoding, voice handling and link previews belong to
``services.chat_attachments``.
"""

from __future__ import annotations

from typing import Any


def parse_request_attachments(value: Any) -> list:
    """Return the request's ``attachments`` field as a plain list.

    Entries are deliberately left untouched: the external contract accepts
    both URL strings and attachment objects, and de-duplication is owned by
    the attachment service.
    """
    return list(value) if isinstance(value, list) else []
