"""Attachment HTTP boundary for private-chat routes.

The send/regenerate request models keep ``attachments`` as an untyped list, so
the only responsibility here is normalizing that request field before it
reaches ``services.chat_attachments``.  Decoding, voice handling, image paths
and link previews are service concerns.
"""

from __future__ import annotations

from services.chat_attachments import parse_request_attachments  # noqa: F401 - facade
