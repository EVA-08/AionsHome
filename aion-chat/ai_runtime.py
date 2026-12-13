"""Business-side runtime helpers for the chat entry points.

These are process/environment concerns that must not live inside the
``providers`` package (which stays import-safe) and must not stay in
``ai_providers`` (which is now a compatibility re-export / business-glue
module with no direct HTTP or subprocess calls):

* FFmpeg audio conversion for OpenAI-compatible ``input_audio`` parts.
* Codex CLI discovery (npm global lookup), companion home preparation and
  environment construction.
* CLI skill discovery and disabled-skill overrides.

Every function is called lazily by the compatibility entry points; importing
this module runs the same one-time Codex discovery the legacy module did.
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
import uuid
from functools import lru_cache
from pathlib import Path

from codex_app_server import build_codex_app_server_command
from codex_chat_profile import prepare_chat_model_catalog

_CODEX_CHAT_DEVELOPER_INSTRUCTIONS = (
    "用户已持续授权你按需主动调用上下文[系统能力]中的能力，无需提前确认。"
    "调用时在回复中原样输出对应协议指令，由系统拦截执行，不要只口头承诺；"
    "需要返回结果的先输出指令，等系统返回后再回应。"
)
_CODEX_SENTINEL_INSTRUCTIONS = "You are the AionsHome sentinel classifier. Follow the user prompt exactly and return only the requested result. Do not use tools."


# ── FFmpeg audio conversion ───────────────────────────────────
def openai_input_audio_format(fpath: Path, mime: str) -> str:
    """Return an ``input_audio`` format OpenAI accepts; unsupported stays inline-only."""
    suffix = fpath.suffix.lower()
    if suffix in {".wav", ".wave"} or mime in {"audio/wav", "audio/x-wav"}:
        return "wav"
    if suffix == ".mp3" or mime in {"audio/mpeg", "audio/mp3"}:
        return "mp3"
    return ""


def openai_input_audio(fpath: Path, mime: str) -> dict:
    """Encode one audio attachment, converting unsupported containers via FFmpeg."""
    import base64

    audio_format = openai_input_audio_format(fpath, mime)
    if audio_format:
        data = fpath.read_bytes()
    else:
        ffmpeg = shutil.which("ffmpeg")
        if not ffmpeg:
            raise ValueError("此音频格式需要 FFmpeg 转为 WAV，请安装 FFmpeg 并加入 PATH 后重启服务")
        result = subprocess.run(
            [ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin", "-i", str(fpath),
             "-vn", "-c:a", "pcm_s16le", "-f", "wav", "pipe:1"],
            capture_output=True, timeout=30,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if result.returncode or not result.stdout:
            raise ValueError("音频转换失败，请重新录音或上传 WAV/MP3 文件")
        data, audio_format = result.stdout, "wav"
    return {"data": base64.b64encode(data).decode(), "format": audio_format}


# ── Codex CLI discovery ───────────────────────────────────────
def find_codex_script(source_dir: Path | str | None = None) -> str | None:
    """Locate the Codex CLI script (project-local install first, then npm global)."""
    source_dir = Path(source_dir) if source_dir is not None else Path(__file__).parent
    local = source_dir.parent / "Connor-Codex" / "node_modules" / "@openai" / "codex" / "bin" / "codex.js"
    if local.exists():
        return str(local)
    try:
        npm_root = subprocess.check_output(
            ["npm", "root", "-g"], encoding="utf-8", stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        ).strip()
        script = Path(npm_root) / "@openai" / "codex" / "bin" / "codex.js"
        if script.exists():
            return str(script)
    except Exception:
        pass
    return None


def normalized_path(value: str | Path) -> str:
    path = Path(value).expanduser()
    try:
        return str(path.resolve(strict=False))
    except OSError:
        return str(path.absolute())


def build_disabled_skills_override(skill_files) -> str:
    normalized = sorted(
        {normalized_path(skill_file) for skill_file in skill_files},
        key=os.path.normcase,
    )
    entries = ", ".join(
        f"{{ path = {json.dumps(path, ensure_ascii=False)}, enabled = false }}"
        for path in normalized
    )
    return f"skills.config=[{entries}]"


def codex_skill_search_roots(
    *,
    codex_home: str | Path,
    chat_home: str | Path,
    workspace: str | Path,
) -> tuple[Path, ...]:
    codex_home = Path(codex_home)
    chat_home = Path(chat_home)
    user_codex_home = Path.home() / ".codex"
    workspace = Path(workspace)
    return (
        chat_home / "skills",
        chat_home / "plugins" / "cache",
        codex_home / "skills",
        codex_home / "plugins" / "cache",
        user_codex_home / "skills",
        user_codex_home / "plugins" / "cache",
        Path.home() / ".agents" / "skills",
        workspace / ".codex" / "skills",
        workspace / ".agents" / "skills",
    )


def find_codex_skill_files(search_roots) -> tuple[str, ...]:
    found: dict[str, str] = {}
    for root_value in search_roots:
        root = Path(root_value)
        try:
            if not root.is_dir():
                continue
            for skill_file in root.rglob("SKILL.md"):
                normalized = normalized_path(skill_file)
                found[os.path.normcase(normalized)] = normalized
        except OSError:
            continue
    return tuple(found[key] for key in sorted(found))


@lru_cache(maxsize=1)
def _discover_codex_skill_files(
    codex_home: str, chat_home: str, workspace: str
) -> tuple[str, ...]:
    return find_codex_skill_files(
        codex_skill_search_roots(
            codex_home=codex_home, chat_home=chat_home, workspace=workspace
        )
    )


def build_codex_chat_environment(
    *,
    codex_script: str | None,
    codex_home: str | Path,
    chat_home: str | Path,
    workspace: str | Path,
    base_env: dict | None = None,
) -> dict:
    """Create a minimal Codex home for the companion-chat subprocess."""
    chat_home = Path(chat_home)
    codex_home = Path(codex_home)
    chat_home.mkdir(parents=True, exist_ok=True)
    desktop_auth = codex_home / "auth.json"
    chat_auth = chat_home / "auth.json"

    if desktop_auth.is_file():
        if not chat_auth.exists() or desktop_auth.stat().st_mtime_ns > chat_auth.stat().st_mtime_ns:
            shutil.copy2(desktop_auth, chat_auth)

    # Do not inherit desktop task tools/identity when the home server was
    # launched from a Codex terminal. Repair has its own environment builder.
    excluded = {
        "CODEX_APP_TOOLS_PIPE_PATH", "CODEX_THREAD_ID", "CODEX_SESSION_ID",
        "CODEX_INTERNAL_ORIGINATOR_OVERRIDE", "CODEX_PERMISSION_PROFILE",
    }
    environment = {
        key: value for key, value in (base_env if base_env is not None else os.environ).items()
        if key not in excluded
    }
    if codex_script:
        prepare_chat_model_catalog(
            chat_home, shutil.which("node") or "node", codex_script,
            source_cache=codex_home / "models_cache.json",
        )
    # Keep the growing skill list off argv: Windows limits command lines to 32K.
    config_path = chat_home / "config.toml"
    skill_files = _discover_codex_skill_files(
        str(codex_home), str(chat_home), str(workspace)
    )
    config_text = build_disabled_skills_override(skill_files) + "\n"
    if not config_path.is_file() or config_path.read_text(encoding="utf-8") != config_text:
        temporary = chat_home / f"config-{uuid.uuid4().hex}.tmp"
        temporary.write_text(config_text, encoding="utf-8")
        temporary.replace(config_path)
    chat_profile_root = str(chat_home.parent)
    return {
        **environment,
        "NO_COLOR": "1",
        "CODEX_HOME": str(chat_home),
        "HOME": chat_profile_root,
        "USERPROFILE": chat_profile_root,
    }


# ── Codex command builders ────────────────────────────────────
def build_codex_chat_command(
    node: str,
    script: str,
    workspace: str,
    model: str,
    image_paths=None,
    *,
    chat_home: str | Path,
    companion_instructions_file: str | Path,
) -> list[str]:
    overrides = [
        'model_verbosity="high"',
        'model_reasoning_effort="high"',
        f"model_instructions_file={json.dumps(str(companion_instructions_file), ensure_ascii=False)}",
        f"model_catalog_json={json.dumps(str(Path(chat_home) / 'companion-models.json'), ensure_ascii=False)}",
        "features.shell_tool=false",
        "features.multi_agent=false",
        "features.multi_agent_v2=false",
        "features.code_mode=false",
        "features.code_mode_only=false",
        "features.goals=false",
        "features.sleep_tool=false",
        "features.plugins=false",
        "features.apps=false",
        "features.image_generation=false",
        "features.skill_search=false",
        "features.skill_mcp_dependency_install=false",
        "features.view_image=true",
        'web_search="disabled"',
        "tools.experimental_request_user_input.enabled=false",
        "tools.update_plan.enabled=false",
        "features.remote_plugin=false",
        "include_apps_instructions=false",
        "include_permissions_instructions=false",
        "include_collaboration_mode_instructions=false",
        "include_environment_context=false",
    ]
    return build_codex_app_server_command(node, script, overrides)


def build_codex_sentinel_command(node: str, script: str) -> list[str]:
    """Build a small, tool-free Codex profile for latency-sensitive patrols."""
    overrides = [
        'model_reasoning_effort="none"',
        'model_verbosity="low"',
        f"developer_instructions={json.dumps(_CODEX_SENTINEL_INSTRUCTIONS)}",
        "features.shell_tool=false",
        "features.multi_agent=false",
        'features.multi_agent_v2={ root_agent_usage_hint_text = "", multi_agent_mode_hint_text = "" }',
        "features.remote_plugin=false",
        "include_apps_instructions=false",
        "include_permissions_instructions=false",
        "include_collaboration_mode_instructions=false",
        "include_environment_context=false",
    ]
    return build_codex_app_server_command(node, script, overrides)


async def codex_cli_event_stream(request, *, stream_app_server=None):
    """Bridge the App Server event iterator to the ``CliTransport`` vocabulary."""
    from contextlib import aclosing

    from generation_control import own_stream
    from providers import CliEvent, CliTransportError

    if stream_app_server is None:
        from codex_app_server import stream_codex_app_server as stream_app_server
    try:
        async with aclosing(own_stream(stream_app_server(
            list(request.command),
            env=dict(request.env),
            cwd=request.cwd,
            model=request.model,
            prompt=request.prompt,
            image_paths=list(request.image_paths),
            reasoning_summary=request.reasoning_summary,
            developer_instructions=request.developer_instructions or None,
        ))) as events:
            async for event in events:
                if event.kind == "text_delta":
                    yield CliEvent("text_delta", text=event.text)
                elif event.kind == "reasoning_delta":
                    yield CliEvent("reasoning_delta", text=event.text)
                elif event.kind == "usage":
                    yield CliEvent("usage", usage=dict(event.usage or {}))
                elif event.kind == "completed":
                    yield CliEvent("exit", exit_code=0)
                else:
                    yield CliEvent("activity")
    except (asyncio.CancelledError, GeneratorExit):
        raise
    except FileNotFoundError as error:
        raise CliTransportError(
            "config", f"无法启动 Codex CLI 进程：{error}", code="start_failed"
        ) from error
    except Exception as error:
        raise CliTransportError(
            "upstream", str(error) or type(error).__name__
        ) from error


def split_codex_chat_messages(messages: list, developer_instructions: str = "") -> tuple[str, list]:
    """Lift leading system messages into Codex developerInstructions."""
    system_parts: list[str] = []
    idx = 0
    while idx < len(messages) and messages[idx].get("role") == "system":
        text = str(messages[idx].get("content", "") or "").replace("�", "").strip()
        if text:
            system_parts.append(text)
        idx += 1
    developer_parts = list(system_parts)
    if developer_instructions:
        developer_parts.append(developer_instructions)
    return "\n\n".join(developer_parts), messages[idx:]


__all__ = [
    "openai_input_audio",
    "openai_input_audio_format",
    "find_codex_script",
    "codex_cli_event_stream",
    "build_codex_chat_environment",
    "build_codex_chat_command",
    "build_codex_sentinel_command",
    "split_codex_chat_messages",
    "CODE_CHAT_DEVELOPER_INSTRUCTIONS",
    "SENTINEL_INSTRUCTIONS",
]

CODE_CHAT_DEVELOPER_INSTRUCTIONS = _CODEX_CHAT_DEVELOPER_INSTRUCTIONS
SENTINEL_INSTRUCTIONS = _CODEX_SENTINEL_INSTRUCTIONS
