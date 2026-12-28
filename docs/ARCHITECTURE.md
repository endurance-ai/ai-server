# kiko-ai-server — 아키텍처

> kiko.ai 서비스의 검색/리파인 담당 FastAPI 서버.
> 마지막 업데이트: 2026-12-28 (v1.7.0 — 프롬프트 파일 분리, ReAct 루프 모듈 분리).

## 한 줄 요약

**앱/웹 사용자가 패션 이미지·링크를 kiko에 보내면** — `POST /v1/chat/sessions/{id}/messages` (SSE) → ReAct 에이전트 → **Modal FashionSigLIP 임베딩 → dev-app Postgres `search_products_v6` RPC (embedding-first, cosine distance ASC) → 다양성 캡 → 하이브리드 카드 응답** — 이것이 현재 운영 중인 유일한 메인 플로우다.

`kikoai/app`(Next.js)은 현재 web UI + Postgres DB 역할로 축소되어 있다. 과거 IG 이미지 검색용으로 설계된 `POST /recommend` 경로는 코드상 존재하지만 **현재 운영에서 거의 호출되지 않는다.**

## 책임 분리

| 레이어 | 담당 서비스 | 주요 책임 |
|--------|------------|----------|
| **클라이언트 채널** | kiko 앱 (iOS/Android) + 웹 | 메시지 입력·카드 렌더링. `/v1/auth` JWT + `/v1/chat` SSE 로 이 서버에 직접 연결 |
| **AI 오케스트레이션 (주 서버)** | **kikoai/ai (이 프로젝트, dev-ai EC2)** | **ReAct 에이전트, `/v1/chat` SSE, Vision (`app/channels/vision.py`, LiteLLM nova-lite), 검색 파이프라인, 온보딩, 이벤트 로그** |
| 임베딩 | Modal (FashionSigLIP) | 이미지/텍스트 → 벡터 변환, scale-to-zero T4 |
| 이미지 업로드 | S3 + CloudFront | `POST /v1/uploads` presigned PUT 발급, 클라이언트 직접 업로드, `ai.uploads` 메타 기록 |
| 앱 이미지 분석 | kikoai/ai | `POST /v1/image/analyze` 사용자 인증 후 업로드 이미지를 기존 Vision 추출기로 분석 |
| 벡터 DB | dev-app Postgres 16 + pgvector | `search_products_v6` RPC, embedding-first (cosine distance ASC). pgroonga/product_search_text DROPPED. **AI 서버와 app이 공유하는 유일한 접점은 이 DB 뿐** |
| LLM 게이트웨이 | LiteLLM proxy (dev-ai EC2) | nova-lite (Bedrock) 라우팅 |
| web + DB 역할 (현재 축소) | `kikoai/app` (Next.js, dev-app EC2) | Auth.js 세션, R2 이미지, Postgres 관리. `/recommend` 경로 한정·현재 미사용: GPT-4o-mini Vision, v4 폴백 검색 |

> 앱/웹 채팅 플로우는 `kikoai/app`을 **전혀 거치지 않는다** — Vision 처리도 이 서버(`app/channels/vision.py`)가 독자적으로 수행하며, DB만 공유한다.

> **2026-05-10 컷오버**: Supabase + Vercel pause. dev-app EC2 단독 운영. 환경변수 `DB_URL`/`DB_TOKEN` (구 `SUPABASE_URL`/`SUPABASE_SERVICE_ROLE_KEY`), PostgREST shim `http://172.31.59.31:3001` 경유. Qdrant 미사용.

### 앱 채팅 상태 범위

앱의 `ai.chat_sessions.session_id`는 대화 상태의 경계다. 앱 경로는 이 UUID에서
파생한 내부 `chat_id`를 LangGraph `SessionStore`, pending 질문/성별, last-query,
카드 cursor·impression 상태에 사용하고, `thread_id`도 같은 `session_id`로 기록한다.
반면 TasteProfile·feature score는 안정적인 앱 사용자 식별자로 키잉하므로 새 채팅에도
유지된다. Telegram transport의 `chat_id` 의미와는 별개로, 앱의 새 채팅은 이전 검색
기억을 절대 상속하지 않는다.

세션 격리 도입 전 앱 TasteProfile은 유저 파생 `chat_id`의 `c:<id>` 키로 저장됐다.
첫 앱 요청에서 비어 있는 표준 `u:<id>` 프로필에만 해당 값을 복사해 기존 취향을 보존한다.
원본 행은 롤백 호환을 위해 유지하며, 이후 읽기·쓰기는 `u:<id>`만 사용한다.

---

## 시스템 토폴로지

주 플로우(실선)는 앱/웹 채팅 경로다. `/recommend` 경로(점선·회색)는 코드상 존재하나 현재 운영에서 거의 호출되지 않는다.

```mermaid
flowchart TB
    subgraph TG["앱 / 웹 (주 채널)"]
        TG_USER["사용자"]
        TG_API["kiko 앱 · 웹 클라이언트"]
    end

    subgraph AI["kikoai/ai (dev-ai EC2) — 주 서버"]
        WH["POST /v1/chat/... (SSE)"]
        GRAPH["LangGraph StateGraph\nReAct 에이전트 (영구 단일 토폴로지)\nVision: app/channels/vision.py"]
        PIPE["pipeline runner\nembed → search → diversify"]
        UPLOADS["POST /v1/uploads\nS3 presigned PUT"]
        IMAGE_ANALYZE["POST /v1/image/analyze\nuser-auth Vision adapter"]
        LITELLM["LiteLLM proxy\nnova-lite via Bedrock"]
        LFW["Langfuse self-host"]
        REC["POST /recommend\n(현재 미사용)"]
    end

    subgraph Ext["External"]
        MODAL["Modal /embed\nFashionSigLIP T4"]
        S3["S3 + CloudFront\nuser image uploads"]
        PG[("dev-app Postgres\npgvector (v6 embedding-first)\nPostgREST nginx shim\n※ app과 DB만 공유")]
        CONVLOG[("ai.log_conversation_event\n(append-only)")]
        UPLOADDB[("ai.uploads\nupload metadata")]
    end

    subgraph App["kikoai/app (dev-app EC2) — web + DB 역할"]
        IMAGE_INPUT["앱 이미지 인풋"]
        FIND["/api/find/search\n(현재 미사용)"]
        V4["/api/search-products\n(v4 폴백, 현재 미사용)"]
    end

    TG_USER -->|메시지| TG_API
    TG_API -->|POST + SSE| WH
    WH --> GRAPH
    GRAPH -.emit.-> CONVLOG
    GRAPH --> PIPE
    PIPE -->|SSE 이벤트 (텍스트 + 카드)| TG_API
    PIPE -->|embed| MODAL
    PIPE -->|search_products_v6 RPC| PG
    PIPE -.LLM.-> LITELLM
    PIPE -.trace.-> LFW
    PIPE -.score.-> LFW
    UPLOADS -->|presigned PUT target| S3
    UPLOADS -->|insert pending row| UPLOADDB
    IMAGE_INPUT -->|Bearer + image_url| IMAGE_ANALYZE
    IMAGE_ANALYZE -->|shared vision_extract| LITELLM

    FIND -. "현재 미사용" .-> REC
    FIND -. "v4 fallback" .-> V4
    V4 -.-> PG
    REC -.-> PIPE

    classDef primary fill:#ef6c00,color:#fff
    classDef ai fill:#0277bd,color:#fff
    classDef ext fill:#6a1b9a,color:#fff
    classDef data fill:#2e7d32,color:#fff
    classDef muted fill:#757575,color:#fff

    class TG_USER,TG_API primary
    class WH,GRAPH,PIPE,UPLOADS,IMAGE_ANALYZE,LITELLM,LFW ai
    class REC muted
    class MODAL,S3 ext
    class PG,CONVLOG,UPLOADDB data
    class IMAGE_INPUT primary
    class FIND,V4 muted
```

---

## 플로우별 다이어그램

### (a) 앱/웹 한 턴 플로우

메시지 수신부터 사용자 응답까지의 전체 라우팅 경로.

```mermaid
flowchart TD
    WH["POST /v1/chat/sessions/{id}/messages"] --> INGEST["ingest\n메시지 파싱, 세션 로드\nclarify:/cards:/implicit_feedback: 콜백 인라인 처리\n신규 유저 actionable 메시지 → inline greeting + onboarded_at 마킹"]

    INGEST -->|"/start-only + onboarded_at IS NULL"| INTRO["intro\n1회성 서비스 안내 + onboarded_at 마킹"]
    INGEST -->|"/reset 키워드 → TasteProfile 초기화 ack"| END_TURN["__end__"]
    INGEST -->|"사진 첨부 + item picker 필요"| PICK["pick_item\n아이템 선택 카드"]
    INGEST -->|"Vision 결과 약함"| CLARIFY["ask_clarify\n6-axes 결정형 카드\n(LLM 호출 없음)"]
    INGEST -->|"일반 텍스트·사진·콜백"| AGENT["agent\nReAct loop"]

    CLARIFY -->|"clarify:* 콜백"| APPLY["apply_clarify\nboost_keywords 누적"]
    APPLY --> AGENT

    PICK -->|"URL 해석 필요"| RESOLVE["resolve_image\nPinterest og:image"]
    RESOLVE --> VISION["vision_node\nGPT-4o-mini Vision v2 schema"]
    VISION --> AGENT

    AGENT -->|"respond 툴 호출 → 하이브리드 카드 전송"| TG["StreamingAdapter → SSE\n카드 배치 + summary text"]

    classDef node fill:#1565c0,color:#fff
    classDef agent fill:#ef6c00,color:#fff
    classDef ext fill:#6a1b9a,color:#fff
    classDef term fill:#757575,color:#fff

    class INGEST,PICK,RESOLVE,VISION,CLARIFY,APPLY,INTRO node
    class AGENT agent
    class TG,WH ext
    class END_TURN term
```

### (b) ReAct agent loop 내부

`agent` 노드가 호출하는 `run_react_loop`의 내부 구조. V3 강화는 모두 **무조건 활성** (플래그 제거됨).

```mermaid
flowchart TD
    START["run_react_loop 진입\nGap1: build_memory_context\nTasteProfile + 최근 5턴 → system context 주입"] --> LLM["LLM 호출\nnova-lite via LiteLLM\nGap3: _PROACTIVE_DIRECTIVE system prompt"]

    LLM -->|"tool_call 선택"| DISPATCH["tool dispatch\n_resolve_dispatcher(tool_name)"]

    DISPATCH --> T1["analyze_image"]
    DISPATCH --> T2["search_products\nGap4: apply_dislike_discount\n(unconditional)"]
    DISPATCH --> T3["refine_search\nGap4: apply_dislike_discount"]
    DISPATCH --> T4["update_taste"]
    DISPATCH --> T5["ask_user_clarification"]
    DISPATCH --> T6["get_recent_history"]
    DISPATCH --> T7["suggest_next_step\nGap3: 선제 제안 버튼 전송"]
    DISPATCH --> T8["respond\n→ send_hybrid_batch\n루프 종료"]

    T2 & T3 -->|"Gap2: search 직후"| REFLEX["_maybe_reflexion\nevaluator._call_llm 래핑\nquality delta → ToolMessage 첨부"]
    REFLEX --> GUARD

    T1 & T4 & T5 & T6 & T7 --> GUARD["안전 가드 체크\n① iteration cap (AGENT_MAX_ITERATIONS, default 6)\n② 3-consecutive 동일 호출 무한루프 가드\n③ turn token budget\n④ per-tool / per-LLM timeout + 재시도\n⑤ turn deadline asyncio.wait_for"]

    GUARD -->|"루프 계속"| LLM
    GUARD -->|"cap 초과 / timeout"| FALLBACK["_fallback_respond\n오류 안내 발송"]
    T8 --> END["agent 노드 반환\nstate delta"]

    classDef tool fill:#0277bd,color:#fff
    classDef core fill:#ef6c00,color:#fff
    classDef v3 fill:#c62828,color:#fff
    classDef guard fill:#f57f17,color:#fff

    class T1,T2,T3,T4,T5,T6,T7,T8 tool
    class START,LLM,DISPATCH,GUARD,END core
    class REFLEX v3
    class FALLBACK guard
```

**코드 구성:** `_run_react_loop_impl`은 턴 상태(메시지, 호출 이력, 누적 토큰, 반복 횟수, 연속 형식 오류 횟수)를 `_Turn` dataclass에 모으고, 아래 단계 함수를 순서대로 호출한다.

| 단계 | 함수 | 동작 |
|------|------|------|
| 준비 | `_select_router_llm`, `_build_initial_messages` | 라우터 모델 선택, 시스템 프롬프트 + 메모리 컨텍스트 + 사용자 메시지 조립 |
| LLM 호출 | `_invoke_llm`, `_account_tokens`, `_tool_calls_or_synthesized_respond` | 재시도·heartbeat 포함 호출, 토큰 누적, tool_call 없는 응답을 respond로 변환 |
| 판정 | `_nudge_or_exhaust`, `_parse_tool_call`, `_reject_tool_call`, `_repeated_three_times`, `_is_duplicate_search` | 형식 오류 재요청 또는 종료, 인자 검증, 무한루프·중복 검색 차단 |
| 실행·기록 | `_dispatch_tool`, `_record_tool_result`, `_attach_reflexion` | 재시도·span·heartbeat 포함 툴 실행, ToolMessage 기록, Gap2 평가 첨부 |
| 종료 | `_exhaust` | 실패 종료 공통 처리: `args_full` 정리, 일일 토큰 한도 기록, `total_tokens` 반환 |

루프 밖 보조 함수는 `_loop_support.py`(오류 판정·typing·인자 요약), `_turn_context.py`(턴 컨텍스트), `_user_message.py`(사용자 메시지 조립), `_shortcircuits.py`(브랜드 바로가기)에 있다. 시스템 프롬프트 원문은 `app/prompts/`의 `kiko_persona` + `react_operating` + `react_proactive` + `react_lang_{ko|en}` 순서로 조합한다.

**V3 강화 요약 (모두 unconditional):**

| Gap | 모듈 | 동작 |
|-----|------|------|
| Gap1 Memory | `agents/_memory_context.py` | TasteProfile + 최근 5턴 요약을 매 루프 system context에 주입 (char-cap `AGENT_V3_MEMORY_MAX_TOKENS`×4) |
| Gap2 Reflexion | `agents/_reflexion.py` | search/refine 직후 `evaluator._call_llm` 래핑으로 품질 평가 → quality delta를 ToolMessage에 첨부 → LLM 자율 refine 결정. 잔여 budget 기준 deadline 강제 취소 |
| Gap3 Proactive | `agents/tools/suggest_next_step.py` | 8번째 tool. `_PROACTIVE_DIRECTIVE` system prompt + 약결과·모호 시 선제 제안 버튼 전송 |
| Gap4 Dislike | `infrastructure/memory/taste_profile.py` | 크로스스레드 dislike timestamp → recency-weighted 디스카운트. `search_products`/`refine_search`/`update_taste` 에서 unconditional 적용 |

> Gap2가 의존하는 `evaluator.py` (graph 노드로는 제거됨)의 `_call_llm`·`_build_fastpath_delta` 헬퍼 모듈과 `SELF_CRITIQUE_*`/`EVALUATOR_*` 환경변수는 **의도적으로 보존**됨.

### (c) 검색 파이프라인 + 하이브리드 결과 전달

`/recommend` 엔드포인트와 `respond` 툴 모두 이 파이프라인을 사용한다.

```mermaid
flowchart LR
    INPUT["이미지 URL\n또는 텍스트 쿼리"] --> EMBED["embed_service\nModal /embed (image)\n또는 /embed/text (text query)\nFashionSigLIP → 768-dim 벡터\n(SPEC-SEARCH-V6-001)"]

    EMBED --> SEARCH["search_service\nSearchRepository\nsearch_products_v6 RPC\nPostgREST nginx shim\nembedding-first, cosine distance ASC → top-50\n+ canonical family gate (p_category)"]

    SEARCH --> DIV["diversify_service\n브랜드 max 2 / 플랫폼 max 3\ntolerance 적용 → top-15"]

    DIV --> HYBRID["send_hybrid_batch\nagents/tools/respond.py"]

    HYBRID -->|"정상 경로"| ALBUM["sendMediaGroup\n상위 5개 사진 1개 버블 (원자적)"]
    HYBRID -->|"개별 사진 실패·broken URL"| FALLBACK["per-card fallback\nsend_results._candidate_to_card 재사용"]

    ALBUM --> SUMMARY["summary text (HTML)\n번호 목록 + 상품 링크\n인라인 키보드:\n❤️ 숫자 버튼 → implicit_feedback.record_click\n[더보기] (다음 배치 있을 때만)\n[다르게 찾기] → cards:refine"]

    classDef service fill:#1565c0,color:#fff
    classDef ext fill:#6a1b9a,color:#fff
    classDef result fill:#2e7d32,color:#fff
    classDef warn fill:#c62828,color:#fff

    class EMBED,SEARCH,DIV,HYBRID service
    class INPUT ext
    class ALBUM,SUMMARY,FALLBACK result
```

**검색 책임 경계 (v6 — SPEC-SEARCH-V6-001):**

| 레이어 | 책임 |
|--------|------|
| Postgres (`search_products_v6` RPC) | embedding-first cosine distance ASC → top-K 후보 반환. FILTER2 canonical family gate (`p_category`). `degraded` flag (style-node filter drop → category-only fallback). pgroonga/RRF DROPPED |
| Python (`diversify_service.py`) | 브랜드/플랫폼 다양성 캡, tolerance 산술 (banker's rounding), 최종 정렬 |

### (d) 경량 first-touch (SPEC-ONBOARD-LITE-001)

온보딩 카드 서브그래프는 SPEC-ONBOARD-LITE-001에서 완전 제거됨. 신규 유저 진입은 두 경로만 존재한다.

```mermaid
flowchart LR
    INGEST(["ingest\n매 턴 진입점"]) --> FT{"신규 유저?\nonboarded_at IS NULL"}

    FT -->|"actionable 메시지\n(photo / url / 비어있지 않은 text)"| GREET["inline greeting 발송\n+ onboarded_at 마킹\n→ 같은 턴 정상 추천 경로 진행"]
    FT -->|"/start-only\n(photo/url/callback 없음)"| INTRONODE["intro 노드\n1회성 서비스 소개\n+ onboarded_at 마킹\n→ 턴 종료"]

    FT -->|"기존 유저\nonboarded_at NOT NULL"| NORMAL["정상 라우팅\n(agent / resolve_image / pick_item 등)"]

    INGEST -->|"/reset 키워드"| RESET["TasteProfile 초기화\n+ ack 발송 → __end__"]

    classDef node fill:#1565c0,color:#fff
    classDef action fill:#2e7d32,color:#fff
    classDef agent fill:#ef6c00,color:#fff
    classDef gate fill:#f57f17,color:#fff

    class INGEST node
    class FT gate
    class GREET,INTRONODE,RESET action
    class NORMAL agent
```

> **SPEC-ONBOARD-CARDS-001 (retired 2026-05-19)**: 카드 온보딩 서브그래프(mood/color/fit/pinterest 노드), Apify 보드/프로필 대량 스크랩, `seed_from_onboarding` 완전 제거. 핀 링크 → 추천(`link_resolver`) 경로는 영향 없음.

### 보조 입구 — `POST /recommend` (현재 운영 미사용)

`app/api/recommend.py`가 제공하는 REST 엔드포인트. `kikoai/app`의 IG 이미지 검색 기능(`/api/find/search`)이 `X-Internal-Token` 헤더를 붙여 AI 서버에 직접 POST하는 경로로 설계되었으나, 현재 `kikoai/app`은 web + DB 역할로 축소되어 **이 경로는 현재 운영에서 거의 호출되지 않는다.** 코드·엔드포인트·파이프라인은 그대로 존재하며, 호출되면 앱/웹 채팅 플로우와 동일한 `pipeline runner`(embed → search → diversify)를 실행하고 `RecommendResponse`를 JSON으로 반환한다.

```
kikoai/app → POST /recommend → pipeline runner → search_products_v6 RPC → RecommendResponse (JSON)
(현재 운영 미사용 — kikoai/app이 자체 v6 경로로 이전)
```

---

## 그래프 노드 역할 표

현재 9개 노드 (+ `__start__`/`__end__`). 온보딩 카드 서브그래프는 SPEC-ONBOARD-LITE-001에서 제거됨.

| 노드 | 역할 | 비고 |
|------|------|------|
| `ingest` | Update 파싱, 세션 로드, 콜백 인라인 처리 (`clarify:*`/`cards:*`/`implicit_feedback:`/`clarify:gender:*`). 신규 유저 actionable 메시지 → `maybe_first_touch` 인라인 그리팅 + `onboarded_at` 마킹. **SPEC-GENDER-PIN-001**: `_handle_gender_pick` — gender 핀 + pending search 재실행 인라인 완결 | 매 턴 진입점 |
| `intro` | `/start`-only 신규 유저(`onboarded_at IS NULL`) 전용 1회성 서비스 소개 + `onboarded_at` 마킹 후 턴 종료 | SPEC-ONBOARD-LITE-001 |
| `resolve_image` | Pinterest / pin.it og:image URL 해석 | `link_resolver.py` 활용 |
| `vision_node` | LiteLLM Vision v2 schema 패션 아이템 추출 | `styleNode/mood/palette/items[].searchQuery` |
| `pick_item` | 복수 아이템 선택 인라인 키보드 | 콜백으로 단일 아이템 특정 |
| `ask_clarify` | weak-vision 시 6-axes 결정형 카드 | LLM 호출 없음, `CLARIFY_CARDS_ENABLED` |
| `apply_clarify` | `clarify:*` 콜백 → `session.boost_keywords` 누적 | ingest 인라인 처리로 대부분 처리됨 |
| `agent` | ReAct loop 실행 (`run_react_loop`) | V3 강화 전부 여기에 |
| `_trace.py` | 구조화 node-trace 로깅 헬퍼 (`▶️`/`✅`/`⏭️`) | logging-only, 노드 아님 |

> **제거된 노드 (SPEC-ONBOARD-LITE-001):** `onboard_intro`, `onboard_mood`, `onboard_color`, `onboard_fit`, `onboard_pinterest`, `pinterest_ingest`.
> **이전 제거된 노드 (언급 불가):** `router_text`, `critique_apply`, `search` (graph node), `send_results` (graph node), `taste_update` (graph node), `respond` (graph node), `evaluator` (graph node), `apply_self_critique`.
> `evaluator.py` 파일은 **Gap2 헬퍼 보존** 목적으로 존재하며 graph에 등록되지 않음.

---

## 디렉토리

```
app/
├── main.py                  # FastAPI 엔트리포인트 + lifespan (DB/adapter 워밍업 + setWebhook)
├── agents/                  # ReAct 에이전트 패키지 (항상 활성)
│   ├── react_loop.py        # run_react_loop — iteration cap / 무한루프 가드 / token budget / deadline
│   │                        #   턴 상태 _Turn + 단계 함수. Gap1 build_memory_context, Gap2 _maybe_reflexion(빈결과만), Gap3 proactive directive
│   ├── _loop_support.py     # 일시 오류 판정, typing 표시, 툴 인자 요약·중복 판정, 병렬 툴 결과 보정
│   ├── _turn_context.py     # 턴 컨텍스트(_build_ctx), Vision 선택 결과, 브랜드 고정, 후속 지시 판정
│   ├── _user_message.py     # LLM 사용자 메시지 조립
│   ├── _shortcircuits.py    # 브랜드 유사·브랜드명만 입력한 요청의 결정적 바로가기
│   ├── tool_registry.py     # 8-tool REGISTRY + TypedDict 스키마 + validate_args (단일 소스, str/float auto-cast)
│   ├── llm_client.py        # ChatOpenAI 싱글톤 (LiteLLM proxy, AGENT_LLM_MODEL)
│   ├── _memory_context.py   # Gap1: TasteProfile + 최근 5턴 요약 system context 주입 빌더
│   ├── _reflexion.py        # Gap2: evaluator._call_llm 래핑, quality delta 생성 (빈결과 시에만 발동)
│   ├── pending_question.py  # 봇 질문 ↔ 사용자 짧은 답변 pending-state 관리 (NEW)
│   └── tools/               # 8개 툴 래퍼
│       ├── analyze_image.py
│       ├── search_products.py  # Gap4: apply_dislike_discount unconditional. top_k LLM 스키마 제거
│       ├── refine_search.py    # Gap4: apply_dislike_discount unconditional. 가격 필터 + boost_keywords explosion fix
│       ├── update_taste.py
│       ├── ask_user_clarification.py
│       ├── get_recent_history.py
│       ├── respond.py          # send_hybrid_batch — album + summary text + inline keyboard. cursor/impression → Redis(chat_state)
│       └── suggest_next_step.py  # Gap3: 8번째 tool, 선제 제안 버튼
├── api/
│   ├── health.py            # GET /health (liveness) / GET /health/ready (auth + 상태)
│   ├── recommend.py         # POST /recommend (X-Internal-Token)
│   ├── debug.py             # 어드민 디버그 엔드포인트 (INTERNAL_API_TOKEN 인증): /debug/vision-analyze, /debug/resolve-url, /debug/rewrite-query, /debug/list-models, /debug/v6-trace. SSRF 가드 포함 (NEW)
│   ├── chat.py              # POST /v1/chat/... (앱 JWT, SSE 스트리밍)
│   └── auth.py              # POST /v1/auth/... (소셜 로그인, JWT 발급/갱신)
├── channels/                # 채널 어댑터 레이어
│   ├── adapter.py           # MessengerAdapter ABC
│   ├── persona.py           # kiko 페르소나 system prompt 제공 (원문 app/prompts/kiko_persona.md). language-override 공격 방어 + meta-announce 금지
│   ├── lang.py              # detect_lang / remember_lang / session_lang (KO/EN sticky)
│   ├── recommendation.py    # RecommendationPort Protocol + DTO + PipelineRecommendationPort
│   ├── link_resolver.py     # Pinterest / pin.it og:image 해석
│   ├── reset_keywords.py    # is_reset_keyword() — /reset·취향초기화 단일 소스 (SPEC-ONBOARD-LITE-001)
│   ├── vision.py            # Vision v2 schema 추출 (SPEC-VISION-UNIFY-001)
│   ├── vision_prompt.py     # Vision v2 JSON 스키마 + 프롬프트 조립 (원문 app/prompts/vision_analyze_*.md)
│   ├── clarify.py           # clarify 카드 빌더 (6 axes)
│   ├── clarify_values.py    # clarify axis별 옵션 값 + 한글 라벨
│   ├── _jsonable.py         # 5-step JSON-serializable cascade 헬퍼
│   ├── pre_messages.py      # 사전 안내 멘트 단일 소스 + fire_pre_message (NEW, SPEC-AGENT-UX-P0-001 REQ-UX-004)
│   └── instagram_apify.py   # Apify 경유 IG 포스트 이미지 fetch (NEW — IG direct URL 우회)
├── prompts/                 # LLM 프롬프트 원문 15개 (*.md) + load/render 로더 + prompt_version()
│   └── README.md            # 파일별 사용처, ReAct 시스템 프롬프트 조합 순서, 작성 규칙
├── graphs/                  # LangGraph StateGraph
│   ├── fashion_bot.py       # build_graph() — 단일 영구 토폴로지 (SPEC-ONBOARD-LITE-001), _log_topology_banner
│   ├── state.py             # InputState / WorkingState / OutputState (Pydantic v2)
│   ├── routing.py           # 조건부 엣지 순수 술어 (_route_after_resolve, _is_weak_vision*). 온보딩 진입 술어 제거됨 (SPEC-ONBOARD-LITE-001)
│   └── nodes/               # 9개 노드 + 헬퍼 (_first_touch.py, _trace.py)
│       ├── evaluator.py     # [Gap2 헬퍼 보존] graph 노드 아님; _call_llm/_build_fastpath_delta 만 사용
│       └── ... (노드 역할 표 참고)
├── services/                # 비즈니스 서비스 레이어 (SPEC-ARCH-AI-001)
│   ├── embed_service.py     # Modal /embed 래핑
│   ├── search_service.py    # 검색 오케스트레이션 (v6 embedding-first; query_text RPC 경로 retired) + RpcContractError 핸들링
│   ├── diversify_service.py # 브랜드/플랫폼 캡 + tolerance (banker's rounding)
│   └── database_service.py  # SupabaseProvider pass-through
├── infrastructure/          # 인프라 레이어
│   ├── repositories/
│   │   ├── category_family.py     # CANONICAL_FAMILIES (20 tokens) + to_canonical_family() — v6 family gate 단일 소스 (SPEC-SEARCH-V6-001)
│   │   ├── search_repository.py   # SearchRepository (_RPC_NAME="search_products_v6" 단일 소스, build_params 6-key, search)
│   │   └── search_rpc_contract.py # SearchRpcRowContract (v6: distance+degraded) + RpcContractError + validate_rpc_rows
│   ├── cache/
│   │   └── chat_state.py        # Redis-backed pager cursor + impression dedupe (NEW, SPEC-CHAT-STATE-REDIS-001). fail-open
│   └── memory/
│       ├── session.py           # SessionStore Protocol + InMemorySessionStore
│       ├── session_pg.py        # Postgres 기반 세션 저장소
│       ├── taste_profile.py     # TasteProfile 도메인 모델 (Gap4 dislike ts + SPEC-GENDER-PIN-001 gender 필드)
│       └── taste_profile_pg.py  # Postgres 기반 취향 프로파일 저장소 (migration 0008 gender 컬럼 포함)
├── pipeline/                # thin @observe shim (실제 로직은 services/ 에)
│   ├── runner.py            # 파이프라인 조립 + @observe
│   ├── embed.py / search.py / diversify.py  # shim + monkeypatch seam 재노출
│   └── state.py             # PipelineState
├── providers/               # 외부 시스템 클라이언트
│   ├── database.py          # SupabaseProvider (PostgREST 클라이언트, 논리명 유지)
│   ├── embedding.py         # Modal HTTP + 응답 스키마 검증
│   ├── embedding_cache.py   # PG 벡터 캐시 — text_query → 768-dim 재사용 (NEW, migration 0007). Modal cold-start 우회
│   └── llm.py               # LiteLLM HTTP
├── observability/
│   ├── langfuse.py          # @observe (no-op fallback) + current_langfuse_trace_id()
│   ├── conversation_log.py  # emit() fire-and-forget → ai.log_conversation_event (SPEC-CONVERSATION-LOG-001)
│   └── event_payloads.py    # 20개 이벤트 TypedDict (user_text/photo, tool_call, card_sent, ...)
├── domain/search.py         # SearchResult, Candidate (도메인 타입)
├── core/
│   ├── config.py            # Pydantic Settings — 플래그 제거 후 남은 env (AGENT_LLM_MODEL 등)
│   ├── auth.py              # verify_internal_token dependency
│   ├── di.py                # DI 컨테이너 (provide_db_pool / provide_settings / provide_embed_provider)
│   └── types.py             # 공유 타입 (ProductRow 등)
└── models/
    ├── request.py           # RecommendRequest (image_url SSRF 가드)
    └── response.py          # RecommendResponse (serialization_alias)
```

---

## 관측성

| 도구 | 위치 | 비고 |
|------|------|------|
| Langfuse self-host | dev-ai EC2 옆 컨테이너 + 별도 Postgres | trace SSOT |
| LiteLLM callback | `success_callback: ["langfuse"]` | 모든 LLM/embed 호출 자동 trace |
| `@observe(name=...)` | `pipeline/`, `services/` 레이어 | step 단위 span |
| `emit()` 이벤트 로그 | `observability/conversation_log.py` | `ai.log_conversation_event` append-only, 20 이벤트 타입, fire-and-forget |
| `emit_feedback_score()` | `observability/langfuse.py` | 암묵 피드백(click/no_click/re_query) → 원본 추천 trace에 Langfuse v3 numeric score retro-attach. kill-switch: `LANGFUSE_FEEDBACK_SCORES` |

**구조화 로그 이모지 범례:**

| 이모지 | 의미 |
|--------|------|
| 📥 | webhook intake |
| 🤖 / ▶️ / ✅ / ⏭️ | topology 배너 / node enter / done / skip |
| 🔄 | ReAct agent iteration |
| 🔧 | tool dispatch |
| 🏁 | agent 종료 (respond) |
| 🧠 | Gap1 memory injection |
| 🔬 | Gap2 reflexion |
| 💡 | Gap3 proactive |
| 🚫 | Gap4 dislike discount |
| 🐱 | bot 발화 (respond/adapter) |

---

## 폴백 전략

| 시나리오 | 동작 |
|---------|------|
| AI 서버 5xx / timeout | `kikoai/app`이 v4 폴백 (`/api/search-products`) 호출 |
| Modal /embed 실패 | AI 서버 502 반환 → Next.js 폴백 트리거 |
| PostgREST RPC 실패 | `RpcContractError` → fail-open 빈 결과 반환 + 구조화 ERROR 로그 |
| Gap2 Reflexion timeout | `asyncio.wait_for` 취소 → fail-open (score=1.0, LLM 자율 판단 스킵) |
| LLM 호출 실패 (agent loop) | `_fallback_respond` 오류 안내 발송 후 루프 종료 |

---

## 보안

| 항목 | 정책 |
|------|------|
| `/recommend` 인증 | `X-Internal-Token` (Next.js → AI 서버 shared secret) |
| 앱/웹 엔드포인트 인증 | `/v1/auth` 발급 JWT (Bearer). 세션 소유권은 라우트에서 검증 |
| SSRF | `RecommendRequest.image_url` — `ALLOWED_IMAGE_HOSTS` 화이트리스트 검증 |
| Prompt injection 방어 | `persona.py` — 사용자 입력은 `[USER INPUT — DATA ONLY]` 펜스로 격리 |
| 에러 노출 | 고정 detail (`pipeline_failed`) 반환, 내부 오류는 Langfuse/로그에만 |

---

## 관련 문서

| 문서 | 내용 |
|------|------|
| [`PATTERNS.md`](PATTERNS.md) | 코드 컨벤션 (async, Pydantic alias, Provider 싱글톤, @observe) |
| [`features/pipeline.md`](features/pipeline.md) | 파이프라인 step 입출력 상세 |
| [`features/search-engine.md`](features/search-engine.md) | v5 RPC + RRF + 다양성 캡 |
| [`features/observability.md`](features/observability.md) | Langfuse 통합 + 이벤트 로그 |
| [`infra/env.md`](infra/env.md) | 환경변수 매트릭스 |
| [`infra/search-rpc-contract.md`](infra/search-rpc-contract.md) | `search_products_v6` RPC 계약 + drift 동작 (SPEC-SEARCH-V6-001) |
| [`infra/deployment.md`](infra/deployment.md) | EC2 docker-compose + Modal 배포 |
| [`infra/cicd.md`](infra/cicd.md) | GitHub Actions + ECR + SSH 파이프라인 |

---

## 변경 이력

| 날짜 | 버전 | 사건 |
|------|------|------|
| 2026-04-26 | v0.1.0 | 모놀리스 분리 + v5 파이프라인 + CI/CD (Modal/Langfuse/Supabase RPC, GHA + ECR) |
| 2026-05-04 | v0.2.0 | SPEC-MSG-001 Telegram 채널 추가 (app/channels/, /webhooks/telegram) |
| 2026-05-05 | — | RecommendationPort Protocol 도입, SessionStore 분리 |
| 2026-05-05 | v0.3.0 | SPEC-AGENT-001 LangGraph 마이그레이션 (10-노드 StateGraph) |
| 2026-05-07 | v0.4.0 | SPEC-VISION-UNIFY-001 + SPEC-AGENTIC-CRITIQUE-001 + SPEC-CLARIFY-CARDS-001 |
| 2026-05-10 | — | SPEC-INFRA-MIGRATE-001 컷오버 완료 (Supabase + Vercel → dev-app EC2 단독) |
| 2026-05-10 | v0.5.0 | KO/EN sticky-lang + kiko persona + STALE_CRITIQUE |
| 2026-05-15 | v0.6.0 | SPEC-CONVERSATION-LOG-001 + SPEC-ONBOARD-CARDS-001 + noscroll sentence-split |
| 2026-05-15 | v0.7.0 | SPEC-AGENT-V2-REACT ReAct 에이전트 루프 (flag-gated) |
| 2026-05-17 | v0.8.0 | SPEC-ARCH-AI-001 서비스/인프라 레이어 추출 |
| 2026-05-17 | v0.9.0 | SPEC-AGENT-V3-REACT V3 4-Gap 증분 강화 (flag-gated) |
| 2026-05-18 | **v1.0.0** | **SPEC-AGENT-V2-CLEANUP-001 — V3 ReAct 영구 단일 토폴로지 (V1 18-노드 + 모든 feature flag 제거). 하이브리드 카드 결과 전송 (send_hybrid_batch). ARCHITECTURE.md 전면 재작성.** |
| 2026-05-18 | **v1.1.0** | **bot/AI 중심으로 재편, /recommend(app) 경로를 보조·현재 미사용으로 강등. Telegram 봇이 Vision도 독자 처리함을 명시 (app과 DB만 공유).** |
| 2026-05-18 | **v1.2.0** | **SPEC-SEARCH-V6-001 — search_products_v5+pgroonga+product_search_text DROPPED → search_products_v6 (embedding-first, distance ASC, p_category canonical family gate). EmbedProvider.embed_text() 신규 (text query → Modal /embed/text). zero-dense stopgap 제거. product_ai_analysis 테이블 dead path 제거. category_family.py 신규 (20-token CANONICAL_FAMILIES + to_canonical_family). react_loop._build_ctx 가 vision_category 노출.** |
| 2026-05-19 | **v1.3.0** | **P0 암묵 피드백 → Langfuse v3 score retro-attach. `emit_feedback_score()` 신규 (observability/langfuse.py). `ai.card_impression.langfuse_trace` 컬럼 추가 (migration 0006). 호출처: implicit_feedback.py 3곳 (click/no_click/re_query). kill-switch: `LANGFUSE_FEEDBACK_SCORES`.** |
| 2026-05-20 | **v1.4.0** | **SPEC-CHAT-STATE-REDIS-001 — pager cursor/impression dedupe dict를 Redis 외부화 (infrastructure/cache/chat_state.py, fail-open). SPEC-AGENT-UX-P0-001 — pre_messages 사전 안내 멘트, typing indicator, diversify dedup 가드, sticky lang directive. validate_args str/float 자동 캐스팅(top_k/n bad_type 제거). Reflexion 발동 조건 빈결과만으로 축소 + exhaust salvage. text_query canonical form 강제. PG 임베딩 캐시(embedding_cache.py, migration 0007). IG Apify 이미지 fetch(instagram_apify.py). pending_question 봇Q↔사용자A 상태. 어드민 디버그 엔드포인트 5개(debug.py) + SSRF 가드. persona language-override 방어.** |
| 2026-05-22 | **v1.5.0** | **SPEC-GENDER-PIN-001 — TasteProfile.gender 크로스세션 핀 (migration 0008 `ai.user_taste_profile.gender TEXT`). search_products gender resolution (explicit > pinned > card ask). pending_gender / last_query 인메모리 스토어 신규. ingest._handle_gender_pick (clarify:gender 콜백 인라인 완결). fashion_bot clarify:gender:* → __end__ 라우팅. SEARCH-FIRST 정책 + REFINE-vs-SEARCH 시스템 프롬프트 강화. ask_user_clarification axis Literal 검증(validate_args). sendMediaGroup WEBPAGE_CURL_FAILED 드롭-재시도. diversify content-level dedup (brand+name+price). link_resolver CDN fastpath (_DIRECT_IMAGE_HOSTS). per-step 타이밍 로그 (embed/rpc/divers ms). evaluator_run + taste_update 이벤트 emit. pipeline_exc_detail 공유 헬퍼. pending_question 비텍스트 턴 자동 클리어.** |
| 2026-08-27 | **v1.6.0** | **Telegram 채널 제거 — `/webhooks/telegram`, `app/channels/telegram/`, `app/channels/factory.py`, `MESSENGER_BACKEND`/`TELEGRAM_*` env 삭제. 앱/웹 `/v1/chat` SSE(`StreamingAdapter`)가 유일한 사용자 채널. 그래프·ReAct 루프·검색 파이프라인은 변경 없음.** |
| 2026-12-28 | **v1.7.0** | **프롬프트 15개를 `app/prompts/*.md`로 분리 (`load`/`render` 로더, 파일별 해시 테스트, Langfuse metadata `prompt_version`). `react_loop.py` 보조 함수를 `_loop_support`/`_turn_context`/`_user_message`/`_shortcircuits`로 분리하고 루프 본체를 `_Turn` + 단계 함수로 나눔 (2,597줄 → 1,058줄). 실패 종료 경로의 토큰 기록·형식 오류 판정 수정 (#329).** |
