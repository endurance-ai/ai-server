"""SPEC-AGENTIC-CRITIQUE-001 / REQ-CRITIQUE-EVAL-003 — evaluator prompt strings.

Mirrors the `vision_prompt.py` pattern: prompt body kept in a sibling module
so iteration on the prompt does not produce diffs in the node logic and so
prompt text can be unit-tested independently.
"""

from __future__ import annotations

import json
from typing import Any

from app.prompts import load

__all__ = ["SYSTEM_PROMPT", "build_user_prompt"]


SYSTEM_PROMPT = load("evaluator_system")


def _summarize_candidate(candidate: Any, idx: int) -> dict[str, Any]:
    """Compact text-only projection — keeps prompt tokens minimal."""
    return {
        "i": idx,
        "brand": (getattr(candidate, "brand", "") or "").strip()[:40],
        "name": (getattr(candidate, "name", "") or "").strip()[:80],
        "subcategory": (getattr(candidate, "subcategory", "") or "").strip()[:40],
        "price": getattr(candidate, "price", None),
    }


def build_user_prompt(
    *,
    vision_item: Any | None,
    user_intent: str | None,
    candidates: list[Any],
    top_n: int = 5,
) -> str:
    """Render the user prompt as compact JSON. Trimmed to top_n candidates."""
    item_summary: dict[str, Any] = {}
    if vision_item is not None:
        item_summary = {
            "subcategory": (getattr(vision_item, "subcategory", "") or "")[:40],
            "fit": (getattr(vision_item, "fit", "") or "")[:40],
            "colorFamily": (getattr(vision_item, "colorFamily", "") or "")[:40],
            "searchQuery": (getattr(vision_item, "searchQuery", "") or "")[:120],
            "searchQueryKo": (getattr(vision_item, "searchQueryKo", "") or "")[:120],
        }

    payload = {
        "intended_item": item_summary,
        "user_intent": (user_intent or "")[:200],
        "candidates_count": len(candidates),
        "candidates": [_summarize_candidate(c, i) for i, c in enumerate(candidates[:top_n])],
    }
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
