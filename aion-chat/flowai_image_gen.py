"""Flow AI image generation: thin compatibility/album shim.

The authenticated FlowWall session, upload/download transport and polling live
in :mod:`providers.image.flowai_session`; this module keeps the legacy names,
the album sink and the ``ValueError``/``TimeoutError`` surface.
"""
import asyncio

from album import save_generated_image
from config import integration_enabled, validate_flowai_model
from providers.errors import ProviderError, TimeoutError as ProviderTimeoutError
from providers.image.flowai_session import (
    FLARE,
    REFERENCE_LIMITS,
    _download_image,
    _flow_session,
    _upload_references,
    flowai_image_event_stream,
)

__all__ = [
    "FLARE",
    "REFERENCE_LIMITS",
    "_download_image",
    "_flow_session",
    "_upload_references",
    "build_flowai_image_adapter",
    "flowai_image_event_stream",
    "generate_flowai_image",
]


def build_flowai_image_adapter(transport=None):
    """Compose the provider adapter over the providers-layer event stream."""
    from providers.cli import CliTransport
    from providers.image.flowai import FlowAIImageProvider

    return FlowAIImageProvider(
        transport or CliTransport(flowai_image_event_stream),
        integration_enabled=integration_enabled,
    )


def _legacy_error(exc):
    if isinstance(exc, ProviderTimeoutError):
        return TimeoutError(str(exc) or "Flow AI 生图请求超时")
    if isinstance(exc, ProviderError):
        return ValueError(str(exc) or "Flow AI 生图失败")
    return exc


async def generate_flowai_image(
    prompt,
    is_selfie,
    source_identity,
    *,
    model,
    references=None,
    flow_job_id=None,
    on_flow_job=None,
):
    if not integration_enabled("flowwall_image"):
        raise ValueError("FlowWall 生图集成未开启")
    if not flow_job_id:
        model = validate_flowai_model(model)
    from image_gen import _prepare_cli_image_references
    from providers.image.contracts import ImageRequest

    prepared, reference_bytes = _prepare_cli_image_references(
        is_selfie, source_identity, references
    )
    request = ImageRequest(
        prompt=prompt,
        model=model,
        is_selfie=is_selfie,
        references=prepared,
        metadata={"flow_job_id": flow_job_id, "on_flow_job": on_flow_job},
    )
    try:
        result = await build_flowai_image_adapter().generate(request)
    except (asyncio.CancelledError, GeneratorExit):
        raise
    except Exception as exc:
        raise _legacy_error(exc) from None
    return await save_generated_image(
        result.data,
        prompt=prompt,
        model=f"flowai/{model}",
        actor=source_identity,
        kind="selfie" if is_selfie else "draw",
        reference_bytes=reference_bytes,
    )
