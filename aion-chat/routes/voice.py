"""
语音路由：核心 ASR 上传 + 可选的本机唤醒控制

``router`` (核心) 包含不依赖声卡的端点：上传转写与 AI 播放状态通知，始终注册。
``wake_router`` (voice 依赖组) 包含本机唤醒/通话控制，只有 voice 组就绪时
由 ``optional_assembly`` 注册；组缺失时这些端点表现为 404 (#100)。
"""

from fastapi import APIRouter, UploadFile, File
from pydantic import BaseModel
from voice import voice
from asr import transcribe_audio

router = APIRouter()
wake_router = APIRouter()


class VoiceToggle(BaseModel):
    enabled: bool
    wake_word: str = "老公"


class AISpeakingNotify(BaseModel):
    speaking: bool


@wake_router.get("/api/voice/status")
async def voice_status():
    return {
        "enabled": voice.enabled,
        "in_call": voice.in_call,
        "ai_speaking": voice.ai_speaking,
        "wake_word": voice.wake_word,
    }


@wake_router.post("/api/voice/toggle")
async def voice_toggle(body: VoiceToggle):
    if body.enabled:
        voice.start(body.wake_word)
    else:
        voice.stop()
    return {"ok": True, "enabled": voice.enabled}


@router.post("/api/voice/ai-speaking")
async def voice_ai_speaking(body: AISpeakingNotify):
    """前端通知：AI TTS 播放状态（核心端点，云端 TTS 也需要）"""
    voice.notify_ai_speaking(body.speaking)
    return {"ok": True}


@wake_router.post("/api/voice/cam-check-start")
async def voice_cam_check_start():
    """前端通知：AI 触发了 CAM_CHECK"""
    voice.notify_cam_check_start()
    return {"ok": True}


async def _transcribe_upload(
    file: UploadFile,
    *,
    log_tag: str,
    default_filename: str,
    default_mime: str,
    timeout: float | None = None,
) -> dict:
    """读取上传音频并转写，返回 {text} 或 {text: "", error}（两个上传端点共用）。"""
    content = await file.read()
    mime = file.content_type or default_mime
    print(f"[{log_tag}] Received {len(content)} bytes, filename={file.filename}, mime={mime}")
    try:
        kwargs = {} if timeout is None else {"timeout": timeout}
        text = await transcribe_audio(content, file.filename or default_filename, mime, **kwargs)
        return {"text": text}
    except Exception as e:
        print(f"[{log_tag}] Error: {e}")
        return {"text": "", "error": str(e)}


@router.post("/api/voice/remote-asr")
async def remote_asr(file: UploadFile = File(...)):
    """远程 ASR：手机端录音使用设置中选择的识别接口。"""
    return await _transcribe_upload(
        file, log_tag="RemoteASR", default_filename="audio.wav", default_mime="audio/wav", timeout=15,
    )


@router.post("/api/voice/transcribe")
async def transcribe_voice_message(file: UploadFile = File(...)):
    """语音消息转写：与通话、本机唤醒共用 ASR 配置。"""
    return await _transcribe_upload(
        file, log_tag="VoiceTranscribe", default_filename="voice.webm", default_mime="audio/webm",
    )
