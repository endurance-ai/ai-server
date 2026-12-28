# app/prompts

LLM 프롬프트 원문 폴더입니다. 코드는 `app.prompts.load()` / `render()`로만 프롬프트를 읽습니다.

| 파일 | 사용처 | 용도 |
|---|---|---|
| `kiko_persona.md` | `app/channels/persona.py` | 사용자 응답 말투·언어·서식 규칙, 프롬프트 인젝션 방어 |
| `react_operating.md` | `app/agents/react_loop.py` | ReAct 툴 선택 순서, respond 규칙, refine/search 구분 |
| `react_proactive.md` | `app/agents/react_loop.py` | 결과가 3건 미만일 때 한 번만 넓혀 재검색 |
| `react_lang_ko.md`, `react_lang_en.md` | `app/agents/react_loop.py` | 세션 언어 고정 지시 |
| `intent_classifier.md` | `app/agents/intent_classifier.py` | 후속 메시지 의도 분류 |
| `ask_clarify_en.md`, `ask_clarify_ko.md` | `app/graphs/nodes/ask_clarify.py` | 되묻기 질문 생성 |
| `evaluator_system.md` | `app/graphs/nodes/_evaluator_prompt.py` | 검색 결과 자체 평가 (Reflexion) |
| `editorial_plan.md`, `editorial_review.md` | `app/services/editorial_candidates.py` | 큐레이션 에디토리얼 검색 계획·이미지 검수 |
| `vision_analyze_system.md`, `vision_analyze_user.md` | `app/channels/vision_prompt.py` | 이미지 패션 분석 (스키마 v2) |
| `vision_legacy.md` | `app/channels/vision.py` | 구 스키마 이미지 분석 |
| `enhance_query.md` | `app/pipeline/enhance_query.py` | 검색 쿼리 보강 |

## 시스템 프롬프트 조합

ReAct 에이전트의 시스템 프롬프트는 아래 순서로 이어 붙이며, 사이에는 빈 줄 하나를 둡니다. 같은 언어의 사용자는 모두 같은 문자열을 받으므로 Anthropic 프롬프트 캐시를 함께 씁니다.

```
kiko_persona + react_operating + react_proactive + react_lang_{ko|en}
```

사용자별 데이터(취향 메모리, 편집숍 범위)는 시스템 프롬프트에 넣지 않고 사용자 메시지 앞에 붙입니다.

## 작성 규칙

- 파일 끝의 줄바꿈 하나는 저장 형식이라 읽을 때 제거됩니다.
- 줄 끝 공백을 두지 않습니다. 줄바꿈이 필요하면 줄을 바꿉니다.
- `{{name}}`은 `render()`가 채우는 자리표시자입니다. 채우지 않은 자리표시자가 남으면 오류가 납니다.
- 새 프롬프트를 추가하면 `PROMPT_NAMES`(`__init__.py`)와 `tests/test_prompts.py`의 해시 목록에 함께 등록합니다.
- 프롬프트를 고치면 `tests/test_prompts.py`의 해시 고정 테스트가 실패합니다. 의도한 변경이면 해시를 갱신합니다.
- 각 턴이 사용한 프롬프트 묶음은 Langfuse 트레이스 metadata의 `prompt_version`(전체 해시 12자리)으로 확인합니다.
