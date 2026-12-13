"""Codex App Server image adapter.

The adapter owns the subscription route's protocol shape: the image-only Codex
command, the reference-copy compression hand-off, the process-wide two-photo
concurrency limit and the ``105s`` backup attempt where the first success wins.

Environment concerns (command and environment builders, the selected CLI
script, reference compression, concurrency slots, timeouts) are injectable so
tests can drive the adapter through a fake :class:`~providers.cli.CliTransport`
without starting Codex.  Defaults import the legacy CLI module lazily; this
module never imports ``config`` at import time.
"""

from __future__ import annotations

import asyncio
import base64
import tempfile
from contextlib import aclosing
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from ..cli import CliRequest, CliTransport, CliTransportError
from ..errors import (
    ConfigError,
    ProviderError,
    TimeoutError as ProviderTimeoutError,
    UpstreamError,
)
from .base import BaseImageProvider
from .contracts import ImageCapabilities, ImageRequest, ImageResult, ProgressCallback

__all__ = [
    "CodexImageProvider",
    "CODEX_IMAGE_AGENT",
    "CODEX_IMAGE_MODEL",
    "CODEX_IMAGE_TIMEOUT",
    "CODEX_IMAGE_BACKUP_DELAY",
]

CODEX_IMAGE_AGENT = "gpt-6.1-sol"
CODEX_IMAGE_MODEL = "codex/image-generation"
CODEX_IMAGE_TIMEOUT = 210.0
CODEX_IMAGE_BACKUP_DELAY = 105.0
MAX_CONCURRENCY = 2

_CODEX_IMAGE_CAPABILITIES = ImageCapabilities(
    provider_id="codex",
    output_formats=("png",),
    supports_gif=False,
    max_references=None,
)

_IMAGE_PROMPT_HEADER = "请使用内置生图工具生成一张图片。"
_USER_REFERENCE_CONSTRAINT = (
    "人物参考照片仅约束各自人物的外貌；附带的用户参考图按其标注的参考重点执行。"
    "只画场景要求的出场人物。"
)
_CHARACTER_CONSTRAINT = (
    "参考照片仅约束各自人物的外貌；服饰、场景、动作按下方要求。只画场景要求的出场人物。"
)


def _legacy():
    """Import the CLI composition module on demand (never at package import)."""
    import codex_image_gen

    return codex_image_gen


def _default_integration_enabled(name: str) -> bool:
    """Safe default for direct adapter construction.

    Production composition always injects the integration probe (the registry
    reads its config snapshot; business shims pass ``config.integration_enabled``).
    ``providers`` must never import ``config``, so an uninjected adapter cannot
    know the switch and does not silently enable the integration.
    """
    return False


def _default_script_provider() -> str | None:
    return _legacy()._CODEX_SCRIPT


def _default_command_builder(workspace: str, use_http: bool) -> Sequence[str]:
    return _legacy().image_command(workspace, use_http=use_http)


def _default_environment_builder() -> Mapping[str, str]:
    return _legacy()._build_codex_chat_environment()


def _default_workspace_provider(env: Mapping[str, str]) -> str:
    return str(env.get("CODEX_HOME") or "")


def _default_reference_preparer(paths: Sequence[str], directory: str):
    return _legacy()._prepare_reference_paths(paths, directory)


def _default_semaphore_factory():
    return _legacy()._photo_slots(asyncio.get_running_loop())


def _default_value(name: str) -> Any:
    return getattr(_legacy(), name)


def _image_mime_type(data: bytes) -> str:
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return "image/png"


class CodexImageProvider(BaseImageProvider):
    provider_id = "codex"
    capabilities = _CODEX_IMAGE_CAPABILITIES

    def __init__(
        self,
        transport: CliTransport | Any,
        *,
        integration_enabled: Callable[[str], bool] | None = None,
        script_provider: Callable[[], str | None] | None = None,
        command_builder: Callable[[str, bool], Sequence[str]] | None = None,
        environment_builder: Callable[[], Mapping[str, str]] | None = None,
        workspace_provider: Callable[[Mapping[str, str]], str] | None = None,
        reference_preparer: Callable[[Sequence[str], str], Any] | None = None,
        semaphore_factory: Callable[[], Any] | None = None,
        model_provider: Callable[[], str] | None = None,
        agent_provider: Callable[[], str] | None = None,
        timeout_provider: Callable[[], float] | None = None,
        backup_delay_provider: Callable[[], float] | None = None,
        max_concurrency: int | None = None,
    ) -> None:
        super().__init__()
        self._transport = transport
        self._integration_enabled = integration_enabled or _default_integration_enabled
        self._script_provider = script_provider or _default_script_provider
        self._command_builder = command_builder or _default_command_builder
        self._environment_builder = environment_builder or _default_environment_builder
        self._workspace_provider = workspace_provider or _default_workspace_provider
        self._reference_preparer = reference_preparer or _default_reference_preparer
        self._semaphore_factory = semaphore_factory or _default_semaphore_factory
        self._model_provider = model_provider or (lambda: _default_value("CODEX_IMAGE_MODEL"))
        self._agent_provider = agent_provider or (lambda: _default_value("CODEX_IMAGE_AGENT"))
        self._timeout_provider = timeout_provider or (
            lambda: float(_default_value("CODEX_IMAGE_TIMEOUT"))
        )
        self._backup_delay_provider = backup_delay_provider or (
            lambda: float(_default_value("CODEX_IMAGE_BACKUP_DELAY"))
        )
        self._max_concurrency = max_concurrency or MAX_CONCURRENCY

    # ── prompt / protocol shaping ─────────────────────────────
    @staticmethod
    def build_prompt(request: ImageRequest) -> str:
        labels = [ref.label_indexed for ref in request.references if ref.label_indexed]
        constraint = (
            _USER_REFERENCE_CONSTRAINT
            if any(ref.kind == "user_ref" for ref in request.references)
            else _CHARACTER_CONSTRAINT
        )
        return "\n".join([_IMAGE_PROMPT_HEADER, *labels, constraint, request.prompt])

    def _config_error(self, message: str, code: str, model: str) -> ConfigError:
        return ConfigError(
            message,
            provider=self.provider_id,
            capability=self.capability,
            model=model,
            code=code,
        )

    async def _emit(self, progress: ProgressCallback | None, payload: Mapping[str, Any]) -> None:
        if progress is None:
            return
        maybe = progress(dict(payload))
        if hasattr(maybe, "__await__"):
            await maybe

    # ── generation ────────────────────────────────────────────
    async def generate(
        self,
        request: ImageRequest,
        progress: ProgressCallback | None = None,
    ) -> ImageResult:
        self._validate_request(request)
        model = request.model or self._model_provider()
        if not self._integration_enabled("codex_image"):
            raise self._config_error("Codex 生图集成未开启", "not_enabled", model)

        script = self._script_provider()
        if not script:
            raise self._config_error(
                "未找到 Codex CLI，请检查 Connor-Codex/node_modules/@openai/codex 是否已安装",
                "missing_cli",
                model,
            )

        env = dict(self._environment_builder() or {})
        # Never inherit an API key into this subscription-only route.
        env.pop("OPENAI_API_KEY", None)
        env.pop("CODEX_API_KEY", None)
        workspace = str(self._workspace_provider(env) or "")
        if not workspace or not Path(workspace).is_dir():
            raise self._config_error("缺少 Codex 登录目录", "missing_login", model)

        try:
            paths = [
                str(Path(reference.path).resolve(strict=True))
                for reference in request.references
            ]
        except OSError as exc:
            raise UpstreamError(
                "参考图读取失败",
                provider=self.provider_id,
                capability=self.capability,
                model=model,
                detail=type(exc).__name__,
                code="reference_missing",
            ) from None

        prompt = self.build_prompt(request)
        agent = self._agent_provider()
        timeout = float(request.timeout or self._timeout_provider())
        backup_delay = float(self._backup_delay_provider())
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout

        with tempfile.TemporaryDirectory(prefix="aionshome-image-refs-") as directory:
            try:
                async with asyncio.timeout_at(deadline), self._semaphore_factory():
                    prepared = self._reference_preparer(paths, directory)
                    if hasattr(prepared, "__await__"):
                        prepared = await prepared
                    data = await self._generate_with_backup(
                        env,
                        workspace,
                        prompt,
                        list(prepared),
                        agent=agent,
                        backup_delay=backup_delay,
                        progress=progress,
                    )
            except asyncio.TimeoutError:
                raise ProviderTimeoutError(
                    "Codex 生图请求超时",
                    provider=self.provider_id,
                    capability=self.capability,
                    model=model,
                    detail="TimeoutError",
                ) from None
            except (asyncio.CancelledError, GeneratorExit):
                raise
            except ProviderError:
                raise
            except CliTransportError as exc:
                if exc.category == "config":
                    raise self._config_error(str(exc), exc.code or "config", model) from exc
                raise UpstreamError(
                    str(exc) or "Codex 生图失败",
                    provider=self.provider_id,
                    capability=self.capability,
                    model=model,
                    detail=type(exc).__name__,
                    code=exc.code,
                ) from exc

        return ImageResult(
            data=data,
            mime_type=_image_mime_type(data),
            output_format="png",
            model=model,
            metadata={"model": model, "agent_model": agent},
        )

    async def _generate_with_backup(
        self,
        env: Mapping[str, str],
        workspace: str,
        prompt: str,
        paths: list[str],
        *,
        agent: str,
        backup_delay: float,
        progress: ProgressCallback | None,
    ) -> bytes:
        first = asyncio.create_task(
            self._read_attempt(
                1, env, workspace, prompt, paths, agent=agent, progress=progress
            )
        )
        attempts = [first]
        try:
            done, _ = await asyncio.wait({first}, timeout=backup_delay)
            if done:
                error = first.exception()
                if error is None:
                    return first.result()
                if not self._is_disconnected(error):
                    raise error
                # A broken first connection switches immediately, without
                # waiting for the normal backup delay.
            attempts.append(
                asyncio.create_task(
                    self._read_attempt(
                        2, env, workspace, prompt, paths, agent=agent, progress=progress
                    )
                )
            )
            # A failed peer must not discard a picture still in flight.
            first_error: BaseException | None = None
            pending = set(attempts)
            while pending:
                done, pending = await asyncio.wait(
                    pending, return_when=asyncio.FIRST_COMPLETED
                )
                for task in done:
                    if task.exception() is None:
                        return task.result()
                    if task is first:
                        first_error = task.exception()
            if first_error is not None:
                raise first_error
            return first.result()  # pragma: no cover - both failed above
        finally:
            for task in attempts:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*attempts, return_exceptions=True)

    async def _read_attempt(
        self,
        number: int,
        env: Mapping[str, str],
        workspace: str,
        prompt: str,
        paths: list[str],
        *,
        agent: str,
        progress: ProgressCallback | None,
    ) -> bytes:
        command = tuple(self._command_builder(workspace, number == 1))
        if not command:
            raise self._config_error(
                "Codex 生图命令无效", "missing_protocol", agent
            )
        await self._emit(progress, {"type": "attempt", "attempt": number})
        cli_request = CliRequest(
            provider="codex_image",
            model=agent,
            prompt=prompt,
            command=command,
            env=dict(env),
            cwd=workspace,
            image_paths=tuple(paths),
            reasoning_summary="none",
            image_results=True,
            metadata={"image_results": True, "attempt": number},
        )
        async with aclosing(self._transport.stream(cli_request)) as events:
            return await self._read_image(events, workspace, agent, progress)

    async def _read_image(
        self,
        events,
        workspace: str,
        agent: str,
        progress: ProgressCallback | None,
    ) -> bytes:
        explanation = ""
        async for event in events:
            if event.kind == "text_delta":
                explanation = (explanation + event.text)[:1000]
            elif event.kind == "image_started":
                await self._emit(progress, {"type": "image_started"})
            elif event.kind == "image":
                item = dict(event.image or {})
                status = item.get("status")
                failure = item.get("failure")
                if status != "completed" or failure:
                    detail = (
                        _json_detail(failure)
                        if isinstance(failure, dict)
                        else str(failure or status or "")
                    )
                    raise UpstreamError(
                        "Codex 生图未完成：" + detail[:500],
                        provider=self.provider_id,
                        capability=self.capability,
                        model=agent,
                        code="image_failed",
                    )
                if item.get("result"):
                    try:
                        return base64.b64decode(item["result"], validate=True)
                    except (ValueError, TypeError):
                        raise UpstreamError(
                            "Codex 返回的图片数据无效",
                            provider=self.provider_id,
                            capability=self.capability,
                            model=agent,
                            code="bad_response",
                        ) from None
                if item.get("savedPath"):
                    try:
                        path = Path(item["savedPath"]).resolve(strict=True)
                        generated_root = (Path(workspace).resolve() / "generated_images")
                        if not path.is_relative_to(generated_root):
                            raise ValueError("outside generated_images")
                        data = path.read_bytes()
                    except (OSError, ValueError):
                        raise UpstreamError(
                            "Codex 返回了非生图目录的文件",
                            provider=self.provider_id,
                            capability=self.capability,
                            model=agent,
                            code="bad_response",
                        ) from None
                    if data:
                        return data
            elif event.kind == "exit" and event.exit_code not in (None, 0):
                raise UpstreamError(
                    event.error or f"Codex 进程异常退出（退出码 {event.exit_code}）",
                    provider=self.provider_id,
                    capability=self.capability,
                    model=agent,
                    code="exit",
                )
        raise UpstreamError(
            "Codex 未返回生成图片" + (f"：{explanation}" if explanation else ""),
            provider=self.provider_id,
            capability=self.capability,
            model=agent,
            detail=explanation,
            code="no_image",
        )

    @staticmethod
    def _is_disconnected(error: BaseException) -> bool:
        seen: set[int] = set()
        current: BaseException | None = error
        while current is not None and id(current) not in seen:
            seen.add(id(current))
            if isinstance(current, (ConnectionError, TimeoutError)):
                return True
            message = str(current).lower()
            if "stream disconnected" in message or "connection reset" in message:
                return True
            current = current.__cause__ or current.__context__
        return False


def _json_detail(value: Any) -> str:
    import json

    try:
        return json.dumps(value, ensure_ascii=False)
    except (TypeError, ValueError):
        return str(value)
