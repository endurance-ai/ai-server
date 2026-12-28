"""턴 컨텍스트(ctx) 구성: Vision 선택 결과, 브랜드 고정, 후속 지시 판정.

`app/agents/react_loop.py` 에서 분리했다. 루프 본체는 react_loop 에 있다.
"""

from __future__ import annotations

import logging
import re
import time
from typing import Any, Final

from app.channels.lang import session_lang
from app.graphs.state import WorkingState
from app.infrastructure.memory.taste_profile import user_key_for

logger = logging.getLogger(__name__)


def _selected_vision_category(state: WorkingState, sess: Any) -> str | None:
    """The selected Vision item's garment `category` (the SPEC-VISION-UNIFY-001
    7-enum value: Outer/Top/Bottom/Shoes/Bag/Dress/Accessories).

    This is the REAL Vision garment category — distinct from
    `vision_outfit_style_node_primary` (a brand STYLE-NODE letter A–Z, NOT a
    garment category). Resolution mirrors `_build_user_message`'s pick logic:
      1. picked multi-item → `_detected_items()[selected_item_index]["category"]`
         (the dict carries `category` per vision.py:413 → derive_legacy_dict);
      2. single Vision item → `state.vision_selected_item.category` (the
         Vision v2 item; falls back to the legacy detected_items[0] dict).

    Photo-turn gate (2026-05-20, vision_category leak fix): vision context
    is only valid for THIS turn when the turn is photo-driven —
      - `state.image_url` set → fresh image resolved this turn, OR
      - `state.selected_item_index` set → picker callback active this turn
        (pick_item node already populated the WorkingState fields).
    A plain text turn ("그레이 반팔 티셔츠 찾아줘") MUST return None even
    when `sess.detected_items` still carries a previous photo's Vision items —
    otherwise the stale category (e.g. "Outer" from a prior bomber-jacket
    photo) leaks into the new search and the family gate rejects every
    t-shirt result. Live trace 2026-05-20.

    Returns None on text-only / no-Vision turns → downstream
    `to_canonical_family(None)` → `other` → family gate skipped (correct
    graceful behavior; never fabricate a category).
    """
    return _selected_vision_item_value(state, sess, "category")


def _selected_vision_subcategory(state: WorkingState, sess: Any) -> str | None:
    """The selected Vision item's `subcategory` (Vision v2 enum — e.g.
    "hoodie", "sneakers"). Same resolution + photo-turn gate as
    `_selected_vision_category` (stale-leak 방지 동일 적용). 2026-07-15:
    백엔드 products.subcategory 정규화에 맞춰 v6 `p_subcategory` 정밀
    필터로 플럼빙 — canonical vocab 매칭/fail-open 은
    search_service._resolve_precision_filters 담당."""
    return _selected_vision_item_value(state, sess, "subcategory")


def _selected_vision_item_value(state: WorkingState, sess: Any, key: str) -> str | None:
    """Shared resolution for selected-Vision-item fields (photo-turn gated)."""
    has_fresh_image = bool(state.image_url)
    has_picker_callback = state.selected_item_index is not None
    if not (has_fresh_image or has_picker_callback):
        return None

    items = _detected_items(state, sess)
    idx = state.selected_item_index
    if idx is not None and isinstance(idx, int) and 0 <= idx < len(items):
        val = items[idx].get(key)
        return str(val).strip() if val else None
    vsi = state.vision_selected_item
    if vsi is not None:
        val = getattr(vsi, key, None)
        if val:
            return str(val).strip()
    if items:
        val = items[0].get(key)
        return str(val).strip() if val else None
    return None


def _selected_vision_search_query(state: WorkingState, sess: Any) -> str:
    """Return the English searchQuery for the selected Vision item.

    When the user picked an item from the carousel, use that item's
    Vision-extracted searchQuery (English) as the seed text_query so
    search_products uses text embedding instead of the full outfit image.
    This prevents outfit-contamination (other garments in the photo leaking
    into results).

    Resolution order:
      1. state.selected_item_index — fresh pick callback this turn.
      2. state.vision_selected_item — same, structured object.
      3. sess.vision_selected_item_index + follow-up reference — multi-turn
         text follow-up ("다른 색상") where the user wants to keep refining
         the previously selected item.
    """
    items = _detected_items(state, sess)
    idx = state.selected_item_index
    if idx is not None and isinstance(idx, int) and 0 <= idx < len(items):
        sq = items[idx].get("searchQuery") or items[idx].get("searchQueryKo") or ""
        return str(sq).strip()
    vsi = state.vision_selected_item
    if vsi is not None:
        sq = getattr(vsi, "searchQuery", None) or getattr(vsi, "searchQueryKo", None) or ""
        return str(sq).strip()
    msg = state.message
    if msg and _is_followup_reference(msg.text, sess):
        sess_idx = getattr(sess, "vision_selected_item_index", None)
        if sess_idx is not None and isinstance(sess_idx, int) and 0 <= sess_idx < len(items):
            sq = items[sess_idx].get("searchQuery") or items[sess_idx].get("searchQueryKo") or ""
            return str(sq).strip()
    return ""


# 원문 브랜드 핀 전용 오탐 가드 (2026-10-17). 별칭 캐시에는 일반 단어와 겹치는 키가
# 있어 자유 문장을 스캔하면 엉뚱한 브랜드가 하드필터로 걸렸다. 상품명 지목 e2e 측정
# (P2 실패 44건 중 15건)에서 확인: 'in'→IS-NESS, 'the'→Tag Heuer Eyewear,
# '2'→Dsquared2, 'la'→Femme LA, 'Off White'→Off-White, 'NERO'→Nero, '갤러리'→1011GALLERY.
# 캐시 자체는 그대로 두고(명시 brand 인자 · 라우터 경로는 영향 없음) 핀을 걸 때만 거른다.
# 한글 2글자 브랜드(자라 · 푸마 · 디젤 · 아미)는 실제 브랜드라 길이 제한은 영문 · 숫자 창에만 건다.
_PIN_EN_STOPWORDS: Final[frozenset[str]] = frozenset(
    {
        "a", "an", "the", "in", "on", "at", "of", "for", "to", "and", "or", "with", "by", "from",
        "x", "vs", "la", "le", "les", "de", "du", "des", "el", "il", "my", "me", "it", "is", "no",
        "new", "off", "all", "one", "two", "set", "pack", "size", "free", "top", "item", "style",
    }
)  # fmt: skip
# 영어 색은 is_attribute_word 가 이미 판정한다. 여기엔 상품명에 자주 섞이는 외국어 색과
# 색 수식어만 둔다.
_PIN_COLOR_WORDS: Final[frozenset[str]] = frozenset(
    {
        "nero", "noir", "blanc", "bianco", "rosso", "rouge", "verde", "vert", "bleu", "blu",
        "gris", "grigio", "oro", "argento", "sky", "light", "dark", "deep", "pale", "neon", "multi", "mint",
    }
)  # fmt: skip
# 한글 별칭 키가 브랜드명의 일부(숫자 · 영문을 뺀 나머지)로만 만들어진 일반 단어.
# 예: 브랜드 '1011갤러리' 의 한글 키 정규화가 숫자를 지워 '갤러리'만 남았다.
_PIN_KO_GENERIC: Final[frozenset[str]] = frozenset(
    {"갤러리", "스튜디오", "스토어", "아카이브", "하우스", "클럽", "컴퍼니", "에디션", "오피스", "랩", "샵", "마켓"}
)


def _pin_window_rejected(window: list[str], *, labeled: bool = False) -> bool:
    """원문 스캔 창(1~3어절)이 핀으로 걸면 안 되는 일반 표현인지.

    `labeled` 는 창 바로 앞뒤에 '브랜드' 라벨이 붙은 경우다('스웨이드 브랜드'). 사용자가 브랜드라고
    밝혔으므로 불용어 · 색 · 속성어 규칙은 건너뛴다(scan_text_for_brand 의 라벨 예외와 같다)."""
    from app.infrastructure.repositories.brand_node_cache import (
        _filter_index,
        is_attribute_word,
        normalize_brand,
        normalize_brand_ko,
    )

    toks = [re.sub(r"[^0-9a-z가-힣]", "", t.lower()) for t in window]
    toks = [t for t in toks if t]
    if not toks:
        return True
    joined = "".join(toks)
    if not re.search(r"[가-힣]", joined) and len(joined) <= 2:
        return True
    if all(t.isdigit() for t in toks):
        return True
    if not labeled and all(t in _PIN_EN_STOPWORDS or t in _PIN_COLOR_WORDS or is_attribute_word(t) for t in toks):
        return True
    if len(toks) == 1 and joined in _PIN_KO_GENERIC:
        return True
    # 한 키로만 매칭된 경우 그 키 자체를 본다. 영문 키 정규화는 한글을 지워 '5만원' → '5',
    # '2월' → '2' 가 되고, 한글 키 정규화는 숫자를 지워 '1011갤러리' → '갤러리' 가 된다.
    text = " ".join(window)
    en_key, ko_key = normalize_brand(text), normalize_brand_ko(text)
    by_en, by_ko = bool(en_key) and en_key in _filter_index, bool(ko_key) and ko_key in _filter_index
    if by_en and not by_ko and (len(en_key) <= 2 or en_key.isdigit()):
        return True
    return by_ko and not by_en and ko_key in _PIN_KO_GENERIC


def _scan_brand_for_pin(text: str | None) -> list[str] | None:
    """scan_text_for_brand 와 같은 창 탐색에 `_pin_window_rejected` 를 더한 핀 전용 스캔.

    거부된 창은 건너뛰기만 하므로 같은 문장 안의 진짜 브랜드("글로니 in black")는 그대로 잡힌다."""
    from app.infrastructure.repositories.brand_node_cache import (
        _SCAN_STOPWORDS,
        _labeled_as_brand,
        attribute_shadows_brand,
        resolve_brand_window,
        split_brand_label,
    )

    if not text or not isinstance(text, str):
        return None
    tokens = split_brand_label(text).split()
    best_span = 0
    best_names: list[str] | None = None
    for i in range(len(tokens)):
        for span in (3, 2, 1):
            if i + span > len(tokens):
                continue
            if span == 1 and tokens[i].strip().lower() in _SCAN_STOPWORDS:
                continue
            if span == 1 and attribute_shadows_brand(tokens, i):
                continue
            labeled = _labeled_as_brand(tokens, i) or _labeled_as_brand(tokens, i + span - 1)
            if _pin_window_rejected(tokens[i : i + span], labeled=labeled):
                continue
            names = resolve_brand_window(tokens, i, span)
            if names and span > best_span:
                best_span = span
                best_names = names
    return best_names


def _build_ctx(state: WorkingState, sess: Any) -> dict[str, Any]:
    """Tool dispatch context — passed alongside args to every tool."""
    # When an item has been selected from the picker, clear image_url and
    # inject the selected item's Vision searchQuery as text_query.
    # This switches search_products from full-image embedding (whole outfit)
    # to text embedding (specific selected item), preventing outfit
    # contamination where other garments in the photo appear in results.
    selected_sq = _selected_vision_search_query(state, sess)
    if selected_sq:
        ctx_image_url = None  # force text-only path in search_products
        ctx_text_query = selected_sq
    else:
        ctx_image_url = state.image_url
        ctx_text_query = (state.message.text or "") if state.message else ""
        # 칩 없는 지시어 턴("더 비슷하게") — 앞서 고정한 상품 칩을 원문 앞에 붙여 툴의
        # _PINNED_PID_RE 앵커가 다시 걸리게 한다.
        _anchor_chip = _anchor_followup_chip(state)
        if _anchor_chip:
            ctx_text_query = f"{_anchor_chip} {ctx_text_query}"

    # 이번 턴이 clarify 답(clarify:<axis>:<value> 콜백)에서 시작됐는지 — 그렇다면
    # 2차 좁히기(subcategory 등)를 코드로 차단해 "큰 틀 한 번 → 상품" 을 강제한다.
    _cb = (state.message.callback_data or "") if state.message else ""

    # 브랜드 sticky 핀(결정론적): 에이전트가 낯선 국내 브랜드('글로니')를 search
    # 의 `brand` arg 로 안 넣는 문제 보정. 원문에서 브랜드를 감지하면 핀을 세팅,
    # clarify 답 같은 후속 턴('글로니 → (상의) → (바지)')에서 유지한다. 브랜드
    # 없는 fresh 텍스트 쿼리(새 화제)면 핀을 지운다. 콜백 턴에 브랜드 없으면 유지.
    try:
        from app.agents.last_query import clear_pinned_brand, set_pinned_brand

        _raw_msg = (state.message.text or "") if state.message else ""
        # "X처럼/같은/비슷한/느낌" — X 는 비교 기준이지 필터가 아니다. 핀하면 이 턴의
        # 모든 검색이 X 로 하드필터된다(9/17 "이니어 후드집업처럼 … 룰루레몬이나
        # 유니클로처럼" → innir 핀 → innir 남성 재고 1개 → 검색 4회 연속 0건).
        # 기준 브랜드는 brand-similar 라우터(similar_to_brand)가 앵커로 쓴다.
        _detected = None if _BRAND_SIMILAR_MARKER_RE.search(_raw_msg) else _scan_brand_for_pin(_raw_msg)
        if _detected:
            set_pinned_brand(state.chat_id, _detected)
        elif not _cb and _raw_msg.strip():
            clear_pinned_brand(state.chat_id)
    except Exception:  # noqa: BLE001 — 핀은 부가 기능, ctx 빌드를 막지 않는다
        logger.debug("[react_loop] brand pin update skipped", exc_info=True)

    return {
        "chat_id": state.chat_id,
        "from_clarify_answer": _cb.startswith("clarify:"),
        "from_user_id": state.from_user_id,
        "user_key": user_key_for(state.from_user_id, state.chat_id),
        "image_url": ctx_image_url,
        "thread_id": state.thread_id,
        "lang": session_lang(sess),
        "text_query": ctx_text_query,
        # 유저 원문(한글 그대로) — clarify 가드 등이 에이전트 영어번역(text_query)이
        # 아니라 원문에서 garment/brand/price 신호를 봐야 하기 때문(예: "롱슬리브
        # 찾아줘"가 text_query 엔 안 남거나 "long sleeve"로 바뀌어 garment 매칭 실패).
        "user_msg": (state.message.text or "") if state.message else "",
        "style_node_primary": state.vision_outfit_style_node_primary,
        # SPEC-SEARCH-V6-001 family gate: the REAL Vision garment category
        # (NOT the style-node letter). `search_products` passes THIS as the
        # search `category` arg → normalized to a canonical 20-token.
        "vision_category": _selected_vision_category(state, sess),
        # 2026-07-15 — Vision item subcategory (정밀 필터). photo-turn gate 동일.
        "vision_subcategory": _selected_vision_subcategory(state, sess),
        # Per-request mobile filter UI values (chat API). search_products /
        # refine_search read these as overrides: req_gender wins over the
        # profile pin (per-request only, no persist); req_price_max is the
        # fallback price ceiling when the LLM didn't supply max_price.
        "req_gender": state.req_gender,
        "req_price_max": state.req_price_max,
        # req_surface: "web_explore" → search_products 가 웹 전용 카드 상향 + 최소 카드 보장.
        "req_surface": getattr(state, "req_surface", None),
        "req_platform": state.req_platform,
    }


def _detected_items(state: WorkingState, sess: Any) -> list[dict[str, Any]]:
    """Best-effort union of the per-turn + session detected-item projections.

    `pick_item` writes the chosen index to `state.selected_item_index` and the
    item list to both `state.detected_items` and `sess.detected_items`. For a
    fresh callback webhook the state list may be empty while the session list
    survives — prefer whichever is non-empty.
    """
    items = state.detected_items or getattr(sess, "detected_items", None) or []
    return items if isinstance(items, list) else []


def _item_attrs(it: dict[str, Any], lang: str) -> tuple[str, str, str, str, str]:
    """Pull human-readable label + structured attrs + a search query string.

    `detected_items` dicts carry the SPEC-VISION-UNIFY-001 projection
    (label/subcategory/fit/colorFamily/searchQuery/searchQueryKo). For ko we
    prefer `searchQueryKo`, falling back to `searchQuery` then keywords/label.
    """
    label = str(it.get("label") or it.get("name") or "item").strip()
    subcat = str(it.get("subcategory") or "").strip()
    fit = str(it.get("fit") or "").strip()
    color = str(it.get("colorFamily") or it.get("color") or "").strip()
    sq_ko = str(it.get("searchQueryKo") or "").strip()
    sq_en = str(it.get("searchQuery") or "").strip()
    # 260522 fix: `query` feeds `suggested_query:` → search_products.text_query,
    # which is ENGLISH-ONLY. Always prefer the English searchQuery regardless of
    # conversation lang. Passing the Korean variant forced the LLM to translate
    # it, and the gender token was being LOST/FLIPPED in translation (live trace
    # 15:09: vision '...반바지 남성' → text_query 'navy relaxed shorts women').
    # `label` stays lang-aware (it's display-only in `user_selected_item:`).
    query = sq_en or sq_ko
    if not query:
        kws = it.get("keywords") or []
        query = " ".join(str(k) for k in kws if k) if isinstance(kws, list) else ""
    return label, subcat, fit, color, (query or label)


def _attr_tail(subcat: str, fit: str, color: str) -> str:
    bits = [b for b in (subcat, fit, color) if b]
    return f" ({'/'.join(bits)})" if bits else ""


# Follow-up reference markers — when the user's text contains one of these
# AND the session is fresh (recent activity), surface stale Vision context
# so multi-turn refinements ("다른 색상", "더 저렴하게") keep the original
# item context without re-leaking on greetings (which carry no such marker).
# NOTE 260610 — STALE-LEAK FIX: garment nouns ("셔츠", "코트" etc.) and bare
# "사진/이미지/링크/색상/색깔" tokens were removed because a FRESH search like
# "그레이 셔츠 추천해줘" was triggering the follow-up branch and leaking the
# prior outfit context into the new search. Only true reference markers
# ("다른", "더", "이거", "다시", "비슷", "방금", "위에", "저렴", "비싼") remain
# — every retained token unambiguously signals a back-reference to the prior
# turn, not a fresh garment query.
_FOLLOWUP_TOKENS_KO = (
    "다른",
    "더",
    "이거",
    "비슷",
    "위에",
    "방금",
    "이미",
    "다시",
    "저렴",
    "비싼",
)
_FOLLOWUP_TOKENS_EN = (
    "more",
    "different",
    "another",
    "this",
    "that",
    "same",
    "previous",
    "above",
    "cheaper",
    "expensive",
)
# Session must have been active within this window for follow-up surfacing
# to apply (in seconds). Wider than chit-chat noise, narrower than session TTL.
_FOLLOWUP_RECENT_WINDOW_S = 600.0


def _is_followup_reference(text: str | None, sess: Any) -> bool:
    """Detect a continuation reference to the prior outfit/item context.

    True when the user text carries a follow-up marker (KO/EN) AND the
    session was active within `_FOLLOWUP_RECENT_WINDOW_S`. Both checks are
    required: tokens alone false-positive on accidental matches; recency
    alone false-positives on greetings.
    """
    if not text:
        return False
    s = text.strip().lower()
    if not s:
        return False
    has_marker = any(t in s for t in _FOLLOWUP_TOKENS_KO) or any(t in s.split() for t in _FOLLOWUP_TOKENS_EN)
    if not has_marker:
        return False
    last_active = getattr(sess, "last_active", None)
    if last_active is None:
        return False
    return (time.time() - float(last_active)) <= _FOLLOWUP_RECENT_WINDOW_S


# 모바일 상품 칩 전체("[#646333 · Stüssy · THOR STORAGE BIN 53L · ₩135,850]").
_CHIP_PREFIX_RE: Final[re.Pattern[str]] = re.compile(r"^\[#\d+[^\]]*\]")
# 칩 없이 앞서 고정한 상품을 가리키는 짧은 지시어 턴("더 비슷하게", "위에 제품", "이거 더 싸게").
_ANCHOR_FOLLOWUP_RE: Final[re.Pattern[str]] = re.compile(
    r"위에|위의|이거|이것|그거|그것|저거|이 제품|그 제품|해당 제품|이 상품|그 상품|해당 상품|방금|아까|비슷"
)
_ANCHOR_FOLLOWUP_MAX_LEN = 30


def _anchor_followup_chip(state: WorkingState) -> str | None:
    """이번 턴이 앞서 고정한 상품(칩)을 가리키는 지시어면 그 칩 원문을 돌려준다.

    칩이 붙은 턴은 칩을 기억만 하고 None(원문에 이미 칩이 있다). 칩 없는 짧은 지시어 턴은
    기억한 칩(30분)을 돌려줘, _build_ctx 가 원문 앞에 붙여 search/refine 의 상품 앵커가
    다시 걸리게 한다(9월: "위에 제품" → "이전에 검색한 결과가 없어서").
    """
    msg = state.message
    if msg is None or getattr(msg, "callback_data", None) or state.image_url:
        return None
    raw = (msg.text or "").strip()
    if not raw:
        return None
    from app.agents.last_query import get_last_anchor, set_last_anchor

    chip = _CHIP_PREFIX_RE.match(raw)
    if chip:
        set_last_anchor(state.chat_id, chip.group(0))
        return None
    if len(raw) > _ANCHOR_FOLLOWUP_MAX_LEN or not _ANCHOR_FOLLOWUP_RE.search(raw):
        return None
    # "자라 비슷한 거"처럼 브랜드를 말하면 브랜드 유사 라우터 몫 — 칩 앵커로 덮지 않는다.
    try:
        from app.infrastructure.repositories.brand_node_cache import scan_text_for_brand

        if scan_text_for_brand(raw):
            return None
    except Exception:  # noqa: BLE001
        return None
    return get_last_anchor(state.chat_id)


def _cap_subject_id(state: WorkingState) -> int:
    """SPEC-DAILY-TOKEN-CAP-001 — 일일 토큰 캡을 청구할 주체(사람) id.

    `state.chat_id` 를 쓰면 안 된다. 91a8c1a 이후 앱/웹 경로의 chat_id 는 '대화'
    단위라 대화마다 값이 바뀌고, 그러면 카운터가 세션별로 흩어져 캡이 영구히
    발동하지 않는다. chat_service 가 계정 파생 id 를 `cap_subject_id` 로 넣어준다.
    Telegram(레거시)은 None 이라 chat_id 로 폴백 — 그 경로에선 chat_id 가 곧 사람이다.
    """
    return state.cap_subject_id or state.chat_id


# 유사 마커 — "X 같은/비슷한/느낌/처럼/감성/스타일" + "OOst"(한글/공백 뒤 st).
# 'Stussy' 같은 브랜드 내부 'st' 오검출을 피하려 st 는 한글/공백 뒤에서만 인정.
_BRAND_SIMILAR_MARKER_RE: Final[re.Pattern[str]] = re.compile(
    r"같은|비슷|느낌|처럼|감성|스타일|(?<=[가-힣 ])st\b", re.IGNORECASE
)
