"""Flow AI MCP session and transport owned by the providers layer.

The authenticated FlowWall session runs the user's Codex app-server, uploads
and downloads assets over HTTP, submits a generation ticket and polls it.  The
business layer only composes this stream through :class:`providers.cli.CliTransport`;
it never starts a process or opens a socket for Flow AI itself.

Business modules are imported lazily inside the functions that need them so
``import providers`` stays import-safe (no config, no process, no socket).
"""

from __future__ import annotations

import asyncio
import json
import mimetypes
import re
import shutil
import subprocess
import tempfile
import tomllib
from contextlib import asynccontextmanager
from itertools import count
from pathlib import Path
from typing import AsyncIterator

import httpx

from ..cli import CliEvent
from ..codex_paths import codex_paths
from .flowai import FLOWAI_DEFAULT_MODEL, FLOWAI_MODEL_LIMITS

__all__ = [
    "FLARE",
    "REFERENCE_LIMITS",
    "_download_image",
    "_flow_session",
    "_upload_references",
    "flowai_image_event_stream",
]

FLARE = FLOWAI_DEFAULT_MODEL
REFERENCE_LIMITS = dict(FLOWAI_MODEL_LIMITS)
_ASPECT_RE = re.compile(r"(?<!\d)(21:9|16:9|3:2|4:3|1:1|3:4|2:3|9:16)(?!\d)")


def _app_server_client():
    """Import the stdio JSON-RPC client lazily (business app-server module)."""
    from codex_app_server import _close_process, _request, _write_json

    return _close_process, _request, _write_json


def _codex_paths():
    """Return ``(CODEX_HOME, codex_script)``; discovery runs at call time."""
    return codex_paths()


@asynccontextmanager
async def _flow_session():
    # The companion chat profile deliberately omits MCPs. Use the user's registered
    # FlowWall connection here, with an ephemeral thread and no model turn.
    _CODEX_HOME, _CODEX_SCRIPT = _codex_paths()
    _close_process, _request, _write_json = _app_server_client()
    node = shutil.which("node")
    if node and _CODEX_SCRIPT:
        command = [node, _CODEX_SCRIPT]
    elif binary := shutil.which("codex.exe") or shutil.which("codex"):
        command = [binary]
    else:
        raise ValueError("Flow AI 需要本机已登录 flowwall MCP 的 Codex CLI")
    overrides = ["-c", "features.apps=false", "-c", "features.plugins=false"]
    config_file = Path(_CODEX_HOME) / "config.toml"
    if config_file.is_file():
        with config_file.open("rb") as config:
            servers = tomllib.load(config).get("mcp_servers", {})
        for name in servers:
            if name != "flowwall" and re.fullmatch(r"[\w-]+", name):
                overrides.extend(["-c", f"mcp_servers.{name}.enabled=false"])
    process = await asyncio.create_subprocess_exec(
        *command,
        *overrides,
        "app-server",
        "--stdio",
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        limit=16 * 1024 * 1024,
    )
    sequence = count(1)

    async def rpc(method, params):
        async with asyncio.timeout(60):
            return await _request(process, next(sequence), method, params, [])

    try:
        await rpc(
            "initialize",
            {
                "clientInfo": {"name": "aionshome_flowai", "version": "1"},
                "capabilities": {"experimentalApi": True},
            },
        )
        await _write_json(process.stdin, {"method": "initialized"})
        thread = await rpc(
            "thread/start",
            {"ephemeral": True, "approvalPolicy": "never", "sandbox": "read-only"},
        )
        thread_id = thread["thread"]["id"]

        async def call(tool, arguments):
            result = await rpc(
                "mcpServer/tool/call",
                {
                    "threadId": thread_id,
                    "server": "flowwall",
                    "tool": tool,
                    "arguments": arguments,
                },
            )
            if result.get("isError"):
                detail = " ".join(
                    str(c.get("text", "")) for c in result.get("content", [])
                ).lower()
                if any(
                    word in detail
                    for word in ("unauthorized", "not authenticated", "登录", "oauth")
                ):
                    raise ValueError("请在本机 Codex 重新登录 Flow AI（flowwall）")
                if "insufficient" in detail or "余额不足" in detail:
                    raise ValueError("Flow AI 积分不足")
                raise ValueError(f"Flow AI 的 {tool} 请求失败")
            data = result.get("structuredContent")
            if data is None:
                data = json.loads(
                    next(
                        c["text"]
                        for c in result["content"]
                        if c.get("type") == "text"
                    )
                )
            if not isinstance(data, dict):
                raise ValueError("Flow AI 返回了无法识别的结果")
            return data

        yield call
    finally:
        await _close_process(process, interrupt_turn=None)


async def _upload_references(call, client, paths, model):
    files = []
    for index, path in enumerate(paths, 1):
        files.append(
            {
                "filename": f"anchor-{index}{path.suffix.lower()}",
                "content_type": mimetypes.guess_type(path.name)[0] or "image/jpeg",
            }
        )
    slots = (await call("request_asset_upload", {"files": files}))["uploads"]
    confirmation = []
    for path, file, slot in zip(paths, files, slots, strict=True):
        url = httpx.URL(slot["upload_url"])
        if url.scheme != "https" or url.host != "www.flowwall.ai" or slot.get("method") != "POST":
            raise ValueError("Flow AI 返回了无法使用的上传地址")
        with path.open("rb") as source:
            response = await client.post(
                url,
                files={
                    slot["form_field"]: (
                        file["filename"],
                        source,
                        file["content_type"],
                    )
                },
            )
        response.raise_for_status()
        confirmation.append(
            {"staging_key": slot["staging_key"], "filename": file["filename"]}
        )
    confirmed = await call(
        "confirm_asset_upload", {"items": confirmation, "for_model": model}
    )
    urls = [asset["url"] for asset in confirmed["assets"]]
    if len(urls) != len(paths) or not all(urls):
        raise ValueError("Flow AI 未收到全部人物锚点")
    return urls


async def _download_image(client, url):
    from album import MAX_IMAGE_BYTES

    location = httpx.URL(url)
    if (
        location.scheme != "https"
        or location.userinfo
        or location.port not in (None, 443)
        or not any(
            location.host == domain or location.host.endswith("." + domain)
            for domain in ("flowwall.ai", "vlinkcloud.cn")
        )
    ):
        raise ValueError("Flow AI 返回了无效的图片地址")
    data = bytearray()
    async with client.stream("GET", url) as response:
        response.raise_for_status()
        async for chunk in response.aiter_bytes():
            data.extend(chunk)
            if len(data) > MAX_IMAGE_BYTES:
                raise ValueError("Flow AI 图片超过相册大小限制")
    return bytes(data)


def _check_reference_limit(refs, limit):
    if limit is not None and len(refs) > limit:
        raise ValueError(f"当前 Flow AI 模型最多支持 {limit} 张参考图")


def _aspect_for(prompt):
    match = _ASPECT_RE.search(str(prompt or "").replace("：", ":"))
    return match.group() if match else ""


def _prepare_references():
    from codex_image_support import _prepare_reference_paths

    return _prepare_reference_paths


async def flowai_image_event_stream(request) -> AsyncIterator[CliEvent]:
    """Run one Flow AI job and expose its normalized CLI events.

    ``request.metadata`` carries ``flow_job_id`` (resume a remote ticket) and
    ``on_flow_job`` (remember or clear the ticket).  The metadata callback is
    awaited exactly where the legacy Flow AI implementation called it.
    """
    model = request.model
    prompt = request.prompt
    paths = list(request.image_paths)
    metadata = dict(request.metadata or {})
    flow_job_id = metadata.get("flow_job_id")
    on_flow_job = metadata.get("on_flow_job")
    aspect = metadata.get("aspect") or _aspect_for(prompt)
    try:
        async with (
            asyncio.timeout(request.timeout or 600),
            _flow_session() as call,
            httpx.AsyncClient(timeout=60) as client,
        ):
            if not flow_job_id:
                image_request = {"model": model, "prompt": prompt}
                if model in REFERENCE_LIMITS:
                    image_request["resolution"] = "1K"
                else:
                    details = await call(
                        "get_node_kind_details", {"kind": "image", "model": model}
                    )
                    if details.get("model") != model:
                        raise ValueError(
                            f"Flow AI 未找到生图模型 {model}，请核对模型 ID"
                        )
                    _check_reference_limit(
                        paths, details.get("reference_image_limit")
                    )
                if aspect:
                    image_request["aspect"] = aspect
                if paths:
                    with tempfile.TemporaryDirectory(
                        prefix="aionshome-flowai-"
                    ) as tmp:
                        prepared = await _prepare_references()(paths, tmp)
                        image_request["reference_image_urls"] = await _upload_references(
                            call, client, list(map(Path, prepared)), model
                        )
                submitted = await call("generate_image", image_request)
                flow_job_id = submitted.get("generation_id")
                if not flow_job_id:
                    raise ValueError("Flow AI 未返回生成任务号")
                if on_flow_job:
                    await on_flow_job(flow_job_id)
                yield CliEvent("status", text=f"submitted:{flow_job_id}")
            while True:
                state = await call(
                    "get_generation_status", {"generation_id": flow_job_id}
                )
                status = state.get("status")
                if status == "completed":
                    urls = state.get("urls") or []
                    if not urls:
                        raise ValueError("Flow AI 已完成任务，但未返回图片")
                    data = await _download_image(client, urls[0])
                    yield CliEvent(
                        "image", image={"data": data, "mime_type": "image/png"}
                    )
                    return
                if status in (
                    "failed",
                    "cancelled",
                    "canceled",
                    "rejected",
                    "error",
                ):
                    if on_flow_job:
                        await on_flow_job(None)
                    raise ValueError("Flow AI 生图任务失败，可重新生成")
                await asyncio.sleep(4)
    except (asyncio.CancelledError, GeneratorExit):
        raise
    except (TimeoutError, ValueError):
        raise
    except httpx.TimeoutException:
        raise TimeoutError("Flow AI 文件传输超时") from None
    except httpx.HTTPStatusError as exc:
        raise ValueError(
            f"Flow AI 文件传输失败（HTTP {exc.response.status_code}）"
        ) from None
    except Exception as exc:
        # Transport exceptions can include signed URLs. Keep them out of the chat and logs.
        raise ValueError(
            f"Flow AI 连接或响应异常（{type(exc).__name__}），请检查本机 flowwall MCP 登录状态"
        ) from None
