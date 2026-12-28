"""app/prompts 로더와 프롬프트 원문 고정 테스트.

프롬프트 파일을 고치면 `test_prompt_hashes_pinned` 가 실패한다. 의도한 변경이면
`_PINNED_SHA256` 의 해당 값을 새 해시로 바꾸고, 커밋 메시지에 바뀐 프롬프트를 적는다.
"""

from __future__ import annotations

import hashlib
import re
from pathlib import Path

import pytest

from app.prompts import PROMPT_NAMES, load, prompt_version, render

_PROMPT_DIR = Path(__file__).resolve().parents[1] / "app" / "prompts"

# 프롬프트 원문 SHA-256 앞 16자리. vision_analyze_system 은 자리표시자를 채우기 전 원문 기준.
_PINNED_SHA256: dict[str, str] = {
    "kiko_persona": "25b9d2a283f86008",
    "react_operating": "7d17178e1cde94e0",
    "react_proactive": "0a89182017148e07",
    "react_lang_ko": "81402f60d07d6b06",
    "react_lang_en": "55c22665df00d439",
    "intent_classifier": "ae8ff92e4e98f385",
    "ask_clarify_en": "d9f819a73982b039",
    "ask_clarify_ko": "225ef0c6a076279f",
    "evaluator_system": "1ce56a25301789fa",
    "editorial_plan": "cdf8fa84bcaadc8a",
    "editorial_review": "a95b39c2bfe7058d",
    "vision_analyze_system": "a042caa8826ca740",
    "vision_analyze_user": "5d42f9a19ca0f0c2",
    "vision_legacy": "7682c3a40e93bae2",
    "enhance_query": "6932c68257217c91",
}


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()[:16]


def test_registry_matches_files() -> None:
    files = {p.stem for p in _PROMPT_DIR.glob("*.md")} - {"README"}
    assert files == set(PROMPT_NAMES)
    assert set(_PINNED_SHA256) == set(PROMPT_NAMES)


@pytest.mark.parametrize("name", PROMPT_NAMES)
def test_prompt_hashes_pinned(name: str) -> None:
    assert _sha(load(name)) == _PINNED_SHA256[name]


@pytest.mark.parametrize("name", PROMPT_NAMES)
def test_prompt_has_no_trailing_line_whitespace(name: str) -> None:
    for line in load(name).split("\n"):
        assert line == line.rstrip(), f"{name}: trailing whitespace in {line[-40:]!r}"


def test_load_unknown_name_raises() -> None:
    with pytest.raises(KeyError):
        load("no_such_prompt")


def test_render_fills_placeholders() -> None:
    text = render("vision_analyze_system", style_node_ids="X-1", sensitivity_tags="tag-a")
    assert "{{" not in text
    assert "X-1" in text and "tag-a" in text


def test_render_rejects_unknown_and_missing_placeholders() -> None:
    with pytest.raises(KeyError):
        render("vision_analyze_system", style_node_ids="a", sensitivity_tags="b", nope="c")
    with pytest.raises(ValueError):
        render("vision_analyze_system", style_node_ids="a")


def test_prompt_version_format_and_stability() -> None:
    version = prompt_version()
    assert re.fullmatch(r"[0-9a-f]{12}", version)
    assert version == prompt_version()


def test_react_static_prompt_composition() -> None:
    from app.agents import react_loop as rl

    base = f"{load('kiko_persona')}\n\n{load('react_operating')}\n\n{load('react_proactive')}"
    assert rl._STATIC_SYSTEM_PROMPT_KO == f"{base}\n\n{load('react_lang_ko')}"
    assert rl._STATIC_SYSTEM_PROMPT_EN == f"{base}\n\n{load('react_lang_en')}"


def test_vision_prompt_uses_module_lists() -> None:
    from app.channels.vision_prompt import ANALYZE_SYSTEM_PROMPT, SENSITIVITY_TAGS, STYLE_NODE_IDS

    assert ", ".join(STYLE_NODE_IDS) in ANALYZE_SYSTEM_PROMPT
    assert ANALYZE_SYSTEM_PROMPT.count(", ".join(SENSITIVITY_TAGS)) == 2
