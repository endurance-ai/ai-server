"""LLM을 거치지 않는 결정적 바로가기: 브랜드 유사 요청, 브랜드명만 입력한 요청.

`app/agents/react_loop.py` 에서 분리했다. 루프 본체는 react_loop 에 있다.
"""

from __future__ import annotations

import logging
import re
from typing import Any, Final

from app.agents._loop_support import _args_summary
from app.agents._turn_context import _BRAND_SIMILAR_MARKER_RE, _pin_window_rejected, _scan_brand_for_pin
from app.agents._user_message import _is_short_affirmative
from app.channels.lang import session_lang
from app.graphs.state import WorkingState

logger = logging.getLogger(__name__)

# 제외·부정 마커 — "자라 빼고"·"자라 말고"·"자라 별로" 는 그 브랜드를 빼거나 싫다는 뜻이다.
# 맨-브랜드 라우터가 이를 브랜드 검색으로 가로채면 정반대 결과가 나간다(라우팅 eval
# delta_exclude, 2026-09-28) → LLM(refine exclude / update_taste)에 맡긴다.
_BRAND_NEGATION_RE: Final[re.Pattern[str]] = re.compile(
    r"^(?:빼|제외|말고|말구|싫|별로|아닌)|^(?:except|without|exclude|no|not)$", re.IGNORECASE
)
# 모바일 핀 상품 칩 프리픽스 "[#12345 · brand · name · ₩price]" — 이 턴은 '이 상품과
# 비슷한'(PDP 유사상품) 의도라 search_products 의 상품 임베딩 앵커가 처리해야 한다.
_PINNED_CHIP_RE: Final[re.Pattern[str]] = re.compile(r"^\[#\d")


# 유사 마커·조사 — 토큰 끝에 붙은 걸 떼어 품목/필러 판정("후드집업처럼" → 후드집업).
_SIMILAR_SUFFIXES: Final[tuple[str, ...]] = (
    "스타일로",
    "스타일",
    "처럼",
    "같은",
    "같이",
    "느낌의",
    "느낌",
    "감성",
    "이나",
    "으로",
    "들",
    "로",
    "을",
    "를",
    "은",
    "는",
    "이",
    "가",
    "도",
    "의",
)
_SIMILAR_FILLER: Final[frozenset[str]] = frozenset(
    {"같은", "비슷한", "비슷", "느낌", "처럼", "스타일", "감성", "st", "옷", "브랜드", "추천해", "있을까", "알려줘"}
)


def _brand_similar_parts(raw: str) -> tuple[str | None, list[str]]:
    """유사 요청 원문 → (품목어, 서술 토큰들). 브랜드 토큰·마커·필러는 버린다.

    brand-similar 결정론 경로의 범위를 가른다: 서술이 없으면("이니어 같은 후드집업")
    결정론으로 처리하고, 서술이 있으면("얇고 가벼운 … 찾고있어") LLM 루프에 맡긴다.
    """
    from app.infrastructure.repositories.brand_node_cache import resolve_brand_window, split_brand_label
    from app.infrastructure.repositories.category_family import garment_family

    tokens = split_brand_label(raw).split()
    n = len(tokens)
    brand_idx: set[int] = set()
    for i in range(n):
        for span in (3, 2, 1):
            if i + span <= n and resolve_brand_window(tokens, i, span):
                brand_idx.update(range(i, i + span))
                break
    garment: str | None = None
    descriptors: list[str] = []
    for k, tok in enumerate(tokens):
        if k in brand_idx:
            continue
        t = _norm_filler(tok)
        forms = [t] + [t[: -len(sfx)] for sfx in _SIMILAR_SUFFIXES if t.endswith(sfx) and len(t) > len(sfx)]
        if any(f in _SIMILAR_FILLER or _is_brand_req_filler(f) for f in forms):
            continue
        hit = next((f for f in forms if garment_family(f)), None)
        if hit:
            garment = garment or hit
            continue
        # 브랜드 토큰에 조사가 붙은 경우("유니클로나", "룰루레몬이나")도 브랜드로 본다.
        if any(f and resolve_brand_window([f], 0, 1) for f in forms[1:]):
            continue
        descriptors.append(tok)
    return garment, descriptors


def _detect_brand_similar_intent(state: WorkingState, sess: Any) -> str | None:
    """원문에 [카탈로그 브랜드(fuzzy)] + [유사 마커]가 있으면 seed 브랜드명을 반환.

    Haiku 가 "X 같은/비슷한 옷" 을 search_products(similar_to_brand)로 안 잡고
    web_search(G2)/clarify(G5)로 흘리는 문제(실트레이스 chat 4362450883795240354)를
    프롬프트 이전 단계에서 결정론적으로 차단(SPEC-SEARCH-BRAND-SIMILAR-001). 콜백/
    이미지/짧은긍정/후속참조 턴은 제외. 마커 게이트가 fuzzy 스캔 오탐의 1차 방어.
    미검출/미확신 → None(일반 루프로 진행). 절대 raise 안 함."""
    try:
        if state.image_url:
            return None
        msg = state.message
        if msg is None or getattr(msg, "callback_data", None):
            return None
        raw = (msg.text or "").strip()
        # 핀 상품 칩("[#12345 · TAEY · …] 비슷한 거")은 '이 상품과 비슷한'(PDP 유사상품)
        # 의도라 상품 임베딩 앵커(search_products _PINNED_PID_RE 경로)가 처리해야 한다.
        # 칩의 브랜드명을 긁어 '브랜드 유사'로 가로채면 안 됨(실버그: TAEY 40장 쏟음).
        if _PINNED_CHIP_RE.match(raw):
            return None
        # 긴 문장은 상황쿼리/자유대화일 확률 ↑ → 오발 방지로 제외.
        if not raw or len(raw) > 80:
            return None
        if not _BRAND_SIMILAR_MARKER_RE.search(raw):
            return None
        # ⚠️ _is_followup_reference 는 쓰지 않는다 — followup 토큰에 '비슷'이 들어
        # 있어서 brand-similar 의 핵심 마커('X 비슷한')를 전부 followup 으로 오판,
        # 라우터가 항상 스킵됐다(실트레이스 chat 4362450883795240354, 14:51).
        # 아래 브랜드 검출이 있으면 그 자체가 "프리어 결과 참조"가 아니라 "새
        # 브랜드 기준 유사검색" 의도라 followup 가드는 불필요하고 해롭다.
        if _is_short_affirmative(raw):
            return None
        from app.infrastructure.repositories.brand_node_cache import scan_text_for_brand_fuzzy

        names = scan_text_for_brand_fuzzy(raw)
        if not names:
            return None
        # 브랜드·품목·마커·필러 외의 서술("얇고 가벼운", "찾고있어")이 있으면 결정론
        # 경로가 그 조건을 버린다 — LLM 루프에 맡긴다(similar_to_brand + 속성을 함께 씀).
        if _brand_similar_parts(raw)[1]:
            return None
        return names[0]  # canonical; dispatch 가 다시 resolve 한다
    except Exception:  # noqa: BLE001 — 라우팅 보정은 부가 기능, 루프를 막지 않는다
        logger.debug("[brand-similar route] detect skipped", exc_info=True)
        return None


async def _run_brand_similar_shortcircuit(
    seed: str, state: WorkingState, sess: Any, ctx: dict[str, Any]
) -> dict[str, Any] | None:
    """검출된 seed 로 search_products(similar_to_brand)를 직접 실행하고 respond 로
    카드까지 보낸다. 0결과/실패면 None 반환 → 일반 LLM 루프로 폴백(브로드닝 등)."""
    from app.agents.tools.respond import dispatch as respond_dispatch
    from app.agents.tools.search_products import dispatch as sp_dispatch

    lang = ctx.get("lang") or session_lang(sess)
    args: dict[str, Any] = {"similar_to_brand": seed, "text_query": "clothes"}
    # "이니어 같은 후드집업" — 품목이 있으면 family 필터 + 영문 힌트로 건다. 없으면
    # 전 카테고리("clothes")로 브랜드 결만 본다(기존 동작).
    raw = (state.message.text or "") if state.message else ""
    garment = _brand_similar_parts(raw)[0]
    if garment:
        from app.infrastructure.repositories.category_family import (
            SMALL_LEATHER_GOODS_TERMS,
            garment_family,
            garment_query_en,
        )

        args["category"] = garment_family(garment)
        args["text_query"] = garment_query_en(garment) or args["category"]
        if args["category"] == "bags":  # bags family 에 섞인 지갑류 제외(맨-브랜드 경로와 동일)
            args["exclude_keywords"] = list(SMALL_LEATHER_GOODS_TERMS)
    logger.info("🎯 [brand-similar route] deterministic seed=%r garment=%r", seed, garment)
    result = await sp_dispatch(args, ctx)
    ok = bool(result.get("ok"))
    cnt = int(result.get("candidates_count") or 0)
    err = result.get("error")
    hist = [{"tool_name": "search_products", "args": _args_summary(args)}]
    if ok and cnt > 0:
        text = (
            f"{seed} 결이 비슷한 것들 찾아봤어. 마음에 드는 거 있으면 더 좁혀줄게."
            if lang == "ko"
            else f"Here are pieces with a similar vibe to {seed}. Tell me if you want to narrow it down."
        )
        try:
            await respond_dispatch({"text": text}, ctx)
        except Exception as exc:  # noqa: BLE001
            logger.warning("[brand-similar route] respond failed: %r", exc)
        return {
            "agent_iterations": 1,
            "agent_status": "completed",
            "tool_call_history": hist,
            "response_text": text,
        }
    logger.info("[brand-similar route] fallthrough (ok=%s cnt=%d err=%r) → 일반 루프", ok, cnt, err)
    return None


# 맨-브랜드 요청에서 브랜드 토큰 외에 무시할 필러(조사/동사/일상어). 정규화 후 대조.
_BRAND_REQ_FILLER: Final[frozenset[str]] = frozenset(
    {
        "보여줘",
        "보여",
        "보여줄래",
        "보여주라",
        "줘",
        "찾아줘",
        "찾아",
        "찾아봐",
        "추천",
        "추천해줘",
        "해줘",
        "좀",
        "신상",
        "신상품",
        "있어",
        "있나",
        "없어",
        "제품",
        "옷",
        "거",
        "것",
        "응",
        "네",
        "그",
        "이",
        "좋아",
        "어때",
        "골라줘",
        "골라",
        "보고싶어",
        "궁금해",
        "궁금",
        "new",
        "님",
        "요",
    }
)


def _norm_filler(tok: str) -> str:
    return re.sub(r"[^\w가-힣]", "", tok).lower()


def _is_brand_req_filler(tok: str) -> bool:
    """필러 토큰인지. '브랜드'·'브랜드꺼'처럼 브랜드 명시 라벨도 필러로 친다 —
    "스웨이드 브랜드 자켓"에서 라벨이 남은 토큰으로 세지면 품목('자켓')을 못 잡고,
    "스웨이드 브랜드"의 검색어가 '브랜드'라는 무의미어가 된다."""
    t = _norm_filler(tok)
    return t in _BRAND_REQ_FILLER or t.startswith("브랜드") or t == "brand"


def _detect_bare_brand_request(state: WorkingState, sess: Any) -> dict[str, Any] | None:
    """맨-브랜드 요청("글로니 보여줘", "마뗑킴")을 결정론적으로 검색으로 보낸다.

    Haiku 가 낯선 브랜드를 되묻는(respond) 문제(실제 프로덕션 "글로니가 뭐냐").
    원문이 카탈로그 브랜드로 EXACT 스캔되고, 브랜드 토큰 외 나머지가 필러/품목
    1개 이하뿐이면 search_products(brand) 강제. 유사마커('같은/비슷')는 brand-similar
    라우터가 처리하므로 제외. fuzzy 아닌 EXACT 스캔만 — bare 라우팅은 보수적으로
    (오타는 LLM 폴백). 콜백/이미지/장문 턴 제외. 미검출 → None."""
    try:
        if state.image_url:
            return None
        msg = state.message
        if msg is None or getattr(msg, "callback_data", None):
            return None
        raw = (msg.text or "").strip()
        # 핀 상품 칩은 상품 앵커 경로가 처리 — 라우터가 칩 브랜드로 가로채지 않는다.
        if _PINNED_CHIP_RE.match(raw):
            return None
        if not raw or len(raw) > 40:
            return None
        if _BRAND_SIMILAR_MARKER_RE.search(raw):
            return None
        from app.infrastructure.repositories.brand_node_cache import (
            _labeled_as_brand,
            attribute_shadows_brand,
            resolve_brand_window,
            split_brand_label,
        )
        from app.infrastructure.repositories.category_family import garment_family

        # 핀과 같은 오탐 가드를 쓴다(2026-10-18). 거르지 않은 스캔은 'y2k top' 의 'top' 을
        # 브랜드 별칭으로 잡아 The Open Product 브랜드 검색으로 보냈다(dev 60일 고유 발화
        # 241건 중 라우팅 17건, 오탐 1건).
        names = _scan_brand_for_pin(raw)
        if not names:
            return None
        tokens = split_brand_label(raw).split()
        n = len(tokens)
        matched: set[int] = set()
        # resolve_brand_names 는 EXACT 키 조회(sub-scan 없음)라 '브랜드인 토큰 span'만
        # 정확히 잡는다. scan_text_for_brand 를 쓰면 "글로니 보여줘"가 sub-scan 으로
        # truthy 라 '보여줘'까지 브랜드 토큰으로 오표기됨(label 오염).
        # 속성어 1어절('스웨이드' 등)은 스캔과 같은 기준으로 브랜드 토큰에서 뺀다 —
        # "자라 스웨이드 자켓"의 '스웨이드'가 SUADE 로 먹히지 않고 남은 토큰(속성)이 된다.
        for i in range(n):
            for span in (3, 2, 1):
                if span == 1 and attribute_shadows_brand(tokens, i):
                    continue
                if i + span > n:
                    continue
                labeled = _labeled_as_brand(tokens, i) or _labeled_as_brand(tokens, i + span - 1)
                if _pin_window_rejected(tokens[i : i + span], labeled=labeled):
                    continue
                if resolve_brand_window(tokens, i, span):
                    matched.update(range(i, i + span))
                    break
        if any(_BRAND_NEGATION_RE.match(_norm_filler(tokens[k])) for k in range(n) if k not in matched):
            return None
        remaining = [tokens[k] for k in range(n) if k not in matched and not _is_brand_req_filler(tokens[k])]
        # 브랜드 토큰 + 필러 외 실질 토큰이 2개 이상이면 단순 브랜드요청이 아님(비교/질문 등) → LLM.
        if len(remaining) > 1:
            return None
        label = " ".join(tokens[k] for k in sorted(matched)) or (names[0] if names else "")
        text_query = remaining[0] if remaining else "clothing"
        # 남은 한 토큰이 품목어면 family 필터로 건다("자라 아우터" → outerwear).
        # 이전엔 품목어가 text_query 에만 실려 브랜드 전 상품이 쏟아졌다(9월 세션:
        # 마르지엘라 보스턴백 → 신발·티 40건, 자라 아우터 → 원피스·바지).
        garment = remaining[0] if remaining else None
        family = garment_family(garment) if garment else None
        return {
            "brand": names[0],
            "text_query": text_query,
            "label": label,
            "garment": garment if family else None,
            "family": family,
        }
    except Exception:  # noqa: BLE001 — 라우팅 보정은 부가 기능, 루프를 막지 않는다
        logger.debug("[bare-brand route] detect skipped", exc_info=True)
        return None


async def _run_bare_brand_shortcircuit(
    req: dict[str, Any], state: WorkingState, sess: Any, ctx: dict[str, Any]
) -> dict[str, Any] | None:
    """검출된 맨-브랜드 요청을 search_products(brand)로 직접 실행 + respond. 0결과/실패면
    None → 일반 루프 폴백."""
    from app.agents.tools.respond import dispatch as respond_dispatch
    from app.agents.tools.search_products import dispatch as sp_dispatch

    lang = ctx.get("lang") or session_lang(sess)
    label = req.get("label") or req.get("brand")
    family = req.get("family")
    garment = req.get("garment") or ""
    if family:
        return await _run_bare_brand_garment(req, label, family, garment, lang, ctx)
    # 브랜드 상품 몇 개 + 결이 비슷한 다른 브랜드로 채운다(그 브랜드만 쏟지 않도록).
    args: dict[str, Any] = {
        "brand": req["brand"],
        "text_query": req.get("text_query") or "clothing",
        "append_similar_brand": True,
    }
    logger.info("🎯 [bare-brand route] deterministic brand=%r label=%r (+similar)", req["brand"], label)
    result = await sp_dispatch(args, ctx)
    ok = bool(result.get("ok"))
    cnt = int(result.get("candidates_count") or 0)
    err = result.get("error")
    hist = [{"tool_name": "search_products", "args": _args_summary(args)}]
    if err == "awaiting_gender":
        return {"agent_iterations": 1, "agent_status": "completed", "tool_call_history": hist, "response_text": None}
    if ok and cnt > 0:
        text = (
            f"{label} 상품이랑, 결이 비슷한 다른 브랜드도 같이 골라봤어. 마음에 드는 거 있어?"
            if lang == "ko"
            else f"Here are {label} picks plus a few similar brands. See anything you like?"
        )
        try:
            await respond_dispatch({"text": text}, ctx)
        except Exception as exc:  # noqa: BLE001
            logger.warning("[bare-brand route] respond failed: %r", exc)
        return {"agent_iterations": 1, "agent_status": "completed", "tool_call_history": hist, "response_text": text}
    logger.info("[bare-brand route] fallthrough (ok=%s cnt=%d err=%r) → 일반 루프", ok, cnt, err)
    return None


async def _run_bare_brand_garment(
    req: dict[str, Any], label: str, family: str, garment: str, lang: str, ctx: dict[str, Any]
) -> dict[str, Any] | None:
    """ "브랜드 + 품목"(자라 아우터, 팔로마 울 가방) 요청 — 품목을 family 필터로 건다.

    브랜드에 그 품목이 있으면 브랜드+family 검색. 없으면 먼저 "없다"고 말하고,
    결이 비슷한 다른 브랜드의 같은 품목을 보여준다(similar_to_brand + family).
    무관한 상품으로 채우지 않는다 — 9월 세션에서 첫 턴의 필러가 신뢰를 가장 크게
    깎았다. 조회 실패·0건이면 None → 일반 루프 폴백."""
    from app.agents.tools.respond import dispatch as respond_dispatch
    from app.agents.tools.search_products import _lookup_profile_gender
    from app.agents.tools.search_products import dispatch as sp_dispatch
    from app.graphs.nodes.pick_item import _FAMILY_LABEL_KO
    from app.infrastructure.repositories.brand_node_cache import resolve_brand_names
    from app.infrastructure.repositories.category_family import SMALL_LEATHER_GOODS_TERMS, garment_query_en
    from app.providers.database import DatabaseProvider

    names = resolve_brand_names(req["brand"]) or [req["brand"]]
    # 존재 판정은 검색과 같은 성별로 — 남성 유저의 "팔로마 울 가방"(여성 전용)은 '없음'.
    req_gender = ctx.get("req_gender")
    gender = req_gender if req_gender in ("men", "women", "unisex") else _lookup_profile_gender(ctx)
    # 가방 요청이면 bags family 에 섞인 지갑류를 판정·결과 양쪽에서 뺀다 — 9/11
    # "마르지엘라 보스턴백"(남성)의 마르지엘라 'bags' 재고는 전부 지갑·카드지갑이었다.
    exclude = SMALL_LEATHER_GOODS_TERMS if family == "bags" else ()
    has = await DatabaseProvider.brand_has_family(names, family, gender, exclude)
    # 영문 품목 힌트로 family 안에서 순위를 잡는다('보스턴백' → boston duffle bag).
    query = garment_query_en(garment) or family
    extra: dict[str, Any] = {"exclude_keywords": list(exclude)} if exclude else {}
    if has is None:
        logger.info("[bare-brand route] family check failed brand=%r family=%s → 일반 루프", req["brand"], family)
        return None
    # 품목어가 family 라벨보다 좁으면('보스턴백' vs 가방) '구체 품목' 요청이다.
    family_ko = _FAMILY_LABEL_KO.get(family, garment)
    specific = garment != family_ko
    if has:
        # 필터는 family 단위라 '보스턴백'을 콕 집진 못한다(가방 중 영문 힌트에 가까운 순).
        args: dict[str, Any] = {"brand": req["brand"], "text_query": query, "category": family, **extra}
        if lang != "ko":
            text = f"Here are {label} {garment} picks. See anything you like?"
        elif specific:
            text = f"{label} {family_ko} 중에서 {garment}에 가까운 걸로 골라봤어. 마음에 드는 거 있어?"
        else:
            text = f"{label} {garment} 골라봤어. 마음에 드는 거 있어?"
    elif specific:
        # 구체 품목은 품목이 우선 — 브랜드 centroid 앵커는 텍스트를 무시하므로(신발 포함
        # 브랜드 평균 벡터) '보스턴백'이 순위에 안 실린다. 품목 텍스트 검색으로 간다.
        args = {"text_query": query, "category": family, **extra}
        text = (
            f"지금 카탈로그엔 {label} {garment} 상품이 없어. 대신 다른 브랜드 {garment} 상품을 골라봤어."
            if lang == "ko"
            else f"We don't carry {label} {garment} right now — here are {garment} from other brands."
        )
    else:
        args = {"similar_to_brand": req["brand"], "text_query": query, "category": family, **extra}
        text = (
            f"지금 카탈로그엔 {label} {garment} 상품이 없어. 대신 {label} 느낌의 다른 브랜드 {garment} 상품을 골라봤어."
            if lang == "ko"
            else f"We don't carry {label} {garment} right now — here are {garment} from brands with a similar feel."
        )
    logger.info(
        "🎯 [bare-brand route] brand=%r family=%s has=%s → %s",
        req["brand"],
        family,
        has,
        "brand+family" if has else "similar+family",
    )
    result = await sp_dispatch(args, ctx)
    hist = [{"tool_name": "search_products", "args": _args_summary(args)}]
    if result.get("error") == "awaiting_gender":
        return {"agent_iterations": 1, "agent_status": "completed", "tool_call_history": hist, "response_text": None}
    if not result.get("ok") or int(result.get("candidates_count") or 0) == 0:
        logger.info("[bare-brand route] garment path empty (err=%r) → 일반 루프", result.get("error"))
        return None
    try:
        await respond_dispatch({"text": text}, ctx)
    except Exception as exc:  # noqa: BLE001
        logger.warning("[bare-brand route] respond failed: %r", exc)
    return {"agent_iterations": 1, "agent_status": "completed", "tool_call_history": hist, "response_text": text}
