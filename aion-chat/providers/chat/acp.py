"""Antigravity ACP chat adapter.

Persona stripping, attachment collection, audio capability gating and the
status line live here.  The priority gate, idle close and worker rotation stay
inside ``antigravity_acp`` itself; the Registry only sees the Chat contract.
"""

from __future__ import annotations

from typing import Any, AsyncIterator, Callable, Iterable, Mapping, Sequence

from ..cli import CliRequest, CliTransport
from ..errors import ConfigError
from .cli_common import (
    build_cli_prompt,
    collect_cli_media_paths,
    is_cancelled,
    iter_validated_events,
    raw_messages,
)
from .contracts import (
    ActivityChunk,
    ChatChunk,
    ChatRequest,
    ReasoningChunk,
    StatusChunk,
    TextChunk,
    UsageChunk,
)

__all__ = ["AcpChatProvider", "normalize_acp_usage"]

STATUS_REPLYING = "正在回复🚀…"


def normalize_acp_usage(usage: Mapping[str, Any] | None) -> dict[str, Any]:
    """Keep the ACP camelCase payload and add the legacy snake aliases."""
    data = dict(usage or {})
    return {
        **data,
        "input_tokens": data.get("inputTokens", data.get("input_tokens", 0)),
        "output_tokens": data.get("outputTokens", data.get("output_tokens", 0)),
        "total_tokens": data.get("totalTokens", data.get("total_tokens", 0)),
        "cached_input_tokens": data.get(
            "cachedReadTokens", data.get("cached_input_tokens", 0)
        ),
        "reasoning_output_tokens": data.get(
            "thoughtTokens", data.get("reasoning_output_tokens", 0)
        ),
    }


def _as_int(value: Any) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


class AcpChatProvider:
    provider_id = "antigravity_acp"
    capabilities = ("chat", "vision", "audio")

    def __init__(
        self,
        transport: CliTransport | Any,
        *,
        preflight: Callable[[], None] | None = None,
        persona_splitter: Callable[[Iterable[Mapping]], tuple[str, list]] | None = None,
        image_paths_collector: Callable[[Iterable[Mapping]], Sequence[str]] | None = None,
        audio_paths_collector: Callable[[Iterable[Mapping]], Sequence[str]] | None = None,
        prompt_builder: Callable[..., str] | None = None,
        audio_supported: Callable[[str], bool] | None = None,
        timeout_provider: Callable[[Mapping[str, Any]], float] | None = None,
    ) -> None:
        self._transport = transport
        self._preflight = preflight
        self._persona_splitter = persona_splitter or (
            lambda messages: ("", list(messages))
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
        self._prompt_builder = prompt_builder or (
            lambda messages, **kwargs: build_cli_prompt(
                messages, resolve_attachment=None, **kwargs
            )
        )
        self._audio_supported = audio_supported or (
            lambda model: model.startswith("gemini-")
        )
        self._timeout_provider = timeout_provider

    def _prepare(self, request: ChatRequest) -> tuple[str, str, list, list, list, list]:
        raw = raw_messages(request)
        system_identity, stripped = self._persona_splitter(raw)
        stripped = list(stripped)
        image_paths = list(self._image_paths_collector(stripped))
        audio_paths = (
            list(self._audio_paths_collector(stripped))
            if self._audio_supported(request.model)
            else []
        )

        prompt_messages = []
        for message in stripped:
            paths = self._image_paths_collector([message]) if image_paths else ()
            if paths:
                labels = "、".join(
                    f"图片{image_paths.index(path) + 1}" for path in paths
                )
                message = {
                    **message,
                    "content": f"{message.get('content') or ''}\n（图片附件：{labels}）",
                }
            paths = self._audio_paths_collector([message]) if audio_paths else ()
            if paths:
                labels = "、".join(
                    f"音频{audio_paths.index(path) + 1}" for path in paths
                )
                message = {
                    **message,
                    "content": f"{message.get('content') or ''}\n（语音附件：{labels}）",
                }
            prompt_messages.append(message)

        prompt = self._prompt_builder(
            prompt_messages, include_image_refs=False, include_audio_refs=False
        )
        return prompt, system_identity, stripped, image_paths, audio_paths, prompt_messages

    async def stream(self, request: ChatRequest) -> AsyncIterator[ChatChunk]:
        if is_cancelled(request.cancel_event):
            from ..errors import CancelledError

            raise CancelledError(
                "调用已取消",
                provider=self.provider_id,
                capability="chat",
                model=request.model,
            )

        yield StatusChunk(STATUS_REPLYING)

        prompt, system_identity, _stripped, image_paths, audio_paths, _ = self._prepare(
            request
        )

        if self._preflight is not None:
            try:
                self._preflight()
            except Exception as exc:
                raise ConfigError(
                    str(exc) or type(exc).__name__,
                    provider=self.provider_id,
                    capability="chat",
                    model=request.model,
                ) from exc

        if self._timeout_provider is not None:
            timeout = self._timeout_provider(dict(request.metadata or {}))
        else:
            timeout = request.timeout if request.timeout is not None else 600.0

        cli_request = CliRequest(
            provider=self.provider_id,
            model=request.model,
            prompt=prompt,
            image_paths=tuple(image_paths),
            audio_paths=tuple(audio_paths),
            timeout=float(timeout),
            system_identity=system_identity,
            cancel_event=request.cancel_event,
            metadata=request.metadata,
        )

        async for event in iter_validated_events(
            self._transport, cli_request, provider=self.provider_id
        ):
            if event.kind == "text_delta" and event.text:
                yield TextChunk(event.text)
            elif event.kind == "reasoning_delta" and event.text:
                yield ReasoningChunk(event.text)
            elif event.kind == "usage":
                usage = normalize_acp_usage(event.usage)
                if not event.usage:
                    yield ActivityChunk()
                    continue
                input_tokens = _as_int(usage["input_tokens"])
                output_tokens = _as_int(usage["output_tokens"])
                total_tokens = _as_int(usage["total_tokens"]) or (
                    input_tokens + output_tokens
                )
                yield UsageChunk(
                    prompt_tokens=input_tokens,
                    completion_tokens=output_tokens,
                    total_tokens=total_tokens,
                    raw=usage,
                )
            else:
                yield ActivityChunk()
