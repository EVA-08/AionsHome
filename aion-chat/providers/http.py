"""Shared HTTP transport for provider adapters.

One implementation of URL normalization, timeouts, bounded retries (honoring
``Retry-After``) and SSE line parsing.  Retries stop as soon as the first data
byte has been read, so a half-open stream can never duplicate visible output.

Logging is intentionally minimal: never the URL (it may carry ``?key=...``),
never headers, never bodies.
"""

from __future__ import annotations

import asyncio
import json
import json as _json
import logging
import re
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any, AsyncIterator, Callable, Mapping

import httpx

from .errors import (
    ProviderError,
    TimeoutError as ProviderTimeoutError,
    UpstreamError,
    error_for_status,
    redact,
)

__all__ = ["HttpJsonClient", "normalize_url", "sse_data"]

log = logging.getLogger("providers.http")

_DEFAULT_MAX_RETRIES = 2
_DEFAULT_TIMEOUT = 300.0
_RETRY_STATUSES = frozenset({429, 500, 502, 503, 504})


def normalize_url(base_url: str, endpoint: str = "/chat/completions") -> str:
    """Normalize a provider base URL exactly once.

    ``base_url`` may already contain the concrete endpoint, stop at the
    version segment (append only the path), or be a bare origin (append
    ``/v1`` plus the path).
    """
    base = (base_url or "").strip().rstrip("/")
    if not base:
        return ""
    path = "/" + endpoint.strip("/")
    if base.endswith(path):
        return base
    if base.endswith("/v1"):
        return f"{base}{path}"
    return f"{base}/v1{path}"


def sse_data(line: str) -> str | None:
    """Return the payload of one SSE ``data:`` line, or ``None``."""
    if not line.startswith("data:"):
        return None
    return line[5:].lstrip(" ")


def _retry_after_seconds(value: str | None) -> float | None:
    if not value:
        return None
    text = value.strip()
    try:
        return max(0.0, float(text))
    except ValueError:
        pass
    try:
        when = parsedate_to_datetime(text)
        if when.tzinfo is None:
            when = when.replace(tzinfo=timezone.utc)
        return max(0.0, (when - datetime.now(timezone.utc)).total_seconds())
    except (TypeError, ValueError):
        return None


def _header(response: Any, name: str) -> str | None:
    try:
        value = response.headers.get(name)
    except Exception:  # pragma: no cover - defensive for injected fakes
        return None
    return value if isinstance(value, str) else None


def _body_bytes(response: Any) -> bytes:
    body = getattr(response, "content", b"")
    if isinstance(body, (bytes, bytearray)):
        return bytes(body)
    return b""


def _detail_from_body(body: bytes, secret: str) -> str:
    text = (body or b"").decode("utf-8", errors="replace")
    try:
        payload = json.loads(text)
        message = payload.get("error", {}).get("message") if isinstance(payload, dict) else None
        if isinstance(message, str) and message.strip():
            text = message
    except (ValueError, AttributeError):
        pass
    return redact(text, secret)


_SAFE_CODE = re.compile(r"[a-z][a-z0-9_]{0,79}")


def _error_code_from_body(body: bytes) -> str:
    """Return a safe upstream error code (``moderation_blocked`` etc.)."""
    try:
        payload = json.loads((body or b"").decode("utf-8", errors="replace"))
    except (ValueError, UnicodeDecodeError):
        return ""
    error = payload.get("error") if isinstance(payload, dict) else None
    if not isinstance(error, dict):
        return ""
    for key in ("code", "type"):
        value = error.get(key)
        if isinstance(value, str) and _SAFE_CODE.fullmatch(value.strip()):
            return value.strip()
    return ""


def _is_cancelled(cancel_event: Any) -> bool:
    return bool(cancel_event is not None and getattr(cancel_event, "is_set", lambda: False)())


class HttpJsonClient:
    """Async HTTP/SSE helper shared by all HTTP adapters.

    The client is intentionally per-request: creating an ``httpx.AsyncClient``
    at call time means tests can patch the transport (or ``httpx.AsyncClient``)
    without a stale client surviving between calls.  ``aclose`` exists for the
    application lifecycle contract.
    """

    def __init__(
        self,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        timeout: float = _DEFAULT_TIMEOUT,
        max_retries: int = _DEFAULT_MAX_RETRIES,
        backoff_base: float = 0.25,
        backoff_max: float = 2.0,
        sleep: Callable[[float], Any] | None = None,
        retry_statuses: frozenset[int] = _RETRY_STATUSES,
        client: httpx.AsyncClient | None = None,
        proxy: str | None = None,
        on_stream: Callable[[Any], Any] | None = None,
    ) -> None:
        self._transport = transport
        self._proxy = proxy or None
        self._default_timeout = timeout
        self._max_retries = max(0, int(max_retries))
        self._backoff_base = max(0.0, float(backoff_base))
        self._backoff_max = max(0.0, float(backoff_max))
        self._sleep = sleep or asyncio.sleep
        self._retry_statuses = retry_statuses
        self._closed = False
        # Optional long-lived client (embedding keeps one per event loop).
        # Its owner is responsible for closing it.
        self._shared_client = client
        # Business-side lifecycle hook (e.g. generation_control.own_stream).
        # Injected so providers never import a business module.
        self._on_stream = on_stream

    async def aclose(self) -> None:
        """Mark the client closed for the application lifecycle."""
        self._closed = True

    def make_client(self, timeout: float | None = None) -> httpx.AsyncClient:
        """Create a client for one call (shared timeout/transport setup)."""
        return self._make_client(timeout)

    def _make_client(self, timeout: float | None) -> httpx.AsyncClient:
        kwargs: dict[str, Any] = {
            "timeout": self._default_timeout if timeout is None else timeout,
        }
        if self._transport is not None:
            # An injected transport is authoritative (tests and fake
            # backends); never let a system proxy bypass it.
            kwargs["transport"] = self._transport
        elif self._proxy is not None:
            # Windows desktop proxies can live in Internet Settings rather
            # than environment variables; the composition layer resolves one.
            kwargs["proxy"] = self._proxy
        return httpx.AsyncClient(**kwargs)

    def classify_response(
        self,
        status_code: int,
        content: bytes = b"",
        headers: Mapping[str, str] | None = None,
        *,
        secret: str = "",
        provider: str = "",
        capability: str = "",
        model: str = "",
    ) -> ProviderError:
        """Map an HTTP response to the normalized provider error class."""
        detail = _detail_from_body(content, secret)
        retry_after = _retry_after_seconds((headers or {}).get("retry-after"))
        error = error_for_status(
            status_code,
            detail=detail,
            retry_after=retry_after,
            provider=provider,
            capability=capability,
            model=model,
        )
        code = _error_code_from_body(content)
        if code:
            error.code = code
        return error

    def _delay(self, attempt: int, retry_after: float | None) -> float:
        if retry_after is not None:
            return max(0.0, retry_after)
        return min(self._backoff_max, self._backoff_base * (2 ** attempt))

    def _guard_cancel(self, cancel_event: Any, *, provider: str, capability: str, model: str) -> None:
        if _is_cancelled(cancel_event):
            from .errors import CancelledError

            raise CancelledError(
                "调用已取消", provider=provider, capability=capability, model=model
            )

    async def post(
        self,
        method: str,
        url: str,
        *,
        headers: Mapping[str, str] | None = None,
        json: Any = None,
        data: Any = None,
        files: Any = None,
        timeout: float | None = None,
        cancel_event: Any = None,
        provider: str = "",
        capability: str = "",
        model: str = "",
        secret: str = "",
    ) -> httpx.Response:
        """One non-streaming request with normalized error mapping.

        Used by multipart/JSON capabilities (ASR, TTS, embedding, search).
        Deliberately does not retry: the caller's capability decides whether a
        repeated request is safe.
        """
        self._guard_cancel(
            cancel_event, provider=provider, capability=capability, model=model
        )
        try:
            async with self._make_client(timeout) as client:
                response = await client.post(
                    url,
                    headers=headers,
                    json=json,
                    data=data,
                    files=files,
                )
        except ProviderError:
            raise
        except httpx.TimeoutException as exc:
            raise ProviderTimeoutError(
                "Provider 请求超时",
                provider=provider,
                capability=capability,
                model=model,
                detail=redact(type(exc).__name__, secret),
            ) from None
        except httpx.HTTPError as exc:
            raise UpstreamError(
                "Provider 上游连接失败",
                provider=provider,
                capability=capability,
                model=model,
                detail=redact(type(exc).__name__, secret),
            ) from None

        if response.status_code != 200:
            body = await response.aread()
            raise self.classify_response(
                response.status_code,
                body,
                response.headers,
                secret=secret,
                provider=provider,
                capability=capability,
                model=model,
            )
        return response

    async def _send(
        self,
        method: str,
        url: str,
        *,
        headers: Mapping[str, str] | None,
        json: Any,
        timeout: float | None,
    ) -> httpx.Response:
        is_post = method.upper() == "POST"

        def send(client: httpx.AsyncClient, **kwargs: Any) -> Any:
            # POST uses ``client.post`` so fake clients implementing only that
            # method keep working; keep the generic path for other verbs.
            if is_post:
                return client.post(url, headers=headers, json=json, **kwargs)
            return client.request(method, url, headers=headers, json=json, **kwargs)

        if self._shared_client is not None:
            kwargs: dict[str, Any] = {}
            if timeout is not None:
                kwargs["timeout"] = timeout
                async with asyncio.timeout(timeout):
                    return await send(self._shared_client, **kwargs)
            return await send(self._shared_client, **kwargs)
        async with self._make_client(timeout) as client:
            if timeout is not None:
                # MockTransport and some adapters do not enforce httpx
                # timeouts, so apply the caller's deadline explicitly.
                async with asyncio.timeout(timeout):
                    return await send(client)
            return await send(client)

    async def post_json(
        self,
        url: str,
        *,
        method: str = "POST",
        headers: Mapping[str, str] | None = None,
        json: Any = None,
        timeout: float | None = None,
        cancel_event: Any = None,
        provider: str = "",
        capability: str = "",
        model: str = "",
        retryable: bool = True,
        secret: str = "",
    ) -> Any:
        """Perform one JSON request with the shared retry/error policy.

        Errors are normalized exactly like :meth:`iter_sse`; retries only
        happen before a response has been accepted, so a non-idempotent
        request is never replayed after it succeeded once.  An injected
        ``client`` is reused across calls and never closed here.
        """
        attempt = 0
        while True:
            self._guard_cancel(
                cancel_event, provider=provider, capability=capability, model=model
            )
            try:
                response = await self._send(
                    method, url, headers=headers, json=json, timeout=timeout
                )
                body = await response.aread()
                self._guard_cancel(
                    cancel_event, provider=provider, capability=capability, model=model
                )
                if response.status_code != 200:
                    detail = _detail_from_body(body, secret)
                    retry_after = _retry_after_seconds(
                        getattr(response, "headers", {}).get("retry-after")
                    )
                    if (
                        retryable
                        and attempt < self._max_retries
                        and response.status_code in self._retry_statuses
                    ):
                        log.info(
                            "provider retry provider=%s capability=%s status=%s attempt=%s",
                            provider, capability, response.status_code, attempt + 1,
                        )
                        await self._sleep(self._delay(attempt, retry_after))
                        attempt += 1
                        continue
                    error = error_for_status(
                        response.status_code,
                        detail=detail,
                        retry_after=retry_after,
                        provider=provider,
                        capability=capability,
                        model=model,
                        raw_body=redact(
                            (body or b"").decode("utf-8", errors="replace"), secret
                        ),
                    )
                    code = _error_code_from_body(body)
                    if code:
                        error.code = code
                    raise error
                try:
                    return _json.loads(body or b"")
                except (TypeError, ValueError):
                    raise UpstreamError(
                        "Provider 返回内容无法解析",
                        provider=provider,
                        capability=capability,
                        model=model,
                        detail=redact(
                            (body or b"").decode("utf-8", errors="replace"), secret
                        ),
                        code="invalid_json",
                        retryable=False,
                    ) from None

            except ProviderError:
                raise
            except asyncio.TimeoutError:
                if retryable and attempt < self._max_retries:
                    await self._sleep(self._delay(attempt, None))
                    attempt += 1
                    continue
                raise ProviderTimeoutError(
                    "Provider 请求超时",
                    provider=provider,
                    capability=capability,
                    model=model,
                    detail="request deadline exceeded",
                ) from None
            except httpx.TimeoutException as exc:
                if retryable and attempt < self._max_retries:
                    log.info(
                        "provider timeout retry provider=%s capability=%s attempt=%s",
                        provider, capability, attempt + 1,
                    )
                    await self._sleep(self._delay(attempt, None))
                    attempt += 1
                    continue
                raise ProviderTimeoutError(
                    "Provider 请求超时",
                    provider=provider,
                    capability=capability,
                    model=model,
                    detail=redact(type(exc).__name__, secret),
                ) from None
            except httpx.HTTPError as exc:
                if retryable and attempt < self._max_retries:
                    log.info(
                        "provider transport retry provider=%s capability=%s attempt=%s",
                        provider, capability, attempt + 1,
                    )
                    await self._sleep(self._delay(attempt, None))
                    attempt += 1
                    continue
                raise UpstreamError(
                    "Provider 上游连接失败",
                    provider=provider,
                    capability=capability,
                    model=model,
                    detail=redact(type(exc).__name__, secret),
                ) from None
            except RuntimeError as exc:
                # A shared client closed underneath an in-flight call.
                raise UpstreamError(
                    "Provider 客户端已关闭",
                    provider=provider,
                    capability=capability,
                    model=model,
                    detail=redact(type(exc).__name__, secret),
                ) from None

    async def request(
        self,
        method: str,
        url: str,
        *,
        headers: Mapping[str, str] | None = None,
        params: Mapping[str, Any] | None = None,
        json: Any = None,
        data: Any = None,
        timeout: float | None = None,
        cancel_event: Any = None,
        provider: str = "",
        capability: str = "",
        model: str = "",
        secret: str = "",
        retryable: bool = False,
        max_retries: int | None = None,
        retry_statuses: frozenset[int] | None = None,
        follow_redirects: bool = False,
    ) -> httpx.Response:
        """Perform one non-streaming request and map failures.

        Unlike :meth:`iter_sse` this never inspects the body: binary audio and
        JSON payloads both come back as the raw ``httpx.Response``.  Retries
        are opt-in per call because providers such as ElevenLabs bill a lost
        response and must never replay a synthesis.  Only the HTTP arguments a
        verb accepts are forwarded, so ``GET`` (voice catalogs, downloads)
        works alongside ``POST``.
        """
        retries = self._max_retries if max_retries is None else max(0, int(max_retries))
        statuses = self._retry_statuses if retry_statuses is None else frozenset(retry_statuses)
        attempt = 0
        while True:
            self._guard_cancel(
                cancel_event, provider=provider, capability=capability, model=model
            )
            try:
                async with self._make_client(timeout) as client:
                    verb = getattr(client, method.lower())
                    kwargs: dict[str, Any] = {}
                    if headers is not None:
                        kwargs["headers"] = headers
                    if params is not None:
                        kwargs["params"] = params
                    if json is not None:
                        kwargs["json"] = json
                    if data is not None:
                        kwargs["data"] = data
                    if follow_redirects:
                        kwargs["follow_redirects"] = True
                    response = await verb(url, **kwargs)
                    if response.status_code != 200:
                        retry_after = _retry_after_seconds(_header(response, "retry-after"))
                        if (
                            retryable
                            and attempt < retries
                            and response.status_code in statuses
                        ):
                            log.info(
                                "provider retry provider=%s capability=%s status=%s attempt=%s",
                                provider, capability, response.status_code, attempt + 1,
                            )
                            await self._sleep(self._delay(attempt, retry_after))
                            attempt += 1
                            continue
                        detail = _detail_from_body(_body_bytes(response), secret)
                        raise error_for_status(
                            response.status_code,
                            detail=detail,
                            retry_after=retry_after,
                            provider=provider,
                            capability=capability,
                            model=model,
                        )
                    return response
            except ProviderError:
                raise
            except httpx.TimeoutException as exc:
                if retryable and attempt < retries:
                    log.info(
                        "provider timeout retry provider=%s capability=%s attempt=%s",
                        provider, capability, attempt + 1,
                    )
                    await self._sleep(self._delay(attempt, None))
                    attempt += 1
                    continue
                raise ProviderTimeoutError(
                    "Provider 请求超时",
                    provider=provider,
                    capability=capability,
                    model=model,
                    detail=redact(type(exc).__name__, secret),
                ) from None
            except httpx.HTTPError as exc:
                if retryable and attempt < retries:
                    log.info(
                        "provider transport retry provider=%s capability=%s attempt=%s",
                        provider, capability, attempt + 1,
                    )
                    await self._sleep(self._delay(attempt, None))
                    attempt += 1
                    continue
                raise UpstreamError(
                    "Provider 上游连接失败",
                    provider=provider,
                    capability=capability,
                    model=model,
                    detail=redact(type(exc).__name__, secret),
                ) from None

    async def iter_sse_or_json(
        self,
        method: str,
        url: str,
        *,
        headers: Mapping[str, str] | None = None,
        json: Any = None,
        data: Any = None,
        files: Any = None,
        timeout: Any = None,
        cancel_event: Any = None,
        provider: str = "",
        capability: str = "",
        model: str = "",
        retryable: bool = False,
        max_retries: int | None = None,
        retry_statuses: frozenset[int] | None = None,
        secret: str = "",
    ) -> AsyncIterator[tuple[str, Any]]:
        """Stream either SSE ``data:`` payloads or one non-SSE JSON body.

        Image endpoints occasionally ignore ``stream: true`` and answer with a
        normal JSON document.  This shared method detects the content type,
        applies the same timeout/retry/error/redaction policy as
        :meth:`iter_sse`, and yields ``("sse", payload)`` or ``("json", body)``.
        Callers that must never replay a non-idempotent request pass
        ``retryable=False``; the official OpenAI image stream alone opts into
        its documented single transport retry with
        ``retryable=True, max_retries=1, retry_statuses=frozenset()``.
        """
        retries = self._max_retries if max_retries is None else max(0, int(max_retries))
        statuses = self._retry_statuses if retry_statuses is None else frozenset(retry_statuses)
        attempt = 0
        while True:
            self._guard_cancel(
                cancel_event, provider=provider, capability=capability, model=model
            )
            data_seen = False
            try:
                async with self._make_client(timeout) as client:
                    stream_kwargs: dict[str, Any] = {
                        "headers": headers or {},
                        "json": json,
                        "data": data,
                        "files": files,
                    }
                    if timeout is not None:
                        stream_kwargs["timeout"] = timeout
                    async with client.stream(method, url, **stream_kwargs) as response:
                        if self._on_stream is not None:
                            self._on_stream(response)
                        if response.status_code != 200:
                            body = await response.aread()
                            detail = _detail_from_body(body, secret)
                            retry_after = _retry_after_seconds(
                                getattr(response, "headers", {}).get("retry-after")
                            )
                            if (
                                retryable
                                and attempt < retries
                                and response.status_code in statuses
                            ):
                                log.info(
                                    "provider retry provider=%s capability=%s status=%s attempt=%s",
                                    provider, capability, response.status_code, attempt + 1,
                                )
                                await self._sleep(self._delay(attempt, retry_after))
                                attempt += 1
                                continue
                            raise self.classify_response(
                                response.status_code,
                                body,
                                getattr(response, "headers", {}),
                                secret=secret,
                                provider=provider,
                                capability=capability,
                                model=model,
                            )
                        content_type = ""
                        try:
                            content_type = str(response.headers.get("content-type", "") or "")
                        except Exception:  # pragma: no cover - injected fakes
                            content_type = ""
                        if "text/event-stream" not in content_type:
                            body = await response.aread()
                            try:
                                payload = _json.loads(body or b"")
                            except (TypeError, ValueError):
                                raise UpstreamError(
                                    "生图接口返回了无法解析的响应",
                                    provider=provider,
                                    capability=capability,
                                    model=model,
                                    code="bad_response",
                                    retryable=False,
                                ) from None
                            yield ("json", payload)
                            return
                        async for line in response.aiter_lines():
                            self._guard_cancel(
                                cancel_event,
                                provider=provider,
                                capability=capability,
                                model=model,
                            )
                            payload = sse_data(line)
                            if payload is None:
                                continue
                            data_seen = True
                            yield ("sse", payload)
                if not data_seen:
                    if retryable and attempt < retries:
                        log.info(
                            "provider empty-stream retry provider=%s capability=%s attempt=%s",
                            provider, capability, attempt + 1,
                        )
                        await self._sleep(self._delay(attempt, None))
                        attempt += 1
                        continue
                    raise UpstreamError(
                        "模型未返回内容",
                        provider=provider,
                        capability=capability,
                        model=model,
                        detail="empty stream",
                        code="empty_stream",
                        retryable=False,
                    )
                return
            except ProviderError:
                raise
            except httpx.TimeoutException as exc:
                if retryable and attempt < retries and not data_seen:
                    log.info(
                        "provider timeout retry provider=%s capability=%s attempt=%s",
                        provider, capability, attempt + 1,
                    )
                    await self._sleep(self._delay(attempt, None))
                    attempt += 1
                    continue
                raise ProviderTimeoutError(
                    "Provider 请求超时",
                    provider=provider,
                    capability=capability,
                    model=model,
                    detail=redact(type(exc).__name__, secret),
                ) from None
            except httpx.HTTPError as exc:
                if retryable and attempt < retries and not data_seen:
                    log.info(
                        "provider transport retry provider=%s capability=%s attempt=%s",
                        provider, capability, attempt + 1,
                    )
                    await self._sleep(self._delay(attempt, None))
                    attempt += 1
                    continue
                raise UpstreamError(
                    "Provider 上游连接失败",
                    provider=provider,
                    capability=capability,
                    model=model,
                    detail=redact(type(exc).__name__, secret),
                ) from None

    async def iter_sse(
        self,
        method: str,
        url: str,
        *,
        headers: Mapping[str, str] | None = None,
        json: Any = None,
        timeout: float | None = None,
        cancel_event: Any = None,
        provider: str = "",
        capability: str = "",
        model: str = "",
        retryable: bool = True,
        secret: str = "",
        allow_empty: bool = False,
    ) -> AsyncIterator[str]:
        """Stream decoded SSE ``data:`` payloads.

        Raises a :class:`ProviderError` subclass for transport failures, HTTP
        errors and (unless ``allow_empty``) a stream that produced no data.
        """
        attempt = 0
        while True:
            self._guard_cancel(
                cancel_event, provider=provider, capability=capability, model=model
            )
            data_seen = False
            try:
                async with self._make_client(timeout) as client:
                    async with client.stream(method, url, headers=headers, json=json) as response:
                        if self._on_stream is not None:
                            self._on_stream(response)
                        if response.status_code != 200:
                            body = await response.aread()
                            detail = _detail_from_body(body, secret)
                            retry_after = _retry_after_seconds(
                                getattr(response, "headers", {}).get("retry-after")
                            )
                            if (
                                retryable
                                and attempt < self._max_retries
                                and response.status_code in self._retry_statuses
                            ):
                                log.info(
                                    "provider retry provider=%s capability=%s status=%s attempt=%s",
                                    provider, capability, response.status_code, attempt + 1,
                                )
                                await self._sleep(self._delay(attempt, retry_after))
                                attempt += 1
                                continue
                            raise error_for_status(
                                response.status_code,
                                detail=detail,
                                retry_after=retry_after,
                                provider=provider,
                                capability=capability,
                                model=model,
                                raw_body=redact(
                                    (body or b"").decode("utf-8", errors="replace"),
                                    secret,
                                ),
                            )

                        async for line in response.aiter_lines():
                            self._guard_cancel(
                                cancel_event, provider=provider, capability=capability, model=model
                            )
                            payload = sse_data(line)
                            if payload is None:
                                continue
                            data_seen = True
                            yield payload

                if not data_seen and not allow_empty:
                    raise UpstreamError(
                        "模型未返回内容",
                        provider=provider,
                        capability=capability,
                        model=model,
                        detail="empty stream",
                        code="empty_stream",
                        retryable=False,
                    )
                return
            except ProviderError:
                raise
            except httpx.TimeoutException as exc:
                if retryable and attempt < self._max_retries and not data_seen:
                    log.info(
                        "provider timeout retry provider=%s capability=%s attempt=%s",
                        provider, capability, attempt + 1,
                    )
                    await self._sleep(self._delay(attempt, None))
                    attempt += 1
                    continue
                raise ProviderTimeoutError(
                    "Provider 请求超时",
                    provider=provider,
                    capability=capability,
                    model=model,
                    detail=redact(type(exc).__name__, secret),
                ) from None
            except httpx.HTTPError as exc:
                if retryable and attempt < self._max_retries and not data_seen:
                    log.info(
                        "provider transport retry provider=%s capability=%s attempt=%s",
                        provider, capability, attempt + 1,
                    )
                    await self._sleep(self._delay(attempt, None))
                    attempt += 1
                    continue
                raise UpstreamError(
                    "Provider 上游连接失败",
                    provider=provider,
                    capability=capability,
                    model=model,
                    detail=redact(type(exc).__name__, secret),
                ) from None
