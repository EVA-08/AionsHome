"""Device-context injection for chat requests.

Kept separate so the insertion position and acknowledgement text stay a single
business rule shared by every entry point.
"""

from __future__ import annotations


def with_current_device_context(
    messages: list,
    *,
    insert_at: int | None = None,
    add_acknowledgement: bool = False,
) -> list:
    prepared = [dict(message) for message in messages]
    if any(
        "【设备当前状态】" in str(message.get("content") or "")
        for message in prepared
    ):
        return prepared
    try:
        from activity import get_device_context_for_prompt
        device_context = get_device_context_for_prompt()
    except Exception:
        device_context = ""
    if not device_context:
        return prepared

    if insert_at is not None:
        index = max(0, min(len(prepared), int(insert_at)))
        prepared.insert(index, {"role": "user", "content": device_context})
        if add_acknowledgement:
            prepared.insert(index + 1, {
                "role": "assistant",
                "content": "收到，我会结合当前设备状态判断。",
            })
        return prepared

    for index in range(len(prepared) - 1, -1, -1):
        if prepared[index].get("role") in ("user", "cam_user", "cam_trigger"):
            content = str(prepared[index].get("content") or "").rstrip()
            prepared[index]["content"] = f"{content}\n\n{device_context}".strip()
            return prepared
    prepared.append({"role": "user", "content": device_context})
    return prepared
