"""LLM 프롬프트 원문 로더.

프롬프트 원문은 이 패키지의 `<name>.md` 파일에 두고, 코드는 `load()` / `render()` 로만 읽는다.
파일 목록과 사용처는 같은 폴더의 README.md 에 정리한다.

- 파일 끝의 줄바꿈 하나는 저장 형식이라 읽을 때 제거한다. 그 앞의 내용은 그대로 프롬프트가 된다.
- `{{name}}` 은 `render()` 가 채우는 자리표시자다. 채우지 않은 자리표시자가 남으면 오류를 낸다.
- `prompt_version()` 은 등록된 프롬프트 전체의 해시다. Langfuse 트레이스에 기록해 어떤 프롬프트로 응답했는지 추적한다.
"""

from __future__ import annotations

import hashlib
from functools import cache
from importlib.resources import files

__all__ = ["PROMPT_NAMES", "load", "prompt_version", "render"]

PROMPT_NAMES: tuple[str, ...] = (
    "kiko_persona",  # 사용자 응답 말투·언어·서식 규칙 (ReAct 시스템 프롬프트 앞부분)
    "react_operating",  # ReAct 툴 선택 순서와 respond 규칙
    "react_proactive",  # 결과가 적을 때 한 번 넓혀 재검색하는 규칙
    "react_lang_ko",  # 한국어 세션 언어 고정 지시
    "react_lang_en",  # 영어 세션 언어 고정 지시
    "intent_classifier",  # 후속 메시지 의도 분류
    "ask_clarify_en",  # 되묻기 질문 생성 (영어)
    "ask_clarify_ko",  # 되묻기 질문 생성 (한국어)
    "evaluator_system",  # 검색 결과 자체 평가 (Reflexion)
    "editorial_plan",  # 큐레이션 에디토리얼 검색 계획
    "editorial_review",  # 큐레이션 에디토리얼 이미지 검수
    "vision_analyze_system",  # 이미지 패션 분석 (자리표시자: style_node_ids, sensitivity_tags)
    "vision_analyze_user",  # 이미지 패션 분석 사용자 메시지
    "vision_legacy",  # 구 스키마 이미지 분석 (VISION_SCHEMA_V2 OFF 경로)
    "enhance_query",  # 검색 쿼리 보강 파이프라인
)

_PROMPT_DIR = files(__package__)


@cache
def load(name: str) -> str:
    """등록된 프롬프트 원문을 읽는다. 자리표시자가 있는 프롬프트는 `render()` 를 쓴다."""
    if name not in PROMPT_NAMES:
        raise KeyError(f"unknown prompt: {name!r}")
    text = _PROMPT_DIR.joinpath(f"{name}.md").read_text(encoding="utf-8")
    return text.removesuffix("\n")


def render(name: str, **values: str) -> str:
    """프롬프트의 `{{key}}` 자리표시자를 값으로 채운다. 없는 키나 남은 자리표시자는 오류."""
    text = load(name)
    for key, value in values.items():
        token = "{{" + key + "}}"
        if token not in text:
            raise KeyError(f"prompt {name!r} has no placeholder {token}")
        text = text.replace(token, value)
    if "{{" in text:
        raise ValueError(f"prompt {name!r} has unfilled placeholders")
    return text


@cache
def prompt_version() -> str:
    """등록된 프롬프트 전체 원문의 SHA-256 앞 12자리."""
    digest = hashlib.sha256()
    for name in PROMPT_NAMES:
        digest.update(name.encode())
        digest.update(b"\0")
        digest.update(load(name).encode())
        digest.update(b"\0")
    return digest.hexdigest()[:12]
