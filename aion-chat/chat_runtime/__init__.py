"""Business-layer chat runtime.

This package owns the chat compatibility surface that used to live in the
former business module: entry points, request/attachment normalization, stream
mapping (think tags / CLI status / provider errors), Codex business assembly,
device context, sentinel vision, raw-response retention and the runtime
registry factory.

Importing :mod:`chat_runtime` performs no Codex/package-manager discovery, no raw-response
cleanup and no config snapshot.  The registry and ``_CODEX_SCRIPT`` resolve
lazily on first use.

Only the documented compatibility surface is re-exported here; helpers stay in
their defining sibling modules.
"""

from __future__ import annotations

import antigravity_acp
import antigravity_cli
from config import get_key
from providers import ChatMessage, ChatPart, ChatRequest, TextChunk
from stream_safety import StreamActivity

from .attachments import (
    _attachment_file_ref,
    _openai_input_audio,
    _resolve_attachment_path,
    build_gemini_contents,
    build_multimodal_messages,
    filter_audio_attachments_for_model,
    prepare_image_context_attachment,
)
from .codex import (
    _CODEX_CHAT_DEVELOPER_INSTRUCTIONS,
    _CODEX_CHAT_HOME,
    _CODEX_COMPANION_INSTRUCTIONS_FILE,
    _CODEX_HOME,
    _CODEX_SCRIPT,
    _CODEX_SENTINEL_INSTRUCTIONS,
    _CODEX_WORKSPACE,
    _acp_adapter_options,
    _apply_codex_usage_meta,
    _build_cli_prompt,
    _build_codex_chat_command,
    _build_codex_chat_environment,
    _build_codex_sentinel_command,
    _cli_chat_request,
    _codex_adapter_options,
    _codex_max_concurrency,
    _codex_reasoning_summary,
    _codex_semaphore,
    _codex_sentinel_adapter_options,
    _collect_cli_image_paths,
    _collect_cli_media_paths,
    _find_codex_script,
    _sentinel_prompt,
    _split_codex_chat_messages,
    model_chat_idle_timeout,
)
from .device_context import with_current_device_context
from .entrypoints import (
    _build_relay_request,
    _request_builder,
    _stream_ai_chunks,
    call_antigravity_acp,
    call_codex_cli,
    call_codex_sentinel,
    call_custom_openai,
    call_custom_openai_completion,
    call_gemini,
    call_vertex,
    simple_ai_call,
    stream_ai,
)
from .raw_responses import (
    MODEL_RAW_RESPONSE_DIR,
    MODEL_RAW_RESPONSE_RETENTION_SECONDS,
    _cleanup_model_raw_responses,
    _save_model_raw_response,
    cleanup_model_raw_responses,
)
from .registry import _runtime_registry
from .sentinel import _messages_have_images, _sentinel_describe_images
from .streaming import (
    CLI_STATUS_PREFIX,
    ThinkTagReasoningFilter,
    _filter_think_tags,
    _format_custom_openai_error,
    _format_gemini_error,
    _format_vertex_error,
    _map_chat_events,
    _stream_provider_chunks,
    extract_think_tag_reasoning,
)

__all__ = [
    # modules that legacy tests patch through the compatibility name
    "antigravity_acp",
    "antigravity_cli",
    "get_key",
    # provider contract names used by callers/tests
    "ChatMessage",
    "ChatPart",
    "ChatRequest",
    "TextChunk",
    "StreamActivity",
    # attachments / requests
    "build_gemini_contents",
    "build_multimodal_messages",
    "filter_audio_attachments_for_model",
    "prepare_image_context_attachment",
    "_attachment_file_ref",
    "_openai_input_audio",
    "_resolve_attachment_path",
    # stream mapping / think tags / errors
    "CLI_STATUS_PREFIX",
    "ThinkTagReasoningFilter",
    "extract_think_tag_reasoning",
    "_filter_think_tags",
    "_format_custom_openai_error",
    "_format_gemini_error",
    "_format_vertex_error",
    "_map_chat_events",
    "_stream_provider_chunks",
    # Codex / ACP business assembly
    "_CODEX_CHAT_DEVELOPER_INSTRUCTIONS",
    "_CODEX_CHAT_HOME",
    "_CODEX_COMPANION_INSTRUCTIONS_FILE",
    "_CODEX_HOME",
    "_CODEX_SCRIPT",
    "_CODEX_SENTINEL_INSTRUCTIONS",
    "_CODEX_WORKSPACE",
    "_acp_adapter_options",
    "_apply_codex_usage_meta",
    "_build_cli_prompt",
    "_build_codex_chat_command",
    "_build_codex_chat_environment",
    "_build_codex_sentinel_command",
    "_cli_chat_request",
    "_codex_adapter_options",
    "_codex_max_concurrency",
    "_codex_reasoning_summary",
    "_codex_semaphore",
    "_codex_sentinel_adapter_options",
    "_collect_cli_image_paths",
    "_collect_cli_media_paths",
    "_find_codex_script",
    "_sentinel_prompt",
    "_split_codex_chat_messages",
    "model_chat_idle_timeout",
    # device context / sentinel
    "with_current_device_context",
    "_messages_have_images",
    "_sentinel_describe_images",
    # raw responses
    "MODEL_RAW_RESPONSE_DIR",
    "MODEL_RAW_RESPONSE_RETENTION_SECONDS",
    "_cleanup_model_raw_responses",
    "_save_model_raw_response",
    "cleanup_model_raw_responses",
    # registry
    "_runtime_registry",
    # entry points
    "_build_relay_request",
    "_request_builder",
    "_stream_ai_chunks",
    "call_antigravity_acp",
    "call_codex_cli",
    "call_codex_sentinel",
    "call_custom_openai",
    "call_custom_openai_completion",
    "call_gemini",
    "call_vertex",
    "simple_ai_call",
    "stream_ai",
]
