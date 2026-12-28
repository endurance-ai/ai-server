"""kiko 페르소나 시스템 프롬프트.

원문은 `app/prompts/kiko_persona.md` 에 있다. 사용자에게 보이는 응답의 말투·언어·서식 규칙이며,
ReAct 시스템 프롬프트(`app/agents/react_loop.py`)와 가드레일 평가가 이 값을 그대로 쓴다.

@MX:ANCHOR: [AUTO] Canonical kiko persona — react_loop.py + tests/eval/guardrail_eval.py
@MX:REASON: 수정하면 모든 사용자 응답의 말투가 함께 바뀐다.
"""

from __future__ import annotations

from app.prompts import load

KIKO_PERSONA_SYSTEM_PROMPT = load("kiko_persona")
