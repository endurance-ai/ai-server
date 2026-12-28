"""SPEC-VISION-UNIFY-001 — verbatim port of kikoai/app's ANALYZE_SYSTEM_PROMPT.

Source of truth: kikoai/app/src/lib/prompts/analyze.ts (frozen 2026-05-07).
프롬프트 원문은 `app/prompts/vision_analyze_system.md` 에 있다. `buildNodeReference()`,
`buildEnumReference()` 결과는 원문에 풀어 두었고, 스타일 노드 ID와 감성 태그 목록만 이 모듈의
리스트에서 `{{style_node_ids}}`, `{{sensitivity_tags}}` 자리표시자로 채운다.

Drift-detection: if kikoai/app's analyze.ts changes, the byte-for-byte parity
of this file's prompt SHALL be re-established before merging. Any future
schema change must start in kikoai/app and only land here once acceptance
parity tests pass again. See REQ-VISION-UNIFY-001.

Sources (frozen 2026-05-07):
- kikoai/app/src/lib/prompts/analyze.ts
- kikoai/app/src/lib/fashion-genome.ts
- kikoai/app/src/lib/enums/product-enums.ts
"""

from __future__ import annotations

from app.prompts import load, render

# ── Inlined STYLE_NODE_IDS (from fashion-genome.ts) ──────────────────────
STYLE_NODE_IDS: list[str] = [
    "A-1",
    "A-2",
    "A-3",
    "B",
    "B-2",
    "C",
    "D",
    "E",
    "F",
    "F-2",
    "F-3",
    "G",
    "H",
    "I",
    "K",
]

# ── Inlined SENSITIVITY_TAGS (from fashion-genome.ts) ────────────────────
SENSITIVITY_TAGS: list[str] = [
    "미니멀",
    "컨템포러리",
    "캐주얼",
    "스트릿",
    "하이엔드",
    "센슈얼",
    "로맨틱",
    "테크니컬",
    "헤리티지",
    "실험적",
    "아웃도어",
    "고프코어",
]

# ── Inlined buildNodeReference() output ──────────────────────────────────

# ── Inlined buildEnumReference() output ──────────────────────────────────


# ── ANALYZE_SYSTEM_PROMPT (verbatim from analyze.ts, with template literals
# resolved). Do not edit unless kikoai/app/src/lib/prompts/analyze.ts changes.
ANALYZE_SYSTEM_PROMPT = render(
    "vision_analyze_system",
    style_node_ids=", ".join(STYLE_NODE_IDS),
    sensitivity_tags=", ".join(SENSITIVITY_TAGS),
)


ANALYZE_USER_PROMPT = load("vision_analyze_user")


__all__ = [
    "ANALYZE_SYSTEM_PROMPT",
    "ANALYZE_USER_PROMPT",
    "SENSITIVITY_TAGS",
    "STYLE_NODE_IDS",
]
