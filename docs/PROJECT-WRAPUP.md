# KikoAI AI 서버 마무리 정리

> 작성일 2026-11-29. 작성자 최윤영(AI 담당). 백엔드·인프라는 김재관 담당.
> 목적: 프로젝트를 접는 시점의 실제 상태, 측정된 결과, 남은 일을 한 곳에 기록한다.
> 수치는 전부 2026-11-29에 운영 DB·서버·레포에서 직접 확인한 값이다. 확인하지 못한 것은 "확인 못 함"으로 표시했다.

## 1. 2026-11-29 기준 운영 상태

### 1-1. 서버

| 대상 | 상태 | 비고 |
|---|---|---|
| dev-ai EC2 (3.35.192.227) | 컨테이너 9개 전부 Up | ai-server 이미지 태그 `20261127163515-1e37968` = `origin/dev` 최신 커밋과 일치 |
| dev-app EC2 (15.165.107.28) | 컨테이너 5개 전부 Up (db, postgrest, nginx, app, web) | |
| 임베딩 서버 (연구실 GPU, Tailscale `100.70.101.17:8100`) | **오프라인** (Tailscale 기준 2일 전 마지막 접속) | dev-ai `.env`의 `MODAL_EMBED_URL`이 이 주소를 가리킨다. 문서상 Modal이지만 실제 운영 임베딩은 연구실 GPU 서버였다 |
| LiteLLM / Langfuse (dev-ai) | Up | VISION_MODEL=claude-haiku 계열, `SEARCH_HYBRID_ENABLED=true` |
| Amplitude 일일 리포트 (맥북 launchd) | 2026-11-29 해제 | 11-23부터 Amplitude API 타임아웃으로 연속 실패 중이었음. plist는 `~/.config/kikoai/`에 보관 |

- 임베딩 서버가 꺼져 있으므로 지금 새 검색 요청이 들어오면 임베딩 단계에서 실패한다. 다만 최근 7일 ai-server 로그에 `/v1/chat` 요청 0건, 임베딩 오류 0건이라 실제 실패 사례는 없었다.
- 연구실 서버 복구는 연구실 현장에서 전원·네트워크를 확인해야 한다. Tailscale 쪽 문제는 아니다(맥북 노드와 dev-ai 노드는 정상).

### 1-2. 데이터 규모 (운영 DB, dev-app Postgres)

| 항목 | 건수 |
|---|---|
| 상품 (`public.products`) | 276,734 |
| 이미지 임베딩 (`product_embeddings`) | 275,679 |
| VLM 피처 v1.x (`product_features`) | 253,027 |
| VLM 피처 v2.6 (`product_features_v26`) | 242,388 |
| 브랜드 노드 (`brand_nodes`) | 3,775 |
| 가입 사용자 (`ai.user_profiles`) | 120 |
| 채팅 세션 / 사용자 메시지 | 841 / 2,168 |
| 검색 (`ai.searches`) | 1,284 |
| 상품 조회 / 찜 | 1,726 / 166 |

### 1-3. 사용 추이 (월별, 운영 DB)

| 월 | 세션 | 활성 사용자 | 사용자 메시지 | 검색 |
|---|---|---|---|---|
| 2026-06 | 70 | 2 | 75 | 7 |
| 2026-07 | 219 | 75 | 903 | 464 |
| 2026-08 | 292 | 36 | 697 | 440 |
| 2026-09 | 158 | 20 | 332 | 255 |
| 2026-10 | 88 | 11 | 120 | 87 |
| 2026-11 | 14 | 6 | 41 | 31 |

- 마지막 사용자 메시지: 2026-11-18 18:54 KST.
- 내부 테스트 트래픽을 구분하지 않은 값이다. 실사용자만 센 값은 9월 세션 해부(실유저 17명, 9/1~9/23) 외에는 없다.
- Amplitude 마지막 성공 리포트(11-22 생성): 11-16, 11-18에 각 1명 접속.

### 1-4. 코드 상태 (`origin/dev` 1e37968)

- `uv run ruff check .`, `uv run ruff format --check .` 통과.
- `uv run pytest --ignore=tests/eval`: 1,829 passed, 351 skipped (로컬 Docker 없어 testcontainers 테스트 skip).
- 마지막 dev 배포: 2026-11-27 (#320, #322, #323, #324, #326 머지).

## 2. AI 담당 범위에서 만든 것과 측정 결과

측정 조건을 같이 적는다. 평가셋은 전부 자체 제작이며 채점 방식은 표에 명시한다.

### 2-1. 검색 엔진

| 작업 | 배포 | 측정 결과 | 조건 |
|---|---|---|---|
| 정밀 필터 `p_subcategory` | PR #145/#146, 2026-07-15 | subcat_hit 49% → 100% (20/20 쿼리) | 골든셋 p8 20쿼리, 자동 지표, 운영 컨테이너에서 실행. 100%는 필터가 보장하는 값이라 자기증명 성격 |
| 성별 하드필터 `p_gender` | PR #149, 2026-07-16 | 여성 전용 상품 혼입 71/400 (17.8%) → 0/400 | 남성 매트릭스 40쿼리 × top-10, DB gender 배열 대조 |
| 상황 쿼리 멀티 확장 | PR #151, 2026-07-16 | 사람 판정 S율 54.5% → 81.8% (11쿼리) | 사람(본인) 판정. 레이턴시 1.5s → 6s(콜드) |
| 이미지+텍스트 하이브리드 RPC (`search_products_hybrid_v1`, w_text=0.3) | PR #175, 2026-08-03 라이브 활성 | 평균 precision@15 0.70 → 0.79 (color 0.73→0.84, 소재 0.62→0.70, 패턴 0.75→0.84) | 여성 172쿼리, `feature_metadata` 구조화 자동 채점, 실파이프라인 flag OFF/ON. 회귀 0 |
| 속성 정렬 재정렬 (attr_rerank) | 2026-09 | 하이브리드 기준 축 평균 0.829 → 0.886 (소재 0.78→0.91) | `tests/eval/results/hybrid_channel_attr_rerank-{off,on}_8418693_20260929.json`, 19~20쿼리/축, 자동 채점 |
| 상품명 채널 (`p_name_query`) | PR #313/#320, 2026-10~11 | 상품명 지목 e2e P2 0.51 → 0.68~0.69 | 2026-10-17~18 측정, 59쿼리 precision 불변. 0.82는 name_query 직접 주입 상한값 |
| 가격 조건 RPC 하드필터 | **PR #321 미머지** | 미측정 | dev DB 로그 기준 가격 조건 호출 62건 중 0건 4건·1~4건 18건 |

### 2-2. 상품 Enrichment (VLM 피처)

- 연구실 GPU 서버(RTX 3090×2, vLLM 0.11.0, Qwen3-VL-30B-A3B AWQ)에서 132,895건 enrich (2026-07-28~29, 커버리지 98.9%, 약 1.9 items/s).
- `public.product_features` 적재 + FashionSigLIP 텍스트 임베딩 131,058건. 이후 신규 상품 증분 포함해 2026-11-29 현재 253,027건.
- fashion_v2.6 스키마(`product_features_v26`, 비어패럴 조건부 축·계절·소매 등) 242,388건.
- gender 축은 VLM이 unisex로 과소판정(크롤러 확정 195건 중 106건을 unisex로 흘림)하여 전면 백필 폐기. 크롤러 gender 우선, 빈 곳만 URL/VLM 보강으로 확정 (2026-08-02).
- 레포: `endurance-ai/kiko-enrichment` (PR #1 `feat/gender-v1.2` 미머지).

### 2-3. 취향 프로파일 (feature 축)

- 팀 style_node 취향 엔진을 미러링해 color/fit/material/pattern/neckline 축 추가 (migration 0022, PR #164).
- 큐레이션 재랭킹(PR #169), 앱 검색 재정렬(PR #170), 검색결과 학습(PR #171), 적응형 축 마스킹(PR #173) 배선. 전부 dev 머지.
- 재정렬 가중이 base 유사도 격차보다 커서 순위를 뒤집던 문제를 실측(feature 항 top-5 attribute precision 순효과 -0.085)하고 가중 0.15 → 0.06으로 강등. 강등 후 순효과 -0.051.

### 2-4. 에이전트 (ReAct 루프, 라우팅, refine)

| 측정 | 결과 | 조건 |
|---|---|---|
| 라우팅 e2e (44케이스, 정답지 v1.1, 2026-10-02) | Haiku 4.5 성공 84.1% / Sonnet 4.5 라우터 100% | `tests/eval/routing_eval.py`, 규칙 채점, runs=1. 2026-09-28 측정은 81.8% / 95.5% |
| 라우팅 격리 (3회 평균) | Haiku 75.0% / Sonnet 97.7% | 같은 정답지, 2026-10-02 |
| 모델 티어링 | 라우팅 턴만 상위 모델로 보내는 옵션 구현 (PR #278, config 게이트, 기본 OFF) | 운영 적용 여부 확인 못 함 |

- 9월 실유저 17명 세션 해부(2026-09-23)에서 나온 문제 중 수정 완료: 가짜 재검색(#302), 영어 전환(#307), 결과 전부 기본 상품일 때 0장(#306), 연결 끊김 시 답변 미저장(#298), Reflexion이 직전 결과를 채점(#295), refine 조건 상속(#324).
- 같은 해부에서 나온 문제 중 처리 여부 확인 못 함: "스웨이드 자켓"이 브랜드 SUADE로 잡히는 별칭 충돌, 필터 없는 "hoodie men" 0건.

### 2-5. 평가 인프라 (전부 자체 제작)

| 하네스 | 위치 | 채점 |
|---|---|---|
| 골든셋 문형 평가 (여성 172 / 남성 140 쿼리) | `scripts/goldenset/`, 결과 `GOLDENSET-RESULTS.md` | 사람 판정 S/M/F + 자동 지표 |
| 검색 품질 회귀 | `tests/eval/search_quality_eval.py` + `search_quality_dataset.json` | 규칙(키워드·색·핏 적중) |
| 하이브리드 채널 기여 | `tests/eval/hybrid_channel_eval.py` | `feature_metadata` 자동 |
| 라우팅 | `tests/eval/routing_eval.py` + `routing_dataset.json` | 규칙 |
| 가드레일 / 멀티턴 | `tests/eval/guardrail_eval.py`, `multiturn_eval.py` | 규칙 |
| refine 상속 재생 | `tests/eval/refine_inherit_replay.py` | 로그 재생 |

측정 시 주의: 재생·e2e 하네스에서 chat_id를 고정하면 Postgres 세션과 Redis 노출 기록이 다음 실행에 샌다. 실행마다 다른 chat_id를 써야 한다.

### 2-6. 운영 계측

- Amplitude 이벤트 계측 수정 (모바일 PR #57/#58, OTA 1.1.1) 및 일일 리포트 자동화 (2026-07-24~11-29).
- 9월 실유저 세션 턴별 복원 아티팩트 (2026-09-23).

## 3. 남은 것

### 3-1. 열린 PR

| 레포 | PR | 내용 | 상태 |
|---|---|---|---|
| ai-server | #321 `fix/price-in-rpc` | 가격 조건을 RPC 하드필터로 (SQL + Python, +1167/-130) | 2026-10-18 이후 리뷰 없음. 워크트리 `~/Desktop/ai-server-price-rpc` |
| ai-server | #319 `fix/attr-arg-normalize` | 속성 인자 카탈로그 어휘 정규화 | #318 위에 쌓은 PR. #318은 머지됨 |
| ai-server | #325 `fix/attr-arg-synonyms` | #319와 같은 문제의 다른 구현 | #319와 둘 중 하나만 필요 |
| ai-server | #187 `feat/curation-cross-section-brand-cap` | 큐레이션 피드 전역 브랜드 캡 | Draft, 2026-08 작성. 큐레이션은 백엔드 영역 |
| kiko.ai-mobile | #80, #86 | 채팅 카드 보존 픽스, 브랜드관 진입 이벤트 | 2026-09-15/23 이후 정체 |
| kiko-enrichment | #1 `feat/gender-v1.2` | gender 축 스키마 | 백필 폐기 결정으로 머지 실익 낮음 |

### 3-2. 로컬에 남은 미커밋 작업 (`~/Desktop/ai-server` 메인 워크트리, 브랜치 `feat/web-explore-more-cards`)

- `docs/INTENT_INTERPRETER.md`, `docs/TOKEN_OPTIMIZATION.md` (2026-08-19 설계 메모, 미추적)
- `scripts/vision_eval.py`, `scripts/vision_bench/` (Haiku vs Qwen 비전 벤치, 2.4MB), `scripts/eval/mine_langfuse_failures.py`
- `tests/test_chat_service_session_isolation.py`, `tests/eval/search_quality_dataset.json.bak`
- `scripts/goldenset/out/` 결과 4.1MB, `tests/eval/results/` 8월 측정분 3개
- PR 없이 남은 로컬 브랜치: `feat/eval-image-cases`, `fix/b8-multi-person-vision`, `fix/b15-refine-token-dedup`, `fix/b23-gender-auto-injection`. 닫힌 PR 브랜치: `feat/personalized-color-clarify`(#174), `feat/curation-recent-views`(#183), `feat/web-guest-tier`(#230)

### 3-3. 낡은 문서

| 문서 | 문제 |
|---|---|
| `docs/features/search-engine.md` | RPC 시그니처에 `p_color_family`, `p_gender` 누락. `search_products_hybrid_v1`(p_w_text, p_name_query, p_pool) 미기재. 실제 시그니처는 `sql/functions/*.sql` |
| `docs/infra/env.md`, `docs/infra/deployment.md` | 임베딩을 Modal 전제로 설명. 실제 운영은 연구실 GPU 서버(Tailscale) |
| `~/Desktop/KikoAI/kikoai-handoff/ai/README.md` (2026-05-26, 한상호) | 텔레그램 봇 전제. 2026-08-27 v1.6.0에서 텔레그램 채널 제거됨. "eval 인프라 DROP" 서술도 현재와 다름 |
| `README.md` | 2026-11-29 이 PR에서 정정 (Supabase/pgroonga/RRF/v5 서술 제거) |

## 4. 종료 체크리스트

인프라 중단 순서는 `kikoai-handoff/infra/09-operations.md` C-3 절을 기준으로 한다.

### 4-1. 백엔드·인프라 담당과 합의 필요 (김재관)

- [ ] dev-ai, dev-app EC2 중지 전 스냅샷 (DB 백업 포함) 후 중지 또는 종료
- [ ] ALB, Route53(`kikoai.me`), ACM, ECR 이미지, S3/CloudFront 업로드 버킷 처리
- [ ] Langfuse 트레이스 보존 여부 결정 (dev-ai 컨테이너 안 ClickHouse/Postgres)
- [ ] LiteLLM 마스터 키, Bedrock 사용 중단, OpenAI/Apify 키 폐기
- [ ] 앱스토어 앱 상태 (iOS 1.2.4)

### 4-2. AI 담당 (최윤영)

- [x] 맥북 launchd Amplitude 리포트 해제 (2026-11-29)
- [x] 머지 완료 워크트리 15개 제거, 머지 완료 로컬 브랜치 106개 삭제 (2026-11-29)
- [ ] 연구실 GPU 서버: 접속 복구 후 vLLM·임베딩 서빙 tmux 종료, `~/kiko-vlm/` 결과물 백업, GPU 반납, deploy key 회수
- [ ] Tailscale 노드 `gpusystem`, `dev-ai-ec2` 제거
- [ ] Modal 워크스페이스에 임베딩 앱이 남아 있는지 확인 (로컬에 modal CLI 없어 확인 못 함)
- [ ] 열린 PR 4건 처분 결정 (머지 또는 close)
- [ ] 3-2의 미커밋 파일 중 남길 것 커밋 또는 삭제

## 5. 자료 위치

- 코드: `endurance-ai/ai-server` (기본 브랜치 `dev`, 머지 = 배포), `endurance-ai/kiko-enrichment`, `endurance-ai/kiko.ai-mobile`
- 인수인계 문서(인프라 정본): `~/Desktop/KikoAI/kikoai-handoff/`
- 서버 접속 키: `~/Desktop/KikoAI/kikoai-dev-servers/kikoai-key.pem`
- 평가 결과 원본: `scripts/goldenset/out/`, `tests/eval/results/`
- 아티팩트: 9월 세션 해부 https://claude.ai/artifact/UPsQWwu4GXLabt3Rh5rz2q
