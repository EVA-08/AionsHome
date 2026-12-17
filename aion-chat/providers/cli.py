"""Provider-neutral CLI event-stream boundary.

CLI-backed chat providers (Codex App Server, Antigravity ACP) speak different
protocols but expose the same small event vocabulary to their adapters: text,
reasoning, usage, activity and exit.  The default factories import the
concrete CLI modules *lazily*, so ``import providers`` never starts a
subprocess, reads config, or opens a socket.
"""

from __future__ import annotations

import asyncio
from contextlib import aclosing
from dataclasses import dataclass, field
from typing import Any, AsyncIterator, Callable, Mapping

__all__ = [
    "CliEvent",
    "CliRequest",
    "CliStreamFactory",
    "CliTransport",
    "CliTransportError",
    "default_cli_stream_factory",
]

CONFIG_ERROR_HINTS = ("未找到", "权限", "登录", "settings.json")


@dataclass(frozen=True)
class CliRequest:
    """Everything one CLI turn needs, independent of the concrete binary."""

    provider: str
    model: str = ""
    prompt: str = ""
    command: tuple[str, ...] = ()
    env: Mapping[str, str] = field(default_factory=dict)
    cwd: str = ""
    image_paths: tuple[str, ...] = ()
    audio_paths: tuple[str, ...] = ()
    developer_instructions: str = ""
    reasoning_summary: str = "auto"
    timeout: float | None = None
    system_identity: str = ""
    cancel_event: Any = None
    # Image turns opt into ``image_started``/``image`` events.  Chat keeps the
    # historical default, where those App Server items are non-visible activity.
    image_results: bool = False
    metadata: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class CliEvent:
    """One normalized CLI stream event.

    ``kind`` is one of ``text_delta``, ``reasoning_delta``, ``usage``,
    ``activity``, ``status``, ``image_started``, ``image`` or ``exit``.
    ``image`` carries an adapter-safe image payload (never a secret or a signed
    URL); ``status`` carries a short user-safe progress label in ``text``.
    """

    kind: str  # text_delta | reasoning_delta | usage | activity | status | image_started | image | exit
    text: str = ""
    usage: Mapping[str, Any] | None = None
    exit_code: int | None = None
    error: str = ""
    image: Mapping[str, Any] | None = None


CliStreamFactory = Callable[[CliRequest], AsyncIterator[CliEvent]]


class CliTransportError(RuntimeError):
    """A CLI failure already classified by the concrete transport."""

    def __init__(self, category: str, message: str, *, code: str = "") -> None:
        self.category = category  # "config" | "upstream"
        self.code = code
        super().__init__(message)


class CliTransport:
    """Runs one :class:`CliRequest`, optionally through an injected factory.

    ``stream_factory=None`` selects the default Codex/ACP implementation for
    ``request.provider``.  Tests inject a fake factory here.
    """

    def __init__(self, stream_factory: CliStreamFactory | None = None) -> None:
        self._stream_factory = stream_factory

    def stream(self, request: CliRequest) -> AsyncIterator[CliEvent]:
        factory = self._stream_factory or default_cli_stream_factory(request.provider)
        return factory(request)


def default_cli_stream_factory(provider: str) -> CliStreamFactory:
    if provider == "codex_cli":
        return _stream_codex_app_server
    if provider == "antigravity_acp":
        return _stream_antigravity_acp
    if provider == "codex_image":
        from codex_image_gen import codex_image_event_stream

        return codex_image_event_stream
    if provider == "flowai_image":
        from .image.flowai_session import flowai_image_event_stream

        return flowai_image_event_stream
    raise CliTransportError("config", f"未知 CLI Provider: {provider}", code="unknown_provider")


async def _stream_codex_app_server(request: CliRequest) -> AsyncIterator[CliEvent]:
    from codex_app_server import stream_codex_app_server

    try:
        async with aclosing(stream_codex_app_server(
            list(request.command),
            env=dict(request.env),
            cwd=request.cwd,
            model=request.model,
            prompt=request.prompt,
            image_paths=list(request.image_paths),
            audio_paths=list(request.audio_paths),
            reasoning_summary=request.reasoning_summary,
            developer_instructions=request.developer_instructions or None,
            image_results=request.image_results,
        )) as events:
            async for event in events:
                if event.kind == "text_delta":
                    yield CliEvent("text_delta", text=event.text)
                elif event.kind == "reasoning_delta":
                    yield CliEvent("reasoning_delta", text=event.text)
                elif event.kind == "usage":
                    yield CliEvent("usage", usage=dict(event.usage or {}))
                elif event.kind == "image_started":
                    yield CliEvent("image_started")
                elif event.kind == "image":
                    yield CliEvent("image", image=dict(event.image or {}))
                elif event.kind == "completed":
                    yield CliEvent("exit", exit_code=0)
                else:
                    yield CliEvent("activity")
    except (asyncio.CancelledError, GeneratorExit):
        raise
    except FileNotFoundError as exc:
        raise CliTransportError(
            "config", f"无法启动 Codex CLI 进程：{exc}", code="start_failed"
        ) from exc
    except Exception as exc:
        raise CliTransportError("upstream", str(exc) or type(exc).__name__) from exc


async def _stream_antigravity_acp(request: CliRequest) -> AsyncIterator[CliEvent]:
    from antigravity_acp import stream as acp_stream

    kwargs: dict[str, Any] = {
        "timeout": request.timeout if request.timeout is not None else 600.0,
    }
    if request.system_identity:
        kwargs["system_identity"] = request.system_identity
    try:
        async with aclosing(acp_stream(
            request.prompt,
            request.model,
            request.image_paths,
            request.audio_paths,
            **kwargs,
        )) as events:
            async for kind, data in events:
                if kind == "text":
                    yield CliEvent("text_delta", text=data)
                elif kind == "thought":
                    yield CliEvent("reasoning_delta", text=data)
                elif kind == "usage":
                    yield CliEvent("usage", usage=dict(data or {}))
                else:
                    yield CliEvent("activity")
        yield CliEvent("exit", exit_code=0)
    except (asyncio.CancelledError, GeneratorExit):
        raise
    except Exception as exc:
        message = str(exc) or type(exc).__name__
        category = "config" if any(hint in message for hint in CONFIG_ERROR_HINTS) else "upstream"
        raise CliTransportError(category, message) from exc
