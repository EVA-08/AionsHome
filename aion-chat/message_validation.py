"""Request validation shared by private-chat and chatroom message endpoints.

Only the request checks live here. Each router keeps its own table names,
database writes and broadcast events, so merging the validation cannot change
sync behaviour. Status codes and error text are part of the public contract
(ticket #29) and must stay byte-identical to the per-router copies this module
replaces.
"""

from fastapi import HTTPException


def require_non_empty_content(content: str) -> None:
    if not (content or "").strip():
        raise HTTPException(status_code=400, detail="内容不能为空")


def require_message(row, *, detail: str) -> None:
    if not row:
        raise HTTPException(status_code=404, detail=detail)


def require_actor(row, *, field: str, allowed, detail: str, normalize=None):
    """Require ``row[field]`` to be one of ``allowed`` and return the actor.

    ``normalize`` lets a caller keep a scope-specific comparison rule (the
    chatroom stamp path trims and lowercases the sender) without duplicating
    the error handling. The normalized value is returned so later logic uses
    exactly the value that was validated.
    """
    actor = row[field]
    if normalize is not None:
        actor = normalize(actor)
    if actor not in allowed:
        raise HTTPException(status_code=400, detail=detail)
    return actor


def normalize_feedback(rating: str, reason: str) -> tuple[str, str]:
    clean_rating = (rating or "").strip().lower()
    clean_reason = (reason or "").strip()
    if clean_rating not in ("like", "dislike"):
        raise HTTPException(status_code=400, detail="rating must be like or dislike")
    if not clean_reason:
        raise HTTPException(status_code=400, detail="reason is required")
    return clean_rating, clean_reason
