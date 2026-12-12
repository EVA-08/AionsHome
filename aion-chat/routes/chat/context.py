"""Private-chat context routes: server-side monitoring checks.

Only HTTP parsing/validation lives here; the follow-up workflow itself is owned
by ``services.chat_context``.
"""

from fastapi import APIRouter
from pydantic import BaseModel

from services import chat_context

router = APIRouter()


# 保留 API 端点兼容旧客户端，但加严格去重
class CamCheckTrigger(BaseModel):
    conv_id: str
    model_key: str


@router.post("/api/cam-check-trigger")
async def cam_check_trigger(body: CamCheckTrigger):
    if not chat_context.start_cam_check(body.conv_id, body.model_key):
        return {"ok": False, "error": "cam check already in progress"}
    return {"ok": True}
