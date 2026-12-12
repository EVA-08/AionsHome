"""Persistence and serialization helpers for the private-chat send path.

The route/service orchestration stays in ``services.chat_send``; building the
reply attachments, inserting the assistant message, broadcasting the result,
starting the deferred side tasks and emitting the debug frame live here.  No
FastAPI imports; message SQL goes through ``repositories.chat_repository``.
"""

from __future__ import annotations

import json
import time

from app_supervision_ai import broadcast_app_supervision_command
from band_commands import with_band_vibration_attachment
from chat_web_cards import finish_reply as finish_kitchen_reply
from config import load_worldbook
from database import get_db
from generation_control import spawn_generation_task
from link_preview import strip_urls_for_message
from luckin import luckin_payment_attachments
from repositories import chat_repository as repository
from services import chat_context
from services.chat_attachments import (
    dedupe_attachments as _dedupe_attachments,
    extract_reply_image_attachments as _extract_reply_image_attachments,
    with_link_previews as _with_link_previews,
)
from services.chat_commands import (
    publish_music_cards,
    publish_pet_command,
    publish_toy_command,
    publish_video_call,
)
from services.chat_context import _visible_ai_text
from services.chat_stream import _do_image_gen, _do_song_gen
from system_logs import emit_chat_debug
from toy_profiles import allow_legacy as allow_legacy_toy
from widget_control import process_widget_control_commands
from ws import manager


async def apply_user_transfers(content: str) -> None:
    """Book incoming user ``[转账：N元]`` commands into the wallet ledger."""
    matches = chat_context.TRANSFER_CMD_PATTERN.findall(content)
    for amount_str in matches:
        try:
            amount = float(amount_str)
            wb = load_worldbook()
            user_name = wb.get("user_name", "用户")
            ai_name = wb.get("ai_name", "AI")
            async with get_db() as db:
                now = time.time()
                record_id = f"wt_{int(now*1000)}"
                await repository.insert_bookkeeping_record(
                    db,
                    record_id=record_id,
                    record_type="wallet_user",
                    amount=amount,
                    description=f"{user_name}转账 {amount}元",
                    created_at=now,
                )
                await db.commit()
            await manager.broadcast({"type": "wallet_update"})
            print(f"[WALLET] 用户转账: {amount}元")
        except (ValueError, Exception):
            pass


async def finalize_private_reply(
    *,
    conv_id: str,
    ai_msg_id: str,
    model_key: str,
    aion_from_pool: bool,
    full_text: str,
    kitchen_state: dict,
    music_cards: list,
    luckin_results: list,
    supervision_command,
    toy_matches: list,
    pet_matches: list,
    followups: dict,
    video_call_triggered: bool,
    image_gen_prompt: str | None,
    image_gen_is_selfie: bool,
    user_ref_images: list,
    song_gen_prompt: str | None,
    theater_updates: list,
    theater_session_id: str,
    queue,
    has_error: bool,
    error_text,
    usage_meta: dict,
    debug_extra: dict,
) -> None:
    """Serialize, persist and broadcast a finished private-chat reply."""
    full_text, kitchen_atts = await finish_kitchen_reply(
        full_text, actor="aion", state=kitchen_state
    )
    full_text = await process_widget_control_commands(full_text, "aion")
    full_text = _visible_ai_text(full_text)

    music_atts = [
        {"type": "music", "name": s["name"], "artist": s["artist"], "id": s["id"]}
        for s in music_cards
    ] if music_cards else []
    full_text, image_atts = _extract_reply_image_attachments(full_text)
    reply_atts = _dedupe_attachments(
        music_atts + luckin_payment_attachments(luckin_results) + image_atts + kitchen_atts
    )
    reply_atts = await _with_link_previews(full_text, reply_atts)
    full_text = strip_urls_for_message(full_text)
    reply_atts = await with_band_vibration_attachment(ai_msg_id, reply_atts)
    att_json = json.dumps(reply_atts, ensure_ascii=False) if reply_atts else ""

    now2 = time.time()
    async with get_db() as db2:
        await repository.insert_private_assistant_message(
            db2,
            msg_id=ai_msg_id,
            conv_id=conv_id,
            content=full_text,
            created_at=now2,
            attachments_json=att_json,
            reasoning_content=usage_meta.get("reasoning_content", "").strip(),
            model_key=model_key,
        )
        await repository.touch_conversation(db2, conv_id, now2)
        await db2.commit()

    ai_msg = {
        "id": ai_msg_id,
        "conv_id": conv_id,
        "role": "assistant",
        "content": full_text,
        "created_at": now2,
        "attachments": reply_atts,
        "reasoning_content": usage_meta.get("reasoning_content", "").strip(),
        "model_key": model_key,
    }
    await manager.broadcast({"type": "msg_created", "data": ai_msg})
    await broadcast_app_supervision_command(supervision_command)
    await chat_context.export_conversation(conv_id)

    if toy_matches and allow_legacy_toy():
        await publish_toy_command(queue, conv_id, ai_msg_id, toy_matches)

    await publish_pet_command(pet_matches)

    await chat_context.dispatch_followup_triggers(
        followups, conv_id=conv_id, model_key=model_key,
        ai_msg_id=ai_msg_id, queue=queue,
    )

    if video_call_triggered:
        await publish_video_call(queue, conv_id, ai_msg_id)

    if music_cards:
        await publish_music_cards(queue, conv_id, ai_msg_id, music_cards)

    if image_gen_prompt:
        spawn_generation_task(
            _do_image_gen(
                conv_id,
                ai_msg_id,
                image_gen_prompt,
                image_gen_is_selfie,
                user_references=user_ref_images,
            ),
            background=True,
        )

    if song_gen_prompt:
        sg_data = {"type": "song_gen_start", "conv_id": conv_id, "msg_id": ai_msg_id}
        await queue.put(sg_data)
        await manager.broadcast({"type": "song_gen_start", "data": sg_data})
        spawn_generation_task(_do_song_gen(conv_id, ai_msg_id, song_gen_prompt), background=True)

    debug_data = {
        "type": "debug",
        "model": model_key,
        "model_key": model_key,
        "random_pool": aion_from_pool,
        "msg_id": ai_msg_id,
        "recall_keywords": debug_extra.get("recall_keywords", ""),
        "recall_query": debug_extra.get("recall_query", ""),
        "recall_topic": debug_extra.get("recall_topic", ""),
        "is_search_needed": debug_extra.get("is_search_needed", False),
        "recalled_memories": debug_extra.get("recalled_memories") or [],
        "debug_top6": debug_extra.get("debug_top6") or [],
        "usage": {k: v for k, v in usage_meta.items() if not k.startswith("_")} or None,
        "has_error": has_error,
        "error_text": error_text if has_error else None,
    }

    if theater_updates:
        tu_data = {
            "type": "theater_update",
            "updates": theater_updates,
            "session_id": theater_session_id,
            "msg_id": ai_msg_id,
        }
        await queue.put(tu_data)

    await emit_chat_debug(queue, debug_data, manager)
