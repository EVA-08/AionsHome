"""HTTP surface and import facade for private-chat tool commands.

Only request parsing and response shaping belong here.  Command parsing,
effects and persistence are implemented in ``services.chat_commands``; the
public names below are re-exported so the other private-chat route modules and
the package root can keep using the same vocabulary while they migrate.
"""

from __future__ import annotations

from fastapi import APIRouter
from pydantic import BaseModel

from services import chat_commands
from services.chat_commands import (  # noqa: F401 - re-exported facade
    HOME_CMD_PATTERN,
    MUSIC_CMD_PATTERN,
    ORPHAN_HOME_ARGS_PATTERN,
    PET_CMD_PATTERN,
    TOY_CMD_PATTERN,
    VIDEO_CALL_CMD,
    desktop_presence_sys_msg,
    hug_pillow_sys_msg,
    is_pet_available,
    music_sys_msg,
    process_home_commands,
    process_lounge_visit_commands,
    process_pillow_commands,
    process_private_wechat_commands,
    process_wish_commands,
    publish_music_cards,
    publish_pet_command,
    publish_toy_command,
    publish_video_call,
    search_music_commands,
    start_private_lounge_visit,
    strip_pet_commands,
    strip_toy_commands,
    strip_video_call_command,
    toy_sys_msg,
    wechat_sys_msg,
)

router = APIRouter()


class VideoCallSysMsg(BaseModel):
    conv_id: str
    duration: int  # 通话时长（秒）


@router.post("/api/video-call-sys-msg")
async def video_call_sys_msg(body: VideoCallSysMsg):
    await chat_commands.video_call_sys_msg(body.conv_id, body.duration)
    return {"ok": True}


class VideoCallInitSysMsg(BaseModel):
    conv_id: str
    direction: str = "outgoing"  # outgoing = 用户拨出


@router.post("/api/video-call-init-sys-msg")
async def video_call_init_sys_msg(body: VideoCallInitSysMsg):
    await chat_commands.video_call_outgoing_sys_msg(body.conv_id)
    return {"ok": True}
