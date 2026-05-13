"""Google Gemini LLM client with retry, async wrapping, and stub fallback.

Phase 3 swaps the Anthropic Claude SDK for Google Gemini per explicit user
direction (deviation from .cursorrules + PROJECT.md, documented in
docs/PHASE_3_COMPLETE.md). Every agent call routes through :func:`call_gemini`.

Phase 6 migrates from the deprecated ``google-generativeai`` package to the
supported ``google-genai`` SDK. Beyond ending the deprecation warnings, this
unlocks Gemini 2.5's ``thinking_config``: by setting ``thinking_budget=0`` we
disable the internal chain-of-thought pass that was silently consuming our
output token budget and truncating reasoning mid-sentence (e.g.
``"Alright, going with **LB20"``). The agents' prompts are deterministic
enough that they don't need hidden reasoning behind the scenes.

Resilience contract:

* If ``GOOGLE_API_KEY`` is missing or the SDK is not installed, return ``None``
  immediately and log a single WARNING. Callers fall back to a deterministic
  stub.
* Up to 3 retries with exponential backoff (1s, 2s, 4s) on transient errors;
  return ``None`` if all retries fail. Never raise — agent flows must remain
  end-to-end.
* The ``google-genai`` SDK is synchronous; we wrap it in
  :func:`asyncio.to_thread` so async LangGraph nodes can ``await`` cleanly.

Per-agent ``max_tokens`` (Gap A3 — .cursorrules line 82): each agent passes its
own value when calling :func:`call_gemini` — replanning ``300``, load_scout
``500``, broker_outreach ``1000``, schedule_monitor ``400``. The default of
``600`` is a safety net for ad-hoc calls only.
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

from backend.config import GEMINI_MODEL, GOOGLE_API_KEY


log = logging.getLogger("backend.agents.llm")


_MAX_RETRIES: int = 3
_BACKOFF_BASE_SECONDS: float = 1.0

# Module-level cache so we instantiate the genai Client exactly once.
_genai_client: Any | None = None
_genai_types: Any | None = None
_genai_init_failed: bool = False


def _ensure_client() -> tuple[Any, Any] | None:
    """Lazily build (client, types) once per process. Returns ``None`` on failure."""
    global _genai_client, _genai_types, _genai_init_failed
    if _genai_init_failed:
        return None
    if _genai_client is not None and _genai_types is not None:
        return _genai_client, _genai_types
    if not GOOGLE_API_KEY:
        log.warning("GOOGLE_API_KEY not set; Gemini calls disabled")
        _genai_init_failed = True
        return None
    try:
        from google import genai
        from google.genai import types
    except ImportError:
        log.warning("google-genai not installed; Gemini calls disabled")
        _genai_init_failed = True
        return None
    try:
        _genai_client = genai.Client(api_key=GOOGLE_API_KEY)
        _genai_types = types
    except Exception as exc:
        log.warning("failed to initialize Gemini client: %s", exc)
        _genai_init_failed = True
        return None
    return _genai_client, _genai_types


def _build_config(
    types_mod: Any,
    system: str,
    max_tokens: int,
    temperature: float,
    response_format: str,
) -> Any:
    """Construct a ``GenerateContentConfig`` with thinking disabled.

    Setting ``thinking_budget=0`` keeps Gemini 2.5's hidden reasoning out of
    the output-token budget; without it our 300-1000 token caps were being
    consumed by chain-of-thought before any user-visible text was emitted.
    """
    kwargs: dict[str, Any] = {
        "max_output_tokens": max_tokens,
        "temperature": temperature,
        "thinking_config": types_mod.ThinkingConfig(thinking_budget=0),
    }
    if system:
        kwargs["system_instruction"] = system
    if response_format == "json":
        kwargs["response_mime_type"] = "application/json"
    return types_mod.GenerateContentConfig(**kwargs)


def _sync_call_gemini(
    prompt: str,
    system: str,
    max_tokens: int,
    temperature: float,
    response_format: str,
) -> str | None:
    """Synchronous Gemini invocation with retry. Returns text or ``None``."""
    pair = _ensure_client()
    if pair is None:
        return None
    client, types_mod = pair
    config = _build_config(
        types_mod, system, max_tokens, temperature, response_format,
    )

    last_error: Exception | None = None
    for attempt in range(_MAX_RETRIES):
        try:
            response = client.models.generate_content(
                model=GEMINI_MODEL, contents=prompt, config=config,
            )
            text = getattr(response, "text", None)
            if text:
                return text
            return None
        except Exception as exc:
            last_error = exc
            if attempt < _MAX_RETRIES - 1:
                time.sleep(_BACKOFF_BASE_SECONDS * (2 ** attempt))
    log.warning("gemini call failed after %d attempts: %s", _MAX_RETRIES, last_error)
    return None


async def call_gemini(
    prompt: str,
    *,
    system: str = "",
    max_tokens: int = 600,
    temperature: float = 0.3,
    response_format: str = "text",
) -> str | None:
    """Call Gemini with retries; return the text response or ``None`` on failure.

    Args:
        prompt: User prompt body.
        system: Optional system instruction (role context, domain knowledge).
        max_tokens: Output token cap (per-agent values per .cursorrules).
        temperature: Sampling temperature; defaults to 0.3 for grounded outputs.
        response_format: ``"text"`` (default) or ``"json"`` (sets the SDK
            ``response_mime_type`` so Gemini emits a JSON-only payload).

    Returns:
        The Gemini response text, or ``None`` if the API key is missing, the
        SDK is unavailable, or all retries failed. Callers ALWAYS check for
        ``None`` and fall back to a stub.
    """
    return await asyncio.to_thread(
        _sync_call_gemini,
        prompt,
        system,
        max_tokens,
        temperature,
        response_format,
    )


def fallback_warn(component: str, reason: str) -> None:
    """Log a single WARNING when an agent falls back from Gemini to a stub.

    The component and reason show up in structured logs and can be cross-
    referenced against the trace_log to explain why a given response was
    deterministic rather than LLM-generated.
    """
    log.warning("agent_fallback component=%s reason=%s", component, reason)
