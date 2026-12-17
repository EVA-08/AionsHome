"""Default Aion reply streamer for the Visitor Lounge host bridge."""

from __future__ import annotations

from typing import AsyncIterator

from model_errors import MODEL_ERROR_PREFIXES


async def default_aion_reply_streamer(
    prompt: str, developer_instructions: str
) -> AsyncIterator[dict]:
    from autonomy import _resolve_autonomy_aion_model
    from chat_runtime import CLI_STATUS_PREFIX, StreamActivity, stream_ai

    model_key, _ = await _resolve_autonomy_aion_model(require_vision=False)
    messages: list[dict] = []
    if developer_instructions:
        messages.append({"role": "system", "content": developer_instructions})
    messages.append({"role": "user", "content": prompt})
    meta: dict = {}
    emitted_text = False
    async for chunk in stream_ai(
        messages,
        model_key,
        meta,
        include_device_context=False,
        include_thoughts=False,
    ):
        if isinstance(chunk, StreamActivity):
            continue
        if not isinstance(chunk, str):
            continue
        if chunk.startswith(CLI_STATUS_PREFIX):
            continue
        if not emitted_text and chunk.startswith(MODEL_ERROR_PREFIXES):
            yield {"kind": "error", "detail": chunk[:240]}
            return
        if chunk:
            emitted_text = True
            yield {"kind": "text", "text": chunk}
    if meta.get("provider_error") and not emitted_text:
        yield {"kind": "error", "detail": str(meta["provider_error"])[:240]}
        return
    input_tokens = int(meta.get("prompt_tokens") or 0)
    output_tokens = int(meta.get("completion_tokens") or 0)
    if input_tokens > 0 or output_tokens > 0:
        yield {
            "kind": "usage",
            "usage": {
                "input_tokens": input_tokens,
                "output_tokens": output_tokens,
            },
        }
    yield {"kind": "done"}
