"""HTTP serialization for settings payloads (P0 minimal masking, #20).

Secrets live in ``settings.json`` exactly as before; only the response layer is
changed. The settings and preset endpoints in scope for #20 all go through
:func:`serialize_settings_response`, so there is a single place that decides
which fields are secret. The WeChat-bridge token endpoints
(``GET/PUT /api/settings/wechat-bridge``) intentionally remain outside P0 scope
and are unchanged.

The stored format is unchanged deliberately: P2 owns splitting configuration
and secrets into separate files.
"""

from __future__ import annotations

from typing import Any, Iterable, Mapping


# Top-level settings keys whose values must never leave the process in clear.
# Keep the existing ``<field>_masked`` names for UI compatibility and add the
# ones that were previously only exposed in plaintext.
SECRET_FIELDS: tuple[str, ...] = (
    "gemini_key",
    "gemini_free_key",
    "siliconflow_key",
    "aipro_key",
    "minimax_tts_key",
    "elevenlabs_tts_key",
    "tavily_api_key",
    "netease_music_u",
    "sentinel_api_key",
    "embedding_api_key",
    "asr_api_key",
    "image_gen_api_key",
    "luckin_mcp_token",
)

# Collections whose items carry a nested ``api_key``.
NESTED_SECRET_FIELDS: tuple[str, ...] = (
    "image_gen_api_presets",
    "custom_model_routes",
)


def mask_secret(value: Any) -> str:
    """Return a display mask for a secret; never return a secret raw.

    ``len == 8`` would otherwise produce ``first4 + "" + last4`` (the original
    value), so every value of 8 characters or fewer collapses to a fixed mask.
    """
    text = "" if value is None else str(value)
    if not text:
        return ""
    if len(text) <= 8:
        return "****"
    return text[:4] + "*" * (len(text) - 8) + text[-4:]


def mask_nested_secrets(items: Iterable[Any] | None) -> list[dict]:
    """Drop ``api_key`` from each item and expose ``api_key_masked`` instead."""
    masked: list[dict] = []
    for item in items or []:
        if not isinstance(item, Mapping):
            continue
        clone = {key: value for key, value in item.items() if key != "api_key"}
        clone["api_key_masked"] = mask_secret(item.get("api_key"))
        masked.append(clone)
    return masked


def serialize_settings_response(payload: Mapping[str, Any]) -> dict:
    """Serialize a settings-shaped payload for HTTP without raw secrets.

    Every ``SECRET_FIELDS`` entry is replaced by ``<field>_masked`` and every
    nested preset/route item loses ``api_key`` in favour of ``api_key_masked``.
    Non-secret fields pass through unchanged.
    """
    serialized: dict[str, Any] = {}
    for key, value in payload.items():
        if key in SECRET_FIELDS:
            serialized[f"{key}_masked"] = mask_secret(value)
        elif key in NESTED_SECRET_FIELDS:
            serialized[key] = mask_nested_secrets(value)
        else:
            serialized[key] = value
    return serialized
