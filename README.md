# ai-server

> kiko.ai 패션 검색·추천 AI 서버. FastAPI + LangGraph ReAct 에이전트, FashionSigLIP 임베딩, dev-app Postgres pgvector 검색 RPC.

> **프로젝트 상태 (2026-11-29)**: 마무리 단계. 운영 상태·측정 결과·남은 일은 [docs/PROJECT-WRAPUP.md](docs/PROJECT-WRAPUP.md) 참조.

앱(iOS/Android)과 웹 클라이언트가 `/v1/auth` JWT 로 인증한 뒤 `POST /v1/chat/sessions/{id}/messages` (SSE) 로 이 서버에 직접 연결한다. 2026-08-27 v1.6.0 에서 Telegram 채널을 제거해 앱/웹 채팅이 유일한 채널이다.

```
[앱 / 웹 클라이언트]        [dev-ai EC2 / Docker Compose]           [임베딩 서버]
───────────────────        ─────────────────────────────           ────────────────
/v1/chat SSE        →      ai-server (이 레포)               ↔     FashionSigLIP /embed
                           LangGraph ReAct + LiteLLM(Bedrock)      (.env MODAL_EMBED_URL,
                           Langfuse self-host                       현재 연구실 GPU 서버)
                                   ↕
                           [dev-app EC2] Postgres 16 + pgvector
                           search_products_v6 / search_products_hybrid_v1 (PostgREST shim)
```

## Quickstart

```bash
uv sync
cp .env.example .env
# DB_URL/DB_TOKEN, MODAL_EMBED_URL/TOKEN, LITELLM_*, LANGFUSE_* 채움
uv run uvicorn app.main:app --reload --port 8000
curl http://localhost:8000/health
```

## Validate

```bash
uv run ruff check . && uv run ruff format --check .
uv run pytest -q
```

## Deploy

`dev` 브랜치 머지 = 배포. `.github/workflows/deploy-dev.yml` 이 ECR 이미지 빌드 후 EC2 에 SSH 배포하고 `sql/functions/*.sql` 과 alembic 마이그레이션을 적용한다. 자세한 내용은 `docs/infra/cicd.md`, `docs/infra/deployment.md`.

운영 `.env` 변경은 `docker restart` 로 반영되지 않는다. `docker compose up -d ai-server` 로 컨테이너를 재생성해야 한다.

## Layout

```
app/
├── main.py              # FastAPI 앱 + lifespan
├── api/                 # 라우터 (chat SSE, auth, curation, products, uploads, health, debug)
├── agents/              # ReAct 루프 + 툴 레지스트리 + 라우팅
├── graphs/              # LangGraph StateGraph
├── services/            # search_service, chat_service, curation, diversify 등 비즈니스 로직
├── scoring/             # personalize_rerank, feature_taste
├── pipeline/            # embed → search → diversify 러너
├── providers/           # DatabaseProvider(PostgREST), EmbedProvider, LLMProvider
├── channels/            # vision, link_resolver, session
├── observability/       # Langfuse @observe
├── models/              # Pydantic v2
└── core/                # config (env)
sql/functions/           # 검색 RPC 원본 (배포 시 자동 적용)
migrations/              # alembic (ai 스키마)
scripts/goldenset/       # 문형 골든셋 평가 하네스 + 결과
tests/eval/              # 검색 품질 · 라우팅 · 하이브리드 채널 · 가드레일 평가
```

## 책임 분리

| 레이어 | 역할 |
|---|---|
| **ai-server (이 레포)** | ReAct 에이전트, `/v1/chat` SSE, Vision(Claude Haiku via LiteLLM), 검색 오케스트레이션, 취향 프로파일, 큐레이션 API, Langfuse trace |
| dev-app Postgres | `public.products` / `product_embeddings` / `product_features` 와 검색 RPC. `ai.*` 스키마(세션·취향·로그)는 이 레포가 alembic 으로 소유 |
| 임베딩 서버 | FashionSigLIP (`Marqo/marqo-fashionSigLIP`, 768-dim) `/embed`, `/embed/text` |
| `kiko-enrichment` | VLM 상품 피처 생성 배치 (Qwen3-VL, 연구실 GPU) → `product_features` 적재 |
| `crawler` | SKU 수집 → `products` |

## Core stack

| 영역 | 선택 |
|---|---|
| Framework | FastAPI + uvicorn |
| Agent | LangGraph 1.x (StateGraph, ReAct loop) |
| LLM | LiteLLM proxy → Bedrock Claude Haiku 4.5 (Vision + ReAct) |
| Embeddings | FashionSigLIP HTTP 엔드포인트 (`MODAL_EMBED_URL`) |
| Vector DB | dev-app Postgres 16 + pgvector HNSW (halfvec). 이미지 임베딩 + VLM 텍스트 임베딩 하이브리드 |
| State | psycopg3 직결 (`ai.*`), Redis (채팅 pager/impression) |
| Observability | Langfuse v3 self-host |
| Schema / tooling | Pydantic v2, uv, ruff, pytest |
| Container | Docker multi-stage (uv) |

## 검색 경로

```
텍스트 쿼리 → embed_text → search_products_hybrid_v1 (이미지 거리 ⊕ 텍스트 거리, w_text=0.3,
             family/subcategory/brand/color/gender 게이트, 상품명 trigram) → top-100
이미지 쿼리 → embed → search_products_v6 (코사인 거리 ASC) → top-K
       ↓
[Python] 속성 정렬 재정렬 + 취향 재정렬 + 다양성 캡 → 카드
```

상세: `docs/features/search-engine.md` (RPC 시그니처는 `sql/functions/*.sql` 이 정본), `docs/ARCHITECTURE.md`.

## Auth

`/v1/auth` 소셜 로그인(Google/Apple) 후 앱 JWT. `/recommend` 는 `X-Internal-Token` (현재 운영 미사용). `/debug/*` 는 어드민.

## Related projects

| 프로젝트 | 레포 | 역할 |
|---|---|---|
| kiko.ai-mobile | endurance-ai/kiko.ai-mobile | React Native / Expo 앱 |
| kiko.ai-app | endurance-ai/kiko.ai-app | Next.js 어드민 + 웹 |
| crawler | endurance-ai/crawler | SKU 수집 |
| kiko-enrichment | endurance-ai/kiko-enrichment | VLM 피처 배치 |
| kikoai-handoff (로컬 폴더) | 인프라 인수인계 정본 (서버·네트워크·계정·운영 런북) |

## Notes

- Internal — kiko.ai team only.
- `product_features`, `product_embeddings` 는 alembic 이 아니라 직접 DDL 로 관리한다 (`public` 스키마 + FK).
- LangGraph 1.x 는 `langchain-core>=1.3` 을 요구한다. 함께 핀.
