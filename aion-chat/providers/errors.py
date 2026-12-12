"""Normalized provider failures.

Every external call fails in one of a small number of categories.  The
message carried by an exception (``str(error)``) is safe for logs and UI; it
never contains a secret, an ``Authorization`` header or a raw request body.
Technical detail is kept separately and is redacted before it is stored.
"""

from __future__ import annotations

import re

__all__ = [
    "ProviderError",
    "ConfigError",
    "AuthError",
    "RateLimitError",
    "TimeoutError",
    "BadRequestError",
    "UpstreamError",
    "CancelledError",
    "error_for_status",
    "redact",
]

_MAX_DETAIL = 500
_AUTHORIZATION = re.compile(r"(?i)authorization\s*[:=]\s*\S+")


def redact(text: object, *secrets: str) -> str:
    """Return ``text`` with known secrets and auth headers masked."""
    rendered = str(text or "")
    for secret in secrets:
        secret = str(secret or "")
        if secret:
            rendered = rendered.replace(secret, "***")
    rendered = _AUTHORIZATION.sub("Authorization: ***", rendered)
    return rendered[:_MAX_DETAIL]


class ProviderError(Exception):
    """Base class for every normalized provider failure."""

    category = "provider"
    default_message = "Provider 调用失败"
    default_retryable = False

    def __init__(
        self,
        message: str | None = None,
        *,
        provider: str = "",
        capability: str = "",
        model: str = "",
        retryable: bool | None = None,
        retry_after: float | None = None,
        detail: str = "",
        status_code: int | None = None,
        code: str = "",
        raw_body: str = "",
    ) -> None:
        self.provider = provider
        self.capability = capability
        self.model = model
        self.retryable = self.default_retryable if retryable is None else bool(retryable)
        self.retry_after = retry_after
        self.detail = detail or ""
        self.status_code = status_code
        self.code = code or ""
        # Redacted upstream body kept only for compatibility entry points that
        # historically surfaced it.  Never included in ``str``/``repr``.
        self.raw_body = raw_body or ""
        self.user_message = message or self.default_message
        super().__init__(self.user_message)

    def __str__(self) -> str:
        return self.user_message

    def __repr__(self) -> str:
        return (
            f"{type(self).__name__}(category={self.category!r}, provider={self.provider!r}, "
            f"capability={self.capability!r}, model={self.model!r}, "
            f"status_code={self.status_code!r}, message={self.user_message!r})"
        )


class ConfigError(ProviderError):
    category = "config"
    default_message = "Provider 配置不完整或未就绪"


class AuthError(ProviderError):
    category = "auth"
    default_message = "Provider 鉴权失败"


class RateLimitError(ProviderError):
    category = "rate_limit"
    default_message = "Provider 请求受限"
    default_retryable = True


class TimeoutError(ProviderError):  # noqa: A001 - intentional public name
    category = "timeout"
    default_message = "Provider 请求超时"
    default_retryable = True


class BadRequestError(ProviderError):
    category = "bad_request"
    default_message = "Provider 请求参数无效"


class UpstreamError(ProviderError):
    category = "upstream"
    default_message = "Provider 上游服务异常"
    default_retryable = True


class CancelledError(ProviderError):
    category = "cancelled"
    default_message = "调用已取消"


def _make_error(
    cls: type[ProviderError],
    message: str,
    *,
    detail: str,
    status_code: int,
    retry_after: float | None,
    provider: str,
    capability: str,
    model: str,
    raw_body: str = "",
) -> ProviderError:
    return cls(
        f"{message}（HTTP {status_code}）",
        provider=provider,
        capability=capability,
        model=model,
        retry_after=retry_after,
        detail=detail,
        status_code=status_code,
        raw_body=raw_body,
    )


def error_for_status(
    status_code: int,
    *,
    detail: str = "",
    retry_after: float | None = None,
    provider: str = "",
    capability: str = "",
    model: str = "",
    raw_body: str = "",
) -> ProviderError:
    """Map an HTTP status to the normalized provider class.

    401/403 → Auth, 429 → RateLimit, other 4xx → BadRequest, 5xx → Upstream.
    """
    kwargs = {
        "detail": detail,
        "status_code": status_code,
        "retry_after": retry_after,
        "provider": provider,
        "capability": capability,
        "model": model,
        "raw_body": raw_body,
    }
    if status_code in (401, 403):
        return _make_error(AuthError, "Provider 鉴权失败", **kwargs)
    if status_code == 429:
        return _make_error(RateLimitError, "Provider 请求受限", **kwargs)
    if 400 <= status_code < 500:
        return _make_error(BadRequestError, "Provider 请求参数无效", **kwargs)
    return _make_error(UpstreamError, "Provider 上游服务异常", **kwargs)
