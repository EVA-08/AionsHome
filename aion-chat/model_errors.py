"""Plain-text error prefixes emitted by model adapters.

Provider and CLI adapters sometimes surface failures as ordinary assistant text
(legacy compatibility paths).  Chat streams, diary parsing and the Lounge host
bridge all need to recognize the same set of prefixes.
"""

from __future__ import annotations

MODEL_ERROR_PREFIXES = (
    "[GrokCLI错误",
    "[CodexCLI错误",
    "[Gemini错误",
    "[AntigravityCLI错误",
    "[硅基流动错误",
    "[中转站错误",
    "[自定义中转站错误",
    "[错误]",
)
