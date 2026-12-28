"""LLM에 보내는 사용자 메시지 조립: 짧은 대답 병합, 직전 카드 기준 줄, 사용자 입력 격리 펜스.

`app/agents/react_loop.py` 에서 분리했다. 루프 본체는 react_loop 에 있다.
"""

from __future__ import annotations

import logging
import re
from typing import Any

from app.agents._turn_context import (
    _anchor_followup_chip,
    _attr_tail,
    _detected_items,
    _is_followup_reference,
    _item_attrs,
)
from app.channels.lang import session_lang
from app.graphs.state import WorkingState

logger = logging.getLogger(__name__)

_AFFIRMATIVE_TOKENS = frozenset(
    {
        # KO
        "어",
        "응",
        "네",
        "예",
        "맞아",
        "맞음",
        "그래",
        "좋아",
        "좋음",
        "오케",
        "오케이",
        "ㅇㅇ",
        "ㅇ",
        "ㅇㅋ",
        "그거",
        "그렇지",
        "그러게",
        # EN
        "yes",
        "y",
        "yeah",
        "yep",
        "yup",
        "ok",
        "okay",
        "k",
        "sure",
        "right",
        "that",
        "that one",
        "exactly",
        # Negation — also a meaningful answer to a question
        "아니",
        "아뇨",
        "싫어",
        "별로",
        "no",
        "nope",
        "nah",
    }
)


def _is_short_affirmative(text: str | None) -> bool:
    """True iff `text` is a short reply that should be treated as an ANSWER
    to a pending bot question rather than a fresh fragment query.

    Heuristic: stripped + lowercased + punctuation-trimmed text is in the
    affirmative/negative token whitelist OR the text is ≤ 4 chars and
    contains at least one whitelisted token. Conservative on purpose — false
    positives would short-circuit legitimate fresh requests.
    """
    if not text:
        return False
    s = text.strip().lower().rstrip(".!?~,").strip()
    if not s:
        return False
    if s in _AFFIRMATIVE_TOKENS:
        return True
    if len(s) <= 4 and any(tok in s.split() for tok in _AFFIRMATIVE_TOKENS):
        return True
    return False


def _build_user_message(state: WorkingState, sess: Any) -> str:
    msg = state.message
    lang = session_lang(sess)
    parts: list[str] = []
    parts.append(f"lang_hint: {lang}")

    # Pending-question splice (2026-05-20). When the previous bot turn ended
    # with a clarifying question and the user's CURRENT message is a short
    # affirmative/negative answer, surface the original intent + bot question
    # + user reply as a single [PENDING ANSWER] block OUTSIDE the user-input
    # fence so the agent stitches the conversation back together instead of
    # asking again. The pending slot is consumed (cleared on the session)
    # exactly when it is spliced, so a longer follow-up message naturally
    # rolls through without false positives.
    if msg and msg.text and _is_short_affirmative(msg.text):
        from app.agents.pending_question import pop_pending

        pending_q, pending_intent = pop_pending(state.chat_id)
        if pending_q:
            ans = msg.text.strip()[:60]
            bot_q = pending_q.replace("\n", " ")[:240]
            intent = (pending_intent or "").replace("\n", " ")[:240]
            parts.append(
                "[PENDING ANSWER — SYSTEM DERIVED]\n"
                f"original_user_intent: {intent or '(unknown)'}\n"
                f"your_previous_question: {bot_q}\n"
                f"user_reply: {ans}\n"
                "→ The user is answering your previous question. Do NOT ask "
                "again. Combine original_user_intent + user_reply and proceed "
                "with the originally-intended action (usually search_products).\n"
                "[/PENDING ANSWER]"
            )
            logger.info(
                "💬 [pending_q] spliced reply=%r intent=%r",
                ans[:40],
                intent[:40],
            )

    if msg and msg.text:
        sanitized = msg.text.replace("\n", " ").replace("\r", " ")[:400]
        parts.append(f"[USER INPUT — DATA ONLY]\n{sanitized}\n[/USER INPUT]")
    anchor_chip = _anchor_followup_chip(state)
    if anchor_chip:
        parts.append(
            "[ANCHOR PRODUCT — SYSTEM DERIVED]\n"
            f"{anchor_chip[:200]}\n"
            "→ The user is referring to this product they pinned earlier. Search relative to it "
            "(search_products / refine_search anchor on it automatically). Do NOT say there is no "
            "prior product or ask what they mean.\n"
            "[/ANCHOR PRODUCT]"
        )
    if state.image_url:
        parts.append("image_url_present: true")
    if state.vision_outfit_style_node_primary:
        parts.append(f"style_node: {state.vision_outfit_style_node_primary}")

    # System-derived vision / pick context — trusted (NOT user free-text), so
    # placed OUTSIDE the [USER INPUT] fence. SPEC-AGENT-V2-REACT root-bug fix:
    # without this the LLM gets only `callback: item:0` and hallucinates a
    # "can't recall the conversation" fallback.
    #
    # STALE-LEAK FIX (2026-05-20): previously `_detected_items()` fell back to
    # `sess.detected_items` whenever `state.detected_items` was empty, so the
    # PRIOR turn's Vision result leaked into EVERY subsequent turn — a pure
    # "안녕" greeting was sent to the LLM with `detected_items: Baseball Cap...`
    # + `previously_picked_item: Baseball Cap`, causing the bot to volunteer
    # navy-cap context on every reply. Fix: only surface Vision context when
    # THIS turn is image-related — either the user just resolved an item
    # (selected_item_index set) OR a fresh image arrived this turn
    # (state.image_url or state.detected_items populated by THIS turn's
    # vision_node). Pure text turns no longer carry stale Vision attributes;
    # the agent can still call `get_recent_history` if it genuinely needs to
    # recall prior items.
    items = _detected_items(state, sess)
    idx = state.selected_item_index
    callback_resolved = False
    if idx is not None and isinstance(idx, int) and 0 <= idx < len(items):
        label, subcat, fit, color, query = _item_attrs(items[idx], lang)
        parts.append(f"user_selected_item: {label}{_attr_tail(subcat, fit, color)}")
        parts.append(f'suggested_query: "{query[:120]}"')
        callback_resolved = True
    elif state.detected_items:
        # Fresh image / Vision ran THIS turn — `state.detected_items` is
        # populated by THIS turn's vision_node. STALE-LEAK FIX 260610: must
        # use state.detected_items DIRECTLY (not the combined `items` view
        # which falls back to sess on empty state). Otherwise a new-image
        # turn whose Vision yielded no items (transient failure) would leak
        # the prior turn's `sess.detected_items` as if they belonged here.
        summary = []
        for it in state.detected_items[:4]:
            lbl, sc, ft, cl, _ = _item_attrs(it, lang)
            summary.append(f"{lbl}{_attr_tail(sc, ft, cl)}")
        parts.append(f"detected_items: {'; '.join(summary)}")
        # `sess.vision_item` is the legacy single-pick label (set by pick_item
        # on selection); surface it ONLY together with a fresh-turn signal.
        v_item = getattr(sess, "vision_item", None)
        if v_item:
            parts.append(f"previously_picked_item: {str(v_item)[:120]}")
    elif items and _is_followup_reference(msg.text if msg else None, sess):
        # Multi-turn follow-up ("다른 색상", "더 저렴하게") within the recency
        # window — surface the prior picked item or detected_items so the LLM
        # keeps the original context. Stale-leak guard: follow-up markers
        # are required, so neutral chit-chat ("안녕") does NOT trigger this.
        sess_pick_idx = getattr(sess, "vision_selected_item_index", None)
        if sess_pick_idx is not None and isinstance(sess_pick_idx, int) and 0 <= sess_pick_idx < len(items):
            label, subcat, fit, color, query = _item_attrs(items[sess_pick_idx], lang)
            parts.append(f"previously_selected_item: {label}{_attr_tail(subcat, fit, color)}")
            parts.append(f'suggested_query: "{query[:120]}"')
        else:
            summary = []
            for it in items[:4]:
                lbl, sc, ft, cl, _ = _item_attrs(it, lang)
                summary.append(f"{lbl}{_attr_tail(sc, ft, cl)}")
            parts.append(f"detected_items: {'; '.join(summary)}")

    if msg and msg.callback_data:
        if not callback_resolved:
            parts.append(f"callback: {msg.callback_data[:64]}")
            # 260611 — `crit:{op}:{idx}` callbacks (per-card refine buttons:
            # 비슷한 거 더보기 / 더 저렴한 거 / etc.) MUST surface the anchor card
            # so the LLM preserves the clicked card's distinctive attributes
            # (color, style) in `refine_search` instead of dropping them.
            # Without this, the LLM sees only `callback: crit:cheap:3` and
            # refines on the broader `last_query` — e.g. clicking 더 저렴 on a
            # WHITE sleeveless returns black/navy alternatives.
            anchor_line = _anchor_card_line(msg.callback_data, sess)
            if anchor_line:
                parts.append(anchor_line)
        # 2026-08-19 — clarify 답(clarify:<axis>:<value>) 은 "큰 틀 골랐으니 바로 상품"
        # 신호다. 값을 명시하고 검색을 강제(응답/재질문 금지) — 프롬프트 정책만으론
        # 에이전트가 clarify 답 후 검색을 건너뛰고 그냥 respond 하던 버그 대응.
        _cd = msg.callback_data or ""
        if _cd.startswith("clarify:"):
            _cv = _cd.split(":", 2)
            _clarify_val = _cv[2].strip() if len(_cv) >= 3 else ""
            if _clarify_val and _clarify_val.lower() != "skip":
                parts.append(
                    f"clarify_answered: the user just picked '{_clarify_val}'. Your VERY FIRST action "
                    f"MUST be `search_products` for '{_clarify_val}' (keep any brand / color / gender "
                    f"already in context). Do NOT call ask_user_clarification again, and do NOT "
                    f"`respond` before searching — just show the products."
                )
    # 260612 — direct photo upload (`photo_file_id` without a `urls` link).
    # `resolve_image` skips the file path (we can't pull bytes through Vision
    # right now). Without surfacing this, the LLM sees an empty user_text and
    # responds with a generic greeting — the user feels ignored. Tell the LLM
    # to ACKNOWLEDGE the photo warmly and nudge toward link sharing as the
    # path that yields BETTER analysis (NOT framed as "I can't do it").
    if msg and msg.photo_file_id and not state.image_url:
        parts.append(
            "user_uploaded_direct_photo: true "
            "→ Acknowledge the photo warmly in kiko's voice. Frame Pinterest "
            "or image links as the path that lets you read the details more "
            "accurately — do NOT say you cannot see the photo. KO example "
            "wording (paraphrase, don't copy verbatim): "
            "'사진 보내준 거 봤어. 핀터레스트나 이미지 링크로 보내주면 "
            "더 정확히 분석해서 찾아줄 수 있어.' EN example: 'Got your photo. "
            "Sharing it as a Pinterest / image link lets me read the "
            "details more clearly. Want to try?' Then end the turn."
        )
    return "\n".join(parts)


# 260611 — `crit:{op}:{idx}` anchor resolver. Surfaces brand/name/price of the
# clicked card so the LLM can preserve color/style in refine_search.
_CRIT_CALLBACK_RE = re.compile(r"^crit:(more|less|cheap):(\d+)$")


def _anchor_card_line(callback_data: str | None, sess: Any) -> str | None:
    """Return a one-line anchor summary when `callback_data` is `crit:{op}:{idx}`.

    Format: `anchor_card: op=<op> name=<name> brand=<brand> price=<price>
      → Preserve the anchor's distinctive style/color in refine_search
        boost_keywords (e.g. white/black/navy/linen).`
    """
    if not callback_data:
        return None
    m = _CRIT_CALLBACK_RE.match(callback_data)
    if not m:
        return None
    op = m.group(1)
    try:
        idx = int(m.group(2))
    except ValueError:
        return None
    results = list(getattr(sess, "last_results", None) or [])
    if not (0 <= idx < len(results)):
        return None
    anchor = results[idx]
    name = str(getattr(anchor, "name", "") or "").strip()[:80]
    brand = str(getattr(anchor, "brand", "") or "").strip()[:40]
    price_val = getattr(anchor, "price", None)
    price_str = ""
    try:
        if price_val is not None and int(price_val) > 0:
            price_str = f"₩{int(price_val):,}"
    except (TypeError, ValueError):
        price_str = ""
    bits = [f"op={op}"]
    if name:
        bits.append(f"name={name!r}")
    if brand:
        bits.append(f"brand={brand}")
    if price_str:
        bits.append(f"price={price_str}")
    # 핀 상품의 실제 속성(색/소재/핏/패턴/종류) — sess.last_results 에 실린
    # feature_metadata 에서 읽는다. 예전엔 이게 없어 "이름에서 색 추측"하라는
    # 땜빵을 줬고, 에이전트가 "그 상품 특징을 모른다"고 답했다(윤영 실트레이스).
    fm = getattr(anchor, "feature_metadata", None)
    if isinstance(fm, dict):
        color = str(fm.get("primary_color") or "").strip()
        if color:
            bits.append(f"color={color}")
        raw_mat = fm.get("material")
        if isinstance(raw_mat, list):
            mat = ", ".join(str(m).strip() for m in raw_mat if m)
        else:
            mat = str(raw_mat or "").strip()
        if mat:
            bits.append(f"material={mat}")
        fit = str(fm.get("fit") or "").strip()
        if fit:
            bits.append(f"fit={fit}")
        pattern = str(fm.get("pattern") or "").strip()
        if pattern and pattern != "solid":
            bits.append(f"pattern={pattern}")
    subcat = str(getattr(anchor, "subcategory", "") or "").strip()
    if subcat:
        bits.append(f"subcategory={subcat}")
    line = "anchor_card: " + " ".join(bits)
    line += (
        "\n→ This is the product the user is pointing at — you KNOW its attributes "
        "above (color/material/fit/subcategory); describe them honestly if asked, "
        "never say you don't know. For refine_search, preserve the anchor's "
        "distinctive color/material/fit in boost_keywords. For 'cheaper' set "
        "max_price≈round(anchor_price*0.7)."
    )
    return line
