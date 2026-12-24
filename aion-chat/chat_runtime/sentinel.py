"""Sentinel vision: describe images for models without native vision."""

from __future__ import annotations

import base64
import json
import mimetypes

from config import get_key, get_sentinel_config

from .attachments import _resolve_attachment_path

_VISION_PROMPT = (
    "请详细描述这张图片的内容，包括画面中的人物、物体、文字、场景、颜色、构图等关键信息。"
    "用中文回答，尽量简洁但不遗漏重要细节。"
)


def _messages_have_images(messages: list) -> bool:
    """检查消息列表中是否存在图片附件"""
    for m in messages:
        if m.get("role") != "user":
            continue
        atts = m.get("attachments", [])
        if isinstance(atts, str):
            try: atts = json.loads(atts) if atts else []
            except Exception: atts = []
        for att in atts:
            fpath = _resolve_attachment_path(att)
            if fpath and fpath.exists():
                mime = mimetypes.guess_type(str(fpath))[0] or ""
                if mime.startswith("image/"):
                    return True
    return False


async def _sentinel_describe_images(messages: list) -> list:
    """用哨兵模型识别消息中的图片，将描述注入文本并剥离图片附件。
    优先使用用户配置的哨兵模型，失败则回退到 gemini-3.1-flash-lite。"""
    from memory import _call_sentinel_vision
    scfg = get_sentinel_config()

    result = []
    for m in messages:
        nm = dict(m)
        atts = nm.get("attachments", [])
        if isinstance(atts, str):
            try: atts = json.loads(atts) if atts else []
            except Exception: atts = []

        if nm.get("role") != "user" or not atts:
            result.append(nm)
            continue

        img_descs = []
        non_img_atts = []
        for att in atts:
            fpath = _resolve_attachment_path(att)
            if not fpath or not fpath.exists():
                non_img_atts.append(att)
                continue
            mime = mimetypes.guess_type(str(fpath))[0] or ""
            if not mime.startswith("image/"):
                non_img_atts.append(att)
                continue
            # 识图
            img_b64 = base64.b64encode(fpath.read_bytes()).decode()
            prompt = _VISION_PROMPT
            desc = None
            try:
                desc = await _call_sentinel_vision(scfg, prompt, img_b64, mime, timeout=30)
            except Exception as e:
                print(f"[Vision Fallback] 哨兵模型识图失败: {e}，尝试回退 gemini-3.1-flash-lite")
                # 回退到 Gemini flash-lite
                fallback_cfg = {
                    "base_url": "",
                    "api_key": get_key("gemini_free"),
                    "model": "gemini-3.1-flash-lite",
                    "use_openai": False,
                }
                try:
                    desc = await _call_sentinel_vision(fallback_cfg, prompt, img_b64, mime, timeout=30)
                except Exception as e2:
                    print(f"[Vision Fallback] 回退模型也失败: {e2}")
            if desc:
                img_descs.append(f"[图片内容：{desc}]")
            else:
                img_descs.append("[图片内容：识别失败]")

        # 将图片描述注入到消息文本前面
        if img_descs:
            desc_text = "\n".join(img_descs)
            nm["content"] = f"{desc_text}\n{nm.get('content', '')}".strip()
        nm["attachments"] = non_img_atts
        result.append(nm)
    return result
