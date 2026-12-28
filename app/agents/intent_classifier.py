"""Modifier-intent classifier for the multi-turn search router.

After a Vision turn populates an origin image, every follow-up text turn
("make it blue", "더 캐주얼하게", "오버사이즈로") needs a different blending
strategy:

    color_swap            -> vector arithmetic (image - old_color + new_color)
    fit_change            -> vector arithmetic (image - old_fit   + new_fit)
    mood_shift            -> weighted-sum, alpha=0.3 (modifier-heavy)
    identity_preservation -> weighted-sum, alpha=0.5 (balanced)
    free_form             -> weighted-sum, alpha=0.7 (default, safest)

This module owns the LLM call that maps a user follow-up message to one of
the five intent kinds plus -- for color_swap / fit_change -- the FROM and TO
attribute tokens that drive the arithmetic.

Single-turn budget impact:
  ~1 LiteLLM call per refine turn, ~120 input tokens / ~80 output tokens.
  Marginal cost; cached implicitly because each turn has a unique input.

Lifecycle:
  Pure function. No global state, no caching. The caller (refine router)
  decides whether to invoke. Errors fall through to `free_form` so the search
  pipeline never blocks on classifier failure.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass
from typing import Any

from app.prompts import load

logger = logging.getLogger(__name__)


# --- Result schema ---------------------------------------------------------


@dataclass(frozen=True)
class IntentResult:
    intent: str  # one of: color_swap, fit_change, mood_shift, identity_preservation, free_form
    from_attribute: str | None = None  # populated for color_swap, fit_change
    to_attribute: str | None = None  # populated for color_swap, fit_change
    confidence: float = 0.0
    raw: dict[str, Any] | None = None


_VALID_INTENTS = (
    "color_swap",
    "fit_change",
    "mood_shift",
    "identity_preservation",
    "free_form",
)


def _fallback() -> IntentResult:
    return IntentResult(intent="free_form", confidence=0.0)


# --- Prompt ----------------------------------------------------------------


_SYSTEM_PROMPT = load("intent_classifier")


def _user_prompt(message: str, prior_outfit_context: str | None) -> str:
    ctx = prior_outfit_context.strip() if prior_outfit_context else "(none)"
    return f"prior_outfit: {ctx}\nfollow_up_message: {message!r}\n\nClassify per the schema."


# --- Parsing ---------------------------------------------------------------


def _parse_json_relaxed(text: str) -> dict | None:
    text = text.strip()
    if text.startswith("```"):
        # strip optional ``` / ```json fence
        text = re.sub(r"^```(?:json)?\s*", "", text)
        text = re.sub(r"\s*```$", "", text)
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        m = re.search(r"\{.*\}", text, re.DOTALL)
        if m:
            try:
                return json.loads(m.group(0))
            except json.JSONDecodeError:
                return None
    return None


def _normalise_result(parsed: dict) -> IntentResult:
    intent = str(parsed.get("intent") or "").strip().lower()
    if intent not in _VALID_INTENTS:
        return _fallback()

    def _attr(key: str) -> str | None:
        v = parsed.get(key)
        if not v:
            return None
        s = str(v).strip().lower()
        return s or None

    from_attr = _attr("from_attribute") if intent in ("color_swap", "fit_change") else None
    to_attr = _attr("to_attribute") if intent in ("color_swap", "fit_change") else None

    try:
        confidence = float(parsed.get("confidence") or 0.0)
    except (TypeError, ValueError):
        confidence = 0.0

    return IntentResult(
        intent=intent,
        from_attribute=from_attr,
        to_attribute=to_attr,
        confidence=max(0.0, min(1.0, confidence)),
        raw=parsed,
    )


# --- Public API ------------------------------------------------------------


async def classify_intent(
    message: str,
    prior_outfit_context: str | None = None,
    *,
    litellm_call: Any | None = None,
    model: str = "claude-haiku-4-5",
    timeout_s: float = 8.0,
) -> IntentResult:
    """Classify a refine message.

    Parameters:
        message               -- the user's follow-up text (raw).
        prior_outfit_context  -- a short English summary of the prior outfit
                                 to anchor `from_attribute` extraction. E.g.
                                 "grey wool oversized overcoat men".
        litellm_call          -- async callable `(model, messages) -> str` for
                                 dependency injection in tests. When None,
                                 we resolve `app.providers.llm.LLMProvider`.
        model                 -- LiteLLM model name (default Claude Haiku).
        timeout_s             -- per-call wall-clock timeout.

    Returns IntentResult; falls back to `free_form` on any failure.
    """
    if not message or not message.strip():
        return _fallback()

    if litellm_call is None:
        litellm_call = _default_litellm_call

    messages = [
        {"role": "system", "content": _SYSTEM_PROMPT},
        {"role": "user", "content": _user_prompt(message, prior_outfit_context)},
    ]

    import asyncio

    try:
        content = await asyncio.wait_for(
            litellm_call(model=model, messages=messages),
            timeout=timeout_s,
        )
    except Exception as exc:  # noqa: BLE001
        logger.debug("[intent_classifier] LLM call failed: %r", exc)
        return _fallback()

    parsed = _parse_json_relaxed(content or "")
    if parsed is None:
        logger.debug("[intent_classifier] JSON parse failed: %r", content[:200] if content else "")
        return _fallback()

    result = _normalise_result(parsed)
    logger.info(
        "🎯 [intent] %s confidence=%.2f from=%r to=%r message=%r",
        result.intent,
        result.confidence,
        result.from_attribute,
        result.to_attribute,
        message[:60],
    )
    return result


async def _default_litellm_call(*, model: str, messages: list[dict[str, Any]]) -> str:
    """Production LiteLLM call. Kept thin so tests can swap it out."""
    from app.providers.llm import LLMProvider

    data = await LLMProvider.chat(
        model=model, messages=messages, temperature=0.0, max_tokens=200, source="intent_classifier"
    )
    return data["choices"][0]["message"]["content"]


__all__ = ["IntentResult", "classify_intent"]
