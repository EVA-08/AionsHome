"""Codex App Server chat adapter.

The adapter owns the companion-chat shape (developer instructions, prompt,
image paths, reasoning summary), the process-wide concurrency slot, and the
mapping from the :mod:`providers.cli` event vocabulary to chat chunks.  It
never imports the business chat runtime or ``config``.
"""

from __future__ import annotations

import asyncio
import mimetypes
import tempfile
from contextlib import asynccontextmanager, nullcontext
from pathlib import Path
from typing import Any, AsyncIterator, Awaitable, Callable, Iterable, Mapping, Sequence

from ..cli import CliRequest, CliTransport
from ..errors import ConfigError
from .cli_common import (
    build_cli_prompt,
    collect_cli_media_paths,
    is_cancelled,
    iter_validated_events,
    raw_messages,
    split_leading_system_messages,
)
from .contracts import (
    ActivityChunk,
    ChatChunk,
    ChatRequest,
    ReasoningChunk,
    TextChunk,
    UsageChunk,
)

__all__ = ["CodexChatProvider", "normalize_codex_usage"]

_MISSING_SCRIPT = (
    "未找到 Codex CLI，请检查 Connor-Codex/node_modules/@openai/codex 是否已安装"
)
_MISSING_INSTRUCTIONS = "陪伴模式基础指令文件缺失，已停止启动 Codex CLI"


def normalize_codex_usage(usage: Mapping[str, Any] | None) -> dict[str, Any]:
    """Normalize App Server camelCase usage into the legacy snake keys."""
    usage = dict(usage or {})
    return {
        "input_tokens": usage.get("inputTokens", usage.get("input_tokens", 0)),
        "cached_input_tokens": usage.get(
            "cachedInputTokens", usage.get("cached_input_tokens", 0)
        ),
        "output_tokens": usage.get("outputTokens", usage.get("output_tokens", 0)),
        "reasoning_output_tokens": usage.get(
            "reasoningOutputTokens", usage.get("reasoning_output_tokens", 0)
        ),
        "total_tokens": usage.get("totalTokens", usage.get("total_tokens", 0)),
    }


def _as_int(value: Any) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


@asynccontextmanager
async def _timeout_scope(seconds: float | None):
    """Enforce one sentinel/CLI call deadline (legacy used ``wait_for``)."""
    if not seconds:
        yield
        return
    async with asyncio.timeout(seconds):
        yield


def _default_command(
    node: str,
    script: str,
    workspace: str,
    model: str,
    image_paths: Sequence[str],
) -> Sequence[str]:
    return [node, script, "app-server", "--stdio"]


class CodexChatProvider:
    provider_id = "codex_cli"
    capabilities = ("chat", "vision", "audio")

    def __init__(
        self,
        transport: CliTransport | Any,
        *,
        script_provider: Callable[[], str | None] | None = None,
        instructions_file_provider: Callable[[], Any] | None = None,
        workspace_provider: Callable[[], str] | None = None,
        node_provider: Callable[[], str] | None = None,
        command_builder: Callable[..., Sequence[str]] | None = None,
        environment_builder: Callable[[], Mapping[str, str]] | None = None,
        prompt_builder: Callable[[Iterable[Mapping]], str] | None = None,
        developer_splitter: Callable[[Iterable[Mapping]], tuple[str, list]] | None = None,
        image_paths_collector: Callable[[Iterable[Mapping]], Sequence[str]] | None = None,
        audio_paths_collector: Callable[[Iterable[Mapping]], Sequence[str]] | None = None,
        audio_supported: Callable[[str], bool] | None = None,
        record_prompt: Callable[..., Awaitable[Any]] | None = None,
        reasoning_summary_provider: Callable[[], str] | None = None,
        semaphore_factory: Callable[[], Any] | None = None,
        max_concurrency: int = 2,
        temp_workspace: bool = False,
    ) -> None:
        self._transport = transport
        self._script_provider = script_provider
        self._instructions_file_provider = instructions_file_provider
        self._workspace_provider = workspace_provider
        self._node_provider = node_provider
        self._command_builder = command_builder or _default_command
        self._environment_builder = environment_builder
        self._prompt_builder = prompt_builder or (
            lambda messages: build_cli_prompt(
                messages,
                resolve_attachment=None,
                include_image_refs=False,
                include_audio_refs=False,
            )
        )
        self._developer_splitter = developer_splitter or (
            lambda messages: split_leading_system_messages(messages)
        )
        self._image_paths_collector = image_paths_collector or (
            lambda messages: collect_cli_media_paths(
                messages, "image/", resolve_attachment=None
            )
        )
        self._audio_paths_collector = audio_paths_collector or (
            lambda messages: collect_cli_media_paths(
                messages, "audio/", resolve_attachment=None
            )
        )
        self._audio_supported = audio_supported or (
            lambda model: model.startswith("gpt-6.3")
        )
        self._record_prompt = record_prompt
        self._reasoning_summary_provider = reasoning_summary_provider
        self._semaphore_factory = semaphore_factory
        self._max_concurrency = max(1, int(max_concurrency))
        self._semaphore: asyncio.Semaphore | None = None
        self._semaphore_loop: Any = None
        self._temp_workspace = bool(temp_workspace)

    def _slot(self) -> Any:
        if self._semaphore_factory is not None:
            return self._semaphore_factory()
        loop = asyncio.get_running_loop()
        if self._semaphore is None or self._semaphore_loop is not loop:
            self._semaphore = asyncio.Semaphore(self._max_concurrency)
            self._semaphore_loop = loop
        return self._semaphore

    def _config_error(self, message: str, model: str) -> ConfigError:
        return ConfigError(
            message, provider=self.provider_id, capability="chat", model=model
        )

    def _prepare(self, request: ChatRequest) -> tuple[str, Any, dict[str, Any]]:
        raw = raw_messages(request)
        developer, remaining = self._developer_splitter(raw)
        image_paths = tuple(self._image_paths_collector(raw))
        metadata = request.metadata or {}
        audio_supported = bool(metadata.get("cli_audio_supported"))
        if not audio_supported and self._audio_supported is not None:
            audio_supported = bool(self._audio_supported(request.model))
        audio_paths = (
            tuple(self._audio_paths_collector(raw)) if audio_supported else ()
        )
        prompt = self._prompt_builder(remaining)

        script = None
        if self._script_provider is not None:
            script = self._script_provider()
            if not script:
                raise self._config_error(_MISSING_SCRIPT, request.model)

        instructions_file = None
        if self._instructions_file_provider is not None:
            instructions_file = self._instructions_file_provider()
            if instructions_file and not Path(instructions_file).is_file():
                raise self._config_error(_MISSING_INSTRUCTIONS, request.model)

        node = self._node_provider() if self._node_provider is not None else "node"
        workspace = (
            self._workspace_provider() if self._workspace_provider is not None else ""
        )
        command = tuple(
            self._command_builder(node, script, workspace, request.model, image_paths)
        )
        env = (
            dict(self._environment_builder())
            if self._environment_builder is not None
            else {}
        )
        reasoning_summary = (
            self._reasoning_summary_provider()
            if self._reasoning_summary_provider is not None
            else "auto"
        )
        prepared = {
            "prompt": prompt,
            "developer": developer,
            "image_paths": image_paths,
            "audio_paths": audio_paths,
            "instructions_file": instructions_file,
            "command": command,
            "env": env,
            "workspace": workspace,
            "reasoning_summary": reasoning_summary,
        }
        return prompt, instructions_file, prepared

    async def stream(self, request: ChatRequest) -> AsyncIterator[ChatChunk]:
        if is_cancelled(request.cancel_event):
            from ..errors import CancelledError

            raise CancelledError(
                "调用已取消",
                provider=self.provider_id,
                capability="chat",
                model=request.model,
            )

        metadata = request.metadata or {}
        image_parts = [
            part
            for message in request.messages
            for part in message.parts
            if part.kind == "image" and part.data
        ]
        temp: tempfile.TemporaryDirectory | None = None
        try:
            staged_images: tuple[str, ...] = ()
            if self._temp_workspace or image_parts:
                temp = tempfile.TemporaryDirectory(prefix="aionshome-sentinel-")
                if image_parts:
                    staged_images = self._write_image_parts(image_parts, temp.name)

            prompt, instructions_file, prepared = self._prepare(request)
            if temp is not None:
                prepared["workspace"] = temp.name
            if staged_images:
                prepared["image_paths"] = (
                    tuple(prepared["image_paths"]) + staged_images
                )
            cli_request = CliRequest(
                provider=self.provider_id,
                model=request.model,
                prompt=prompt,
                command=prepared["command"],
                env=prepared["env"],
                cwd=prepared["workspace"],
                image_paths=prepared["image_paths"],
                audio_paths=prepared["audio_paths"],
                developer_instructions=prepared["developer"],
                reasoning_summary=prepared["reasoning_summary"],
                cancel_event=request.cancel_event,
                metadata=request.metadata,
            )

            slot = (
                self._slot()
                if metadata.get("_cli_use_chat_slot", True)
                else nullcontext()
            )
            try:
                async with _timeout_scope(request.timeout):
                    async with slot:
                        if self._record_prompt is not None:
                            await self._record_prompt(
                                prompt,
                                instructions_file=instructions_file,
                                developer=prepared["developer"],
                                images=(
                                    *prepared["image_paths"],
                                    *prepared["audio_paths"],
                                ),
                            )
                        async for event in iter_validated_events(
                            self._transport, cli_request, provider=self.provider_id
                        ):
                            if event.kind == "text_delta" and event.text:
                                yield TextChunk(event.text)
                            elif event.kind == "reasoning_delta" and event.text:
                                yield ReasoningChunk(event.text)
                            elif event.kind == "usage":
                                usage = normalize_codex_usage(event.usage)
                                if not event.usage:
                                    yield ActivityChunk()
                                    continue
                                input_tokens = _as_int(usage["input_tokens"])
                                output_tokens = _as_int(usage["output_tokens"])
                                total_tokens = _as_int(
                                    usage["total_tokens"]
                                ) or (input_tokens + output_tokens)
                                yield UsageChunk(
                                    prompt_tokens=input_tokens,
                                    completion_tokens=output_tokens,
                                    total_tokens=total_tokens,
                                    raw=usage,
                                )
                            elif event.kind == "activity":
                                yield ActivityChunk()
            except TimeoutError as error:
                from ..errors import TimeoutError as ProviderTimeoutError

                raise ProviderTimeoutError(
                    f"CLI 调用超过 {request.timeout} 秒",
                    provider=self.provider_id,
                    capability="chat",
                    model=request.model,
                ) from error
        finally:
            if temp is not None:
                temp.cleanup()

    @staticmethod
    def _write_image_parts(parts: Sequence[Any], directory: str) -> tuple[str, ...]:
        paths: list[str] = []
        for index, part in enumerate(parts):
            suffix = mimetypes.guess_extension(part.mime_type or "") or ".jpg"
            path = Path(directory) / f"input_{index}{suffix}"
            path.write_bytes(part.data or b"")
            paths.append(str(path))
        return tuple(paths)
