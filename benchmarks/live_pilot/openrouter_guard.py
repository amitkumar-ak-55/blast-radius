"""Strict $0-only OpenRouter free-model and API-key tier guard."""

from __future__ import annotations

import json
import os
import urllib.request
from typing import Any

OPENROUTER_MODELS_URL = "https://openrouter.ai/api/v1/models"
OPENROUTER_KEY_URL = "https://openrouter.ai/api/v1/key"


def _fetch_json(url: str, *, headers: dict[str, str] | None = None) -> dict[str, Any]:
    req = urllib.request.Request(url, headers=headers or {})
    with urllib.request.urlopen(req, timeout=20) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"Unexpected non-object JSON from {url}")
    return data


def verify_free_openrouter_model(
    model_id: str,
    *,
    models_payload: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Enforce deterministic :free slug, $0/$0 pricing, and tools support."""
    if not model_id.endswith(":free"):
        raise ValueError(f"Refusing non-free OpenRouter model: {model_id!r}")
    if model_id == "openrouter/free":
        raise ValueError("Refusing non-deterministic router 'openrouter/free'")

    payload = models_payload if models_payload is not None else _fetch_json(OPENROUTER_MODELS_URL)
    models = payload.get("data", [])
    match = next((m for m in models if isinstance(m, dict) and m.get("id") == model_id), None)
    if match is None:
        raise ValueError(f"OpenRouter model not found: {model_id!r}")

    pricing = match.get("pricing", {}) or {}
    try:
        prompt_price = float(pricing.get("prompt", 1))
        completion_price = float(pricing.get("completion", 1))
    except (TypeError, ValueError) as exc:
        raise ValueError(f"Invalid pricing for {model_id!r}: {pricing}") from exc

    if prompt_price != 0.0 or completion_price != 0.0:
        raise ValueError(
            f"Refusing non-zero pricing for {model_id!r}: "
            f"prompt={prompt_price}, completion={completion_price}"
        )

    params = match.get("supported_parameters", []) or []
    if "tools" not in params:
        raise ValueError(f"Model {model_id!r} does not support 'tools'")

    return {
        "id": model_id,
        "context_length": int(match.get("context_length", 0) or 0),
        "prompt_price": prompt_price,
        "completion_price": completion_price,
        "tools_supported": True,
    }


def check_openrouter_key_limits(
    *,
    key_payload: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Query /api/v1/key without ever returning or logging the raw API key."""
    if key_payload is not None:
        raw = key_payload
    else:
        api_key = os.environ.get("OPENROUTER_API_KEY", "")
        if not api_key:
            raise RuntimeError("OPENROUTER_API_KEY is not set in the environment")
        raw = _fetch_json(
            OPENROUTER_KEY_URL,
            headers={"Authorization": f"Bearer {api_key}"},
        )
    data = raw.get("data", raw)
    if not isinstance(data, dict):
        return {}
    return {
        k: v
        for k, v in data.items()
        if "key" not in k.lower() and "hash" not in k.lower()
    }


def codex_openrouter_flags() -> list[str]:
    """Return inline Codex CLI -c overrides for OpenRouter Responses API."""
    return [
        "-c", 'model_provider="openrouter"',
        "-c", 'model_providers.openrouter.name="OpenRouter"',
        "-c", 'model_providers.openrouter.base_url="https://openrouter.ai/api/v1"',
        "-c", 'model_providers.openrouter.wire_api="responses"',
        "-c", 'model_providers.openrouter.env_key="OPENROUTER_API_KEY"',
    ]
