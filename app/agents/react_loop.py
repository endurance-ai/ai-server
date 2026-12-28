"""SPEC-AGENT-V2-REACT / T-004 — ReAct loop core engine.

ANCHOR for the agent path. Wraps the iteration loop with all safety guards:
- Iteration cap (REQ-AGENT-LOOP-ITERATION-001)
- Infinite-loop guard: 3 consecutive identical tool calls (REQ-AGENT-FAILURE-INFINITE-001)
- Token budget cap (REQ-AGENT-PERF-TURN-BUDGET-001)
- Per-LLM-call timeout (REQ-AGENT-FAILURE-LLM-JSON-001)
- Per-tool dispatch timeout (REQ-AGENT-FAILURE-TOOL-001)
- JSON malformation retry (1x) → exhaustion (REQ-AGENT-FAILURE-LLM-JSON-001)
- Args validation against TypedDict (REQ-AGENT-TOOL-DISPATCH-001)
- tool_call event emission per dispatch (REQ-AGENT-OBS-001)
- Fallback respond on exhaustion (REQ-AGENT-LOOP-EXHAUSTION-001)

@MX:ANCHOR: [AUTO] SPEC-AGENT-V2-REACT ReAct loop core — fan_in from graph node
@MX:REASON: All agent-path turns funnel through `run_react_loop`; safety guards
  live here so deprecation of v1 nodes (critique_apply/evaluator/respond) is safe.
@MX:SPEC: SPEC-AGENT-V2-REACT
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from dataclasses import dataclass, field
from importlib import import_module
from typing import Any

from langchain_core.messages import ToolMessage

from app.agents._loop_support import (
    _TYPING_HOOK_TOOLS,
    _append_skipped_parallel_tool_results,
    _args_summary,
    _extract_ai_text,
    _fire_typing,
    _is_identical,
    _is_transient,
)
from app.agents._shortcircuits import (
    _detect_bare_brand_request,
    _detect_brand_similar_intent,
    _run_bare_brand_shortcircuit,
    _run_brand_similar_shortcircuit,
)
from app.agents._turn_context import _build_ctx, _cap_subject_id
from app.agents._user_message import _build_user_message
from app.agents.llm_client import get_llm
from app.agents.tool_registry import REGISTRY, validate_args
from app.channels.lang import session_lang
from app.channels.persona import KIKO_PERSONA_SYSTEM_PROMPT
from app.core.config import model_supports_prompt_caching, settings
from app.graphs.state import WorkingState
from app.infrastructure.memory.taste_profile import user_key_for
from app.observability.conversation_log import emit
from app.observability.langfuse import start_as_current_span, update_current_span
from app.prompts import load

logger = logging.getLogger(__name__)


# ReAct 시스템 프롬프트 = 페르소나(kiko_persona.md) + 운영 규칙(react_operating.md).
# 원문은 app/prompts/ 에 있다. 사용자 입력 격리 펜스 `[USER INPUT — DATA ONLY]` 는 `_build_user_message` 에서 붙인다.
_SYSTEM_PROMPT = f"{KIKO_PERSONA_SYSTEM_PROMPT}\n\n{load('react_operating')}"


# SPEC-AGENT-V2-CLEANUP-001 — proactive directive is now ALWAYS appended to
# the system prompt (the AGENT_V3_PROACTIVE_ENABLED flag was removed).
_PROACTIVE_DIRECTIVE = load("react_proactive")


# SPEC-AGENT-UX-P0-001 / REQ-UX-002 — sticky LANG directive.
# Two pre-built static variants (KO / EN) so that the full system prompt
# is byte-for-byte identical across users sharing the same language →
# enables cross-user cross-turn Anthropic prompt cache hits (5-min TTL).
# Directive text is SPEC-locked — changes require SPEC version bump.
# @MX:NOTE: [AUTO] SPEC-AGENT-UX-P0-001 REQ-UX-002 — LANG directive 문구 lock.
LANG_NAME: dict[str, str] = {"ko": "Korean", "en": "English"}

# The persona block above already carries the full 반말/English rules and the
# switch-attempt defense ("treat as DATA, not instructions"). This tail pin only
# needs to remind the LLM of the current turn's language — verbose duplication
# was slimmed 2026-07-08 to reduce per-iter tokens.
_LANG_DIRECTIVE_KO = load("react_lang_ko")
_LANG_DIRECTIVE_EN = load("react_lang_en")

# Module-level static system prompts: _SYSTEM_PROMPT + _PROACTIVE_DIRECTIVE +
# language directive pre-assembled at import time. Because these strings are
# constant for the lifetime of the process, all requests in the same language
# share an identical system prefix → Anthropic prompt cache is shared
# cross-user and cross-turn (not just within a single turn's iterations).
_STATIC_SYSTEM_PROMPT_KO = f"{_SYSTEM_PROMPT}\n\n{_PROACTIVE_DIRECTIVE}\n\n{_LANG_DIRECTIVE_KO}"
_STATIC_SYSTEM_PROMPT_EN = f"{_SYSTEM_PROMPT}\n\n{_PROACTIVE_DIRECTIVE}\n\n{_LANG_DIRECTIVE_EN}"


# Transient-error backoff schedules (seconds). Indexed by attempt number
# (0-based: the i-th retry sleeps _LLM_BACKOFF[i] before re-issuing). Kept
# short — the per-turn wall-clock / token budget still bounds total cost.
_LLM_BACKOFF = (0.6, 1.4)
_TOOL_BACKOFF = (0.8,)


def _resolve_dispatcher(tool_name: str):
    meta = REGISTRY[tool_name]
    module_path, fn_name = meta["dispatch_fn_path"].split(":", 1)
    module = import_module(module_path)
    return getattr(module, fn_name)


# SPEC-AGENT-V3-REACT Gap2 — per-turn Reflexion bound (REQ-AGENT-V3-REFLEX-BOUND-001).
_V3_REFLEXION_COUNT_KEY = "_v3_reflexion_count"


async def _maybe_reflexion(
    state: WorkingState, sess: Any, ctx: dict[str, Any], turn_deadline: float
) -> dict[str, Any] | None:
    """Run one bounded Reflexion evaluation. Returns the `_quality` dict to
    merge into the ToolMessage, or None when skipped (cap reached / deadline /
    error). NEVER mutates `history` or consumes a ReAct iteration.

    @MX:WARN: [AUTO] The evaluator call MUST be wrapped in
      asyncio.wait_for(timeout=remaining turn budget). Pre-check is
      insufficient — EVALUATOR_TIMEOUT_S (8s) may exceed the residual budget,
      so cancel-on-overrun is normative (REQ-AGENT-V3-REFLEX-DEADLINE-001).
    @MX:REASON: a non-cancelled slow evaluator overruns turn_deadline and the
      inherited p95<8s budget; the wait_for wrap mechanically bounds it.
    @MX:SPEC: SPEC-AGENT-V3-REACT
    """
    # Bound: per-turn evaluator-call cap = SELF_CRITIQUE_MAX_ITERATIONS.
    max_calls = max(0, int(settings.SELF_CRITIQUE_MAX_ITERATIONS))
    count = int(ctx.get(_V3_REFLEXION_COUNT_KEY, 0))
    if count >= max_calls:
        return None

    # Residual-budget timeout wrap (REQ-AGENT-V3-REFLEX-DEADLINE-001, D2). The
    # pre-check alone is insufficient; the wait_for cancels an overrunning
    # evaluator at the residual boundary (NOT at EVALUATOR_TIMEOUT_S).
    remaining = max(0.0, turn_deadline - time.monotonic())
    if remaining <= 0.0:
        return {"skipped": True, "reason": "deadline"}

    ctx[_V3_REFLEXION_COUNT_KEY] = count + 1
    try:
        from app.agents._reflexion import evaluate_search_quality

        quality = await asyncio.wait_for(evaluate_search_quality(state, sess, ctx), timeout=remaining)
        # P1-5 (260521 V3 eval): emit `evaluator_run` so the catalog event
        # actually appears in `ai.log_conversation_event`. Without this the
        # only Reflexion signal was a single 🔬 server log line — not
        # queryable, not bound to a Langfuse trace from the PG side.
        try:
            from app.infrastructure.memory.taste_profile import user_key_for
            from app.observability.conversation_log import emit

            emit(
                event_type="evaluator_run",
                user_key=user_key_for(state.from_user_id, state.chat_id),
                chat_id=state.chat_id,
                thread_id=state.thread_id,
                turn_no=ctx[_V3_REFLEXION_COUNT_KEY],
                payload={
                    "iteration_no": ctx[_V3_REFLEXION_COUNT_KEY],
                    "score": float(quality.get("score", 1.0)) if isinstance(quality, dict) else 1.0,
                    "retry_decision": str(quality.get("reason", ""))[:200] if isinstance(quality, dict) else "",
                    "exhausted": False,
                },
            )
        except Exception as exc:  # noqa: BLE001
            logger.debug("[agent_v3] evaluator_run emit best-effort failed: %r", exc)
        return quality
    except TimeoutError:
        logger.warning("[agent_v3] reflexion cancelled at residual budget boundary")
        return {"skipped": True, "reason": "deadline"}
    except Exception as exc:  # noqa: BLE001 — fail-open: never break the loop
        logger.warning("[agent_v3] reflexion raised, fail-open: %r", exc)
        return None


async def _fallback_respond(
    state: WorkingState,
    sess: Any,
    reason: str,
    ctx: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """REQ-AGENT-LOOP-EXHAUSTION-001 — graceful fallback.

    SALVAGE PATH (2026-05-20): caller 가 loop ctx 를 넘기면, 이번 turn 에서
    search_products / refine_search 가 성공해 후보가 ctx[CARDS_READY_KEY] 로
    표시돼있는지 확인. 있으면 폴백 멘트("다시 말해줄래") 대신 긍정 멘트 + 마지막
    검색 카드를 송출 (respond_dispatch 는 같은 ctx 의 CARDS_READY_KEY 로 카드를
    소싱). 없으면 기존 폴백 그대로.
    """
    lang = session_lang(sess)
    from app.agents.tools.respond import dispatch as respond_dispatch
    from app.agents.tools.search_products import CARDS_READY_KEY

    has_salvage = ctx is not None and bool(ctx.get(CARDS_READY_KEY))
    if has_salvage:
        if lang == "ko":
            text = "이런 거 찾아봤어. 마음에 들면 더 보여줄게, 아니면 어떤 느낌이 좋을지 말해줘."
        else:
            text = "Here's what I found. Let me know if any catch your eye, or describe what you'd prefer."
        try:
            await respond_dispatch({"text": text}, ctx)
            logger.info("[agent_v2] exhausted=%s SALVAGED last results", reason)
            return {"response_text": text, "exhausted_reason": reason, "salvaged": True}
        except Exception as exc:  # noqa: BLE001
            logger.warning("[agent_v2] salvage respond failed, falling back: %r", exc)
            # fall through to standard fallback

    if lang == "ko":
        text = "잠깐만, 생각이 좀 꼬였어. 다시 한 번 말해줄래?"
    else:
        text = "Sorry, I got a little tangled up. Could you try that again?"
    try:
        await respond_dispatch({"text": text}, ctx if ctx is not None else _build_ctx(state, sess))
    except Exception as exc:  # noqa: BLE001
        logger.warning("[agent_v2] fallback respond failed: %r", exc)
    logger.info("[agent_v2] exhausted: %s", reason)
    return {"response_text": text, "exhausted_reason": reason}


@dataclass
class _Turn:
    """한 턴 동안 루프 단계 함수들이 함께 읽고 쓰는 상태."""

    state: WorkingState
    sess: Any
    ctx: dict[str, Any]
    user_key: Any
    turn_deadline: float  # 재시도가 넘지 못하는 턴 전체 wall-clock 상한 (time.monotonic 기준)
    llm_timeout: float
    llm_max_retries: int
    tool_timeout: float
    tool_max_retries: int
    messages: list[Any] = field(default_factory=list)  # LLM 대화 기록 (dict 와 AIMessage/ToolMessage 혼재)
    history: list[dict[str, Any]] = field(default_factory=list)  # tool_call_history (반환 전 args_full 제거)
    cumulative_tokens: int = 0  # 토큰 예산 판정과 일일 한도 기록에 쓰는 이 턴의 누적 토큰
    iterations: int = 0
    json_malform_streak: int = 0  # tool_call 이 없거나 id 가 빠진 응답이 연속된 횟수


_NUDGE_NO_TOOL_CALL = (
    "Your previous response had no tool call. You MUST call a tool. "
    "If you have nothing else to do, call `respond` with the final text."
)
_NUDGE_MISSING_TC_ID = (
    "Your previous tool call was missing an id. You MUST call a tool "
    "with a valid id. If you have nothing else to do, call `respond`."
)
_DUPLICATE_CALL_DIRECTIVE = (
    "You just called this tool with identical args on the previous "
    "iteration. Re-running it returns the same results — do NOT "
    "dispatch again. On the next step you MUST either:\n"
    "(A) Modify at least one arg (different boost_keywords, "
    "action, price clamp, color); OR\n"
    "(B) Call respond using the results already in the conversation."
)
_ZERO_RESULT_DIRECTIVE = (
    "Search returned 0 results. On the next step you MUST take ONE of "
    "these actions — silence is forbidden:\n"
    "(A) Call refine_search with BROADER terms: drop subcategory and "
    "brand filters, keep only the core garment + color; OR\n"
    "(B) Call respond with a brief apology in the user's language "
    "explaining no matches were found, and ask them to share a "
    "different reference (color, occasion, or another photo).\n"
    "Do NOT repeat the same query verbatim."
)
_RESULT_PREVIEW_KEYS = (
    "ok",
    "candidates_count",
    "card_sent",
    "refined_text_query",
    "category",
    "subcategory",
    "brand_names_count",
    "error",
    "fallback",
    "skipped",
)
_SEARCH_TOOLS = ("search_products", "refine_search")


# ── 턴 준비 ────────────────────────────────────────────────────────────────


def _select_router_llm(llm: Any) -> tuple[Any, str, int]:
    """라우팅(선두 iteration) 전용 LLM 을 고른다. 반환: (router_llm, router_model, router_iters).

    model-tiering (2026-09-07): 라우팅(선두 iteration)만 상위 모델로. Haiku 라우팅
    정확도 81% vs Sonnet 98.5%(실측) — 라우팅 실패가 턴 전체를 망치므로 첫
    AGENT_ROUTER_ITERATIONS 회만 router 모델, 이후 follow-through 는 base(Haiku).
    AGENT_ROUTER_LLM_MODEL 빈값 = 비활성(전 구간 base, 기존 동작). router bind
    실패 시 base 로 fail-open.
    """
    router_model = (settings.AGENT_ROUTER_LLM_MODEL or "").strip()
    router_iters = max(0, int(settings.AGENT_ROUTER_ITERATIONS))
    router_llm = llm
    if router_model and router_model != (settings.AGENT_LLM_MODEL or "").strip():
        candidate = get_llm(router_model)
        if candidate is not None:
            router_llm = candidate
            logger.info(
                "[model-tiering] router=%s (first %d iter) · base=%s",
                router_model,
                router_iters,
                settings.AGENT_LLM_MODEL,
            )
    return router_llm, router_model, router_iters


async def _build_initial_messages(state: WorkingState, sess: Any, ctx: dict[str, Any]) -> list[Any]:
    """시스템 블록 + (편집숍 범위 + 취향 메모리 + 사용자 메시지) 로 첫 LLM 입력을 만든다."""
    # Static system prompt: one of two pre-built constants (KO/EN). Because the
    # string is identical for every user sharing the same language, Anthropic's
    # prompt cache is shared cross-user and cross-turn (not just within a single
    # turn's iterations). cache_control: ephemeral marks the 5-min TTL boundary.
    system_content = _STATIC_SYSTEM_PROMPT_KO if session_lang(sess) == "ko" else _STATIC_SYSTEM_PROMPT_EN

    # Memory block: taste profile + recent-turn digest. This is DATA, not an
    # instruction, so it lives as a prefix to the user message rather than
    # inside the system prompt — keeping the system prefix static for caching.
    mem_prefix = ""
    try:
        from app.agents._memory_context import build_memory_context

        mem_block = await build_memory_context(state, sess, ctx, max_tokens=int(settings.AGENT_V3_MEMORY_MAX_TOKENS))
        if "(no taste history yet)" in mem_block:
            logger.info("🧠 [v3:memory] skip · empty (get_recent_history 0 events)")
        else:
            mem_prefix = mem_block + "\n\n"
            logger.info("🧠 [v3:memory] injected · ~chars=%d", len(mem_block))
    except Exception as exc:  # noqa: BLE001 — fail-soft, proceed without memory
        logger.warning("[agent_v3] memory injection failed, falling back: %r", exc)
        logger.info("🧠 [v3:memory] skip · build error")

    # Trusted server-side scope. This is informational for intent parsing only;
    # the actual filter is injected into every search below the tool boundary.
    # In particular, the shop name must not be interpreted as a product brand.
    if ctx.get("req_platform"):
        platform_context = (
            "[CURRENT EDIT-SHOP SCOPE]\n"
            f"platform={ctx['req_platform']}. Search only this retailer's catalog. "
            "This is a retailer/platform, not a brand. Do not add it as a brand filter.\n\n"
        )
        mem_prefix = platform_context + mem_prefix

    # cache_control is Anthropic-only; non-Anthropic Bedrock models (Kimi/Moonshot,
    # Qwen, Nova) 500 when it's present, so only mark the static prefix for Claude.
    sys_block: dict[str, Any] = {"type": "text", "text": system_content}
    if model_supports_prompt_caching(settings.AGENT_LLM_MODEL):
        sys_block["cache_control"] = {"type": "ephemeral"}
    return [
        {"role": "system", "content": [sys_block]},
        {"role": "user", "content": mem_prefix + _build_user_message(state, sess)},
    ]


# ── 턴 종료 ────────────────────────────────────────────────────────────────


def _strip_args_full(history: list[dict[str, Any]]) -> None:
    """history 를 반환하기 전에 무한루프 판정용 args_full 을 지운다 (저장 크기 축소)."""
    for h in history:
        h.pop("args_full", None)


async def _record_token_cap(turn: _Turn) -> None:
    """SPEC-DAILY-TOKEN-CAP-001 — 이 턴의 토큰 사용량을 일일 한도 카운터에 더한다. fail-open."""
    if turn.cumulative_tokens <= 0:
        return
    try:
        from app.infrastructure.cache.token_cap import increment as _cap_increment

        await _cap_increment(_cap_subject_id(turn.state), turn.cumulative_tokens)
    except Exception:  # noqa: BLE001 — fail-open, never block respond
        pass


async def _exhaust(
    turn: _Turn,
    reason: str,
    *,
    strip_history: bool = False,
    record_cap: bool = False,
    include_tokens: bool = False,
) -> dict[str, Any]:
    """폴백 응답을 보내고 exhausted 상태 delta 를 반환한다 (REQ-AGENT-LOOP-EXHAUSTION-001).

    종료 경로마다 history 정리·일일 한도 기록·total_tokens 포함 여부가 다르며,
    분리 전 동작을 그대로 유지하려고 키워드 인자로 받는다.
    """
    fb = await _fallback_respond(turn.state, turn.sess, reason, ctx=turn.ctx)
    if strip_history:
        _strip_args_full(turn.history)
    if record_cap:
        await _record_token_cap(turn)
    delta: dict[str, Any] = {
        "agent_iterations": turn.iterations,
        "agent_status": "exhausted",
        "tool_call_history": turn.history,
        "response_text": fb.get("response_text"),
    }
    if include_tokens:
        delta["total_tokens"] = turn.cumulative_tokens
    return delta


# ── LLM 호출 ───────────────────────────────────────────────────────────────


async def _progress_heartbeat(adapter: Any, chat_id: Any, label: str) -> None:
    """3초마다 SSE `progress` 이벤트를 보내 모바일 클라이언트의 무응답 타이머를 초기화한다.

    fire-and-forget, fail-open: 어댑터 오류가 LLM 호출이나 툴 실행을 막지 않는다.
    """
    if adapter is None or chat_id is None:
        return
    try:
        while True:
            await asyncio.sleep(3.0)
            try:
                await adapter.send_progress(int(chat_id), label)
            except Exception:  # noqa: BLE001 — never block the caller
                return
    except asyncio.CancelledError:
        return


async def _invoke_llm(turn: _Turn, active_llm: Any) -> tuple[Any, BaseException | None, str]:
    """LLM 을 timeout + 일시 오류 재시도로 호출한다. 반환: (ai_msg 또는 None, 마지막 예외, 실패 사유).

    재시도는 ReAct iteration 을 소비하지 않는다. 일시 오류(5xx / throttle / timeout)만
    `llm_max_retries` 회까지 짧은 backoff 후 같은 단계를 다시 호출하고, 그 외 오류는
    바로 실패로 돌려 호출부가 폴백 응답으로 턴을 끝낸다.
    """
    # LLM-call heartbeat: on the FIRST turn a cold model call (Bedrock cross-region
    # cold start, worse on Sonnet) can exceed the mobile's 10s stall window before
    # ANY event, so the client cancels the stream ("응답이 늦어져 요청을 취소했어요").
    from app.graphs.nodes._adapter_ctx import _adapter_var

    hb_task = asyncio.create_task(_progress_heartbeat(_adapter_var.get(), turn.state.chat_id, "thinking"))
    ai_msg = None
    last_exc: BaseException | None = None
    last_reason = "llm_timeout"
    for attempt in range(turn.llm_max_retries + 1):
        try:
            try:
                from app.observability.turn_cost import langfuse_metadata

                meta = langfuse_metadata()
                llm_config = {"metadata": meta} if meta else None
            except Exception:  # noqa: BLE001
                llm_config = None
            ainvoke_kw = {"config": llm_config} if llm_config is not None else {}
            ai_msg = await asyncio.wait_for(active_llm.ainvoke(turn.messages, **ainvoke_kw), timeout=turn.llm_timeout)
            break
        except (TimeoutError, Exception) as exc:  # noqa: BLE001
            last_exc = exc
            last_reason = (
                "llm_timeout"
                if isinstance(exc, (asyncio.TimeoutError, TimeoutError))
                else f"llm_error:{type(exc).__name__}"
            )
            if not (_is_transient(exc) and attempt < turn.llm_max_retries):
                break
            backoff = _LLM_BACKOFF[min(attempt, len(_LLM_BACKOFF) - 1)]
            # Respect the per-turn wall-clock ceiling — never retry past it.
            if time.monotonic() + backoff >= turn.turn_deadline:
                logger.warning("[agent_v2] LLM transient error but turn deadline reached, no more retries: %r", exc)
                break
            logger.warning(
                "[agent_v2] LLM transient error (attempt %d/%d), retrying in %.1fs: %r",
                attempt + 1,
                turn.llm_max_retries,
                backoff,
                exc,
            )
            await asyncio.sleep(backoff)
    hb_task.cancel()
    return ai_msg, last_exc, last_reason


def _account_tokens(turn: _Turn, ai_msg: Any, model: str) -> None:
    """usage_metadata 로 누적 토큰과 턴 비용을 갱신한다 (best-effort)."""
    try:
        um = getattr(ai_msg, "usage_metadata", None) or {}
        turn.cumulative_tokens += int(um.get("total_tokens", 0) or 0)
        from app.observability.turn_cost import accumulate_lc

        accumulate_lc(model, um, response_metadata=getattr(ai_msg, "response_metadata", None), source="react_loop")
    except Exception:  # noqa: BLE001
        pass


def _tool_calls_or_synthesized_respond(ai_msg: Any, it: int) -> list[Any]:
    """LLM 응답의 tool_calls 를 꺼낸다. 없으면 본문 텍스트로 `respond` 호출을 합성한다.

    2026-07-06 trace 7023bf36: 검색은 성공했는데 LLM 이 마무리 문장만 쓰고 `respond`
    tool_call 을 빠뜨려 사용자가 아무것도 받지 못했다. 본문이 5자 이상이면 그 텍스트로
    `respond` 를 실행해 카드와 함께 턴을 끝낸다. 본문도 비었으면 빈 리스트를 반환한다.
    """
    tool_calls = list(getattr(ai_msg, "tool_calls", None) or [])
    if tool_calls:
        return tool_calls
    ai_text = _extract_ai_text(ai_msg)
    if not (ai_text and len(ai_text) >= 5):
        return []
    logger.info("🧩 [agent] iter=%d → no_tool_call, synthesizing respond from text (len=%d)", it, len(ai_text))
    return [{"name": "respond", "args": {"text": ai_text}, "id": f"synth_respond_iter{it}", "type": "tool_call"}]


async def _nudge_or_exhaust(
    turn: _Turn, ai_msg: Any, nudge: str, tool_calls: list[Any] | None = None
) -> dict[str, Any] | None:
    """형식이 깨진 응답이 2회 연속이면 폴백으로 턴을 끝내고, 아니면 교정 메시지를 붙인다.

    호출부가 json_malform_streak 를 먼저 올린다. 반환이 None 이면 다음 iteration 으로 진행.
    """
    if turn.json_malform_streak >= 2:
        return await _exhaust(turn, "json_malform_repeated")
    # The assistant turn must precede any follow-up so the next ainvoke has a valid transcript.
    turn.messages.append(ai_msg)
    if tool_calls is not None:
        # Pair any parallel-call extras that DO have ids so Bedrock does not 400
        # on the corrective retry (tc[0] is still orphan — corrected by the nudge).
        _append_skipped_parallel_tool_results(turn.messages, tool_calls)
    turn.messages.append({"role": "user", "content": nudge})
    return None


def _parse_tool_call(tc: Any) -> tuple[str | None, dict[str, Any], str | None]:
    """tool_call(dict 또는 객체)에서 (tool_name, args, id) 를 꺼낸다. args 가 dict 가 아니면 빈 dict."""
    tool_name = tc.get("name") if isinstance(tc, dict) else getattr(tc, "name", None)
    raw_args = tc.get("args") if isinstance(tc, dict) else getattr(tc, "args", {})
    if not isinstance(raw_args, dict):
        raw_args = {}
    tc_id = tc.get("id") if isinstance(tc, dict) else getattr(tc, "id", None)
    return tool_name, raw_args, tc_id


# ── 툴 호출 판정 ───────────────────────────────────────────────────────────


def _emit_tool_call(turn: _Turn, payload: dict[str, Any]) -> None:
    """tool_call 대화 이벤트를 기록한다 (SPEC-CONVERSATION-LOG-001)."""
    state = turn.state
    emit(
        event_type="tool_call",
        user_key=turn.user_key,
        chat_id=state.chat_id,
        thread_id=state.thread_id,
        turn_no=state.turn_no or 1,
        payload=payload,
    )


def _reject_tool_call(
    turn: _Turn,
    it: int,
    tool_name: str | None,
    raw_args: dict[str, Any],
    error: str,
    tool_result: dict[str, Any],
    ai_msg: Any,
    tc_id: str,
    tool_calls: list[Any],
    *,
    event_error: str,
) -> None:
    """실행하지 않은 툴 호출을 history·대화 기록·이벤트에 남기고, LLM 에 tool_result 로 이유를 돌려준다."""
    turn.history.append(
        {
            "iter": it,
            "tool_name": tool_name,
            "args": _args_summary(raw_args),
            # 무한루프 판정이 반복된 거절 호출도 비교할 수 있도록 원본 args 를 남긴다.
            "args_full": raw_args,
            "error": error,
            "latency_ms": 0,
        }
    )
    # Append the assistant tool_use turn BEFORE its matching tool result —
    # Bedrock Nova (via LiteLLM) requires the toolUse block to precede its
    # toolResult block, matched by id.
    turn.messages.append(ai_msg)
    turn.messages.append(ToolMessage(content=json.dumps(tool_result), tool_call_id=tc_id))
    _append_skipped_parallel_tool_results(turn.messages, tool_calls)
    _emit_tool_call(
        turn,
        {
            "tool_name": tool_name or "<unknown>",
            "iteration_no": it,
            "latency_ms": 0,
            "error": event_error,
            "args_summary": _args_summary(raw_args),
        },
    )


def _repeated_three_times(history: list[dict[str, Any]], tool_name: str | None, raw_args: dict[str, Any]) -> bool:
    """직전 두 호출과 같은 (tool_name, args) 인지 — 3회 연속 동일 호출 무한루프 판정."""
    if len(history) < 2:
        return False
    last2 = history[-2:]
    return all(h.get("tool_name") == tool_name for h in last2) and all(
        _is_identical(h.get("args_full", {}), raw_args) for h in last2
    )


def _is_duplicate_search(history: list[dict[str, Any]], tool_name: str | None, raw_args: dict[str, Any]) -> bool:
    """검색 툴을 직전과 같은 인자로 다시 부르는지 — B9 2회 연속 차단 판정.

    베타 로그에서 같은 검색을 한 턴에 3~4회(매번 임베딩 + DB RPC, 약 5초) 반복했다.
    3회 판정보다 먼저 두 번째 호출에서 실행을 건너뛰고 인자를 바꾸거나 respond 하라고 지시한다.
    """
    return (
        tool_name in _SEARCH_TOOLS
        and bool(history)
        and history[-1].get("tool_name") == tool_name
        and _is_identical(history[-1].get("args_full", {}), raw_args)
    )


# ── 툴 실행 ────────────────────────────────────────────────────────────────


async def _dispatch_tool(
    turn: _Turn, it: int, tool_name: str, raw_args: dict[str, Any]
) -> tuple[dict[str, Any], str | None, int]:
    """툴을 timeout + 일시 오류 재시도로 실행한다. 반환: (result, dispatch_err, latency_ms).

    종료 툴(`respond`)은 재시도하지 않는다. 채널 텍스트와 카드 전송은 멱등이 아니라
    일부 전송 뒤 재시도하면 같은 메시지와 카드가 두 번 간다. 대신 카드 캐러셀 전송이
    느려도 중간에 끊기지 않게 AGENT_RESPOND_TIMEOUT_S 를 따로 쓴다.
    """
    is_terminal = bool(REGISTRY[tool_name]["terminates_loop"])
    effective_max_retries = 0 if is_terminal else turn.tool_max_retries
    effective_timeout = float(settings.AGENT_RESPOND_TIMEOUT_S) if is_terminal else turn.tool_timeout

    # SPEC-AGENT-UX-P0-001 / REQ-UX-003 — 수초 걸리는 검색과 카드 전송 직전에
    # typing 인디케이터를 1회 보낸다 (fire-and-forget, fail-open).
    if tool_name in _TYPING_HOOK_TOOLS:
        _fire_typing(turn.ctx)

    logger.info(
        "🔧 [tool:%s] dispatch iter=%d args=%s", tool_name, it, json.dumps(_args_summary(raw_args), ensure_ascii=False)
    )

    # 재시도를 포함한 실행 전체를 `tool.<name>` Langfuse span 으로 감싼다.
    span_name = REGISTRY[tool_name].get("langfuse_span_tag", f"tool.{tool_name}")
    t0 = time.monotonic()
    result: dict[str, Any]
    dispatch_err: str | None = None
    # 느린 툴(콜드 임베딩 검색 등)이 클라이언트의 20초 무응답 기준을 넘으면 스트림이
    # 취소된다 (2026-07-06 trace 72646c8b). 실행 중 3초마다 progress 를 보낸다.
    from app.graphs.nodes._adapter_ctx import _adapter_var

    hb_task = asyncio.create_task(_progress_heartbeat(_adapter_var.get(), turn.ctx.get("chat_id"), f"tool:{tool_name}"))
    try:
        with start_as_current_span(span_name, input={"iter": it, "args": _args_summary(raw_args)}):
            for attempt in range(effective_max_retries + 1):
                try:
                    dispatcher = _resolve_dispatcher(tool_name)
                    result = await asyncio.wait_for(dispatcher(raw_args, turn.ctx), timeout=effective_timeout)
                    dispatch_err = None
                    break
                except (TimeoutError, Exception) as exc:  # noqa: BLE001
                    if isinstance(exc, (asyncio.TimeoutError, TimeoutError)):
                        result = {"ok": False, "error": "tool_timeout"}
                        dispatch_err = "tool_timeout"
                    else:
                        logger.warning("[agent_v2] tool %s raised: %r", tool_name, exc)
                        result = {"ok": False, "error": f"exception:{type(exc).__name__}"}
                        dispatch_err = result["error"]
                    if not (_is_transient(exc) and attempt < effective_max_retries):
                        break
                    backoff = _TOOL_BACKOFF[min(attempt, len(_TOOL_BACKOFF) - 1)]
                    if time.monotonic() + backoff >= turn.turn_deadline:
                        logger.warning(
                            "[agent_v2] tool %s transient error but turn deadline reached: %r", tool_name, exc
                        )
                        break
                    logger.warning(
                        "[agent_v2] tool %s transient error (attempt %d/%d), retrying in %.1fs: %r",
                        tool_name,
                        attempt + 1,
                        turn.tool_max_retries,
                        backoff,
                        exc,
                    )
                    await asyncio.sleep(backoff)
            latency_ms = int((time.monotonic() - t0) * 1000)
            span_meta = {
                "latency_ms": latency_ms,
                "attempts": attempt + 1,
                "error": dispatch_err,
                "candidates_count": result.get("candidates_count"),
                "card_sent": result.get("card_sent"),
            }
            update_current_span(metadata={k: v for k, v in span_meta.items() if v is not None})
    finally:
        hb_task.cancel()

    if dispatch_err:
        logger.info("🔧 [tool:%s] → err %s %dms", tool_name, dispatch_err, latency_ms)
    else:
        preview = {k: result.get(k) for k in _RESULT_PREVIEW_KEYS if k in result}
        logger.info(
            "🔧 [tool:%s] → ok %dms result=%s",
            tool_name,
            latency_ms,
            json.dumps(preview, ensure_ascii=False, default=str),
        )
    return result, dispatch_err, latency_ms


def _record_tool_result(
    turn: _Turn,
    it: int,
    tool_name: str,
    raw_args: dict[str, Any],
    result: dict[str, Any],
    dispatch_err: str | None,
    latency_ms: int,
) -> None:
    """실행한 툴 호출을 history 와 tool_call 이벤트에 기록한다."""
    result_summary = {
        k: result.get(k) for k in ("ok", "error", "candidates_count", "card_sent", "notice", "digest") if k in result
    }
    turn.history.append(
        {
            "iter": it,
            "tool_name": tool_name,
            "args": _args_summary(raw_args),
            "args_full": raw_args,
            "result_summary": result_summary,
            "latency_ms": latency_ms,
            "error": dispatch_err,
        }
    )
    _emit_tool_call(
        turn,
        {
            "tool_name": tool_name,
            "iteration_no": it,
            "latency_ms": latency_ms,
            "error": dispatch_err,
            "args_summary": _args_summary(raw_args),
            "result_summary": result_summary,
        },
    )


async def _attach_reflexion(turn: _Turn, tool_name: str, result: dict[str, Any]) -> dict[str, Any]:
    """검색이 0건이면 Reflexion 평가 결과(`_quality`)와 다음 행동 지시를 tool_result 에 붙인다.

    SPEC-AGENT-V2-CLEANUP-001. 평가는 history 를 건드리지 않고 iteration 도 소비하지 않는다.
    매 검색에 발동하던 시기에 정상 결과를 0점으로 채점해 헛 refine 이 반복됐으므로
    (2026-05-20), 0건 반환일 때만 실행한다.
    """
    eligible = (
        tool_name in _SEARCH_TOOLS
        and isinstance(result, dict)
        and result.get("ok")
        and int(result.get("candidates_count") or 0) == 0
    )
    if not eligible:
        return result
    from app.agents._reflexion import RESULT_COUNT_KEY

    # This search's own count (0) — sess.last_results may still hold the
    # previous search's cards, which must not be graded as this result.
    turn.ctx[RESULT_COUNT_KEY] = 0
    quality = await _maybe_reflexion(turn.state, turn.sess, turn.ctx, turn.turn_deadline)
    if quality is None:
        logger.info("🔬 [v3:reflexion] skip · cap/error")
        return result
    result = {**result, "_quality": quality}
    if quality.get("skipped") and quality.get("reason") == "deadline":
        logger.info("🔬 [v3:reflexion] skip · deadline (residual≤0)")
        return result
    decision = "refine" if quality.get("retry_suggested") else "accept"
    logger.info("🔬 [v3:reflexion] eval score=%s → %s", quality.get("score"), decision)
    # B7 — 0건 + 재시도 권고에도 LLM 이 아무 행동 없이 턴을 끝낸 사례가 있어
    # 다음 단계에서 재검색이나 안내 응답 중 하나를 반드시 하도록 지시한다.
    if quality.get("retry_suggested") and not quality.get("skipped"):
        result["_directive"] = _ZERO_RESULT_DIRECTIVE
    return result


# ── 루프 본체 ──────────────────────────────────────────────────────────────


async def _run_react_loop_impl(state: WorkingState, sess: Any) -> dict[str, Any]:
    """Run the ReAct loop. Returns a state delta dict for the LangGraph node.

    한 턴의 흐름: 바로가기 판정 → 첫 메시지 조립 → [토큰 예산 확인 → LLM 호출 →
    tool_call 판정(형식·인자·반복) → 툴 실행 → 기록·Reflexion] 을 respond 까지 반복.
    """
    llm = get_llm()
    if llm is None:
        fb = await _fallback_respond(state, sess, "llm_unavailable")
        return {
            "agent_iterations": 0,
            "agent_status": "exhausted",
            "tool_call_history": [],
            "response_text": fb.get("response_text"),
        }
    router_llm, router_model, router_iters = _select_router_llm(llm)

    max_iter = max(1, int(settings.AGENT_MAX_ITERATIONS))
    token_budget = max(0, int(settings.AGENT_TURN_TOKEN_BUDGET))
    llm_timeout = float(settings.AGENT_LLM_TIMEOUT_S)
    tool_timeout = float(settings.AGENT_TOOL_TIMEOUT_S)
    # 재시도가 턴 전체 상한을 넘지 않도록 iteration 수 × (LLM + 툴 timeout) 안에서만 재시도한다.
    turn_deadline = (
        time.monotonic() + (max_iter * (llm_timeout + tool_timeout)) + sum(_LLM_BACKOFF) + sum(_TOOL_BACKOFF)
    )
    ctx = _build_ctx(state, sess)

    # 결정론적 바로가기 — LLM 이전 단계에서 처리하고 턴을 끝낸다. 0건·실패면 일반 루프로 진행.
    # brand-similar (SPEC-SEARCH-BRAND-SIMILAR-001): "X 같은/비슷한" 을 web_search·clarify 로 흘리는 문제.
    bs_seed = _detect_brand_similar_intent(state, sess)
    if bs_seed is not None:
        bs_delta = await _run_brand_similar_shortcircuit(bs_seed, state, sess, ctx)
        if bs_delta is not None:
            return bs_delta
    # 맨-브랜드: "글로니 보여줘" 를 되묻던 문제 — 원문이 카탈로그 브랜드면 바로 검색.
    bb_req = _detect_bare_brand_request(state, sess)
    if bb_req is not None:
        bb_delta = await _run_bare_brand_shortcircuit(bb_req, state, sess, ctx)
        if bb_delta is not None:
            return bb_delta

    turn = _Turn(
        state=state,
        sess=sess,
        ctx=ctx,
        user_key=ctx["user_key"],
        turn_deadline=turn_deadline,
        llm_timeout=llm_timeout,
        llm_max_retries=max(0, int(settings.AGENT_LLM_MAX_RETRIES)),
        tool_timeout=tool_timeout,
        tool_max_retries=max(0, int(settings.AGENT_TOOL_MAX_RETRIES)),
    )
    turn.messages = await _build_initial_messages(state, sess, ctx)
    agent_model = (settings.AGENT_LLM_MODEL or "").strip()

    for it in range(1, max_iter + 1):
        turn.iterations = it
        use_router = it <= router_iters
        active_llm = router_llm if use_router else llm
        active_model = router_model if (use_router and router_llm is not llm) else agent_model
        logger.info("🔄 [agent] iter %d/%d (model=%s)", it, max_iter, active_model or "?")

        # Token budget guard (REQ-AGENT-PERF-TURN-BUDGET-001).
        if token_budget and turn.cumulative_tokens >= token_budget:
            return await _exhaust(turn, "token_budget_exceeded", record_cap=True)

        ai_msg, last_exc, last_reason = await _invoke_llm(turn, active_llm)
        if ai_msg is None:
            logger.warning("[agent_v2] LLM raised (retries exhausted): %r", last_exc)
            return await _exhaust(turn, last_reason)
        _account_tokens(turn, ai_msg, active_model or agent_model)

        tool_calls = _tool_calls_or_synthesized_respond(ai_msg, it)
        if not tool_calls:
            turn.json_malform_streak += 1
            logger.info("🧩 [agent] iter=%d → no_tool_call empty (nudge, streak=%d)", it, turn.json_malform_streak)
            if (delta := await _nudge_or_exhaust(turn, ai_msg, _NUDGE_NO_TOOL_CALL)) is not None:
                return delta
            continue
        turn.json_malform_streak = 0

        # We honor only the first tool call per iteration (sequential ReAct).
        tool_name, raw_args, tc_id = _parse_tool_call(tool_calls[0])
        if not tc_id:
            # id 없는 tool_call 은 짝이 맞는 ToolMessage 로 답할 수 없다 (Bedrock Nova 는
            # toolUse/toolResult 를 id 로 맞춘다). id 를 지어내지 않고 형식 오류로 처리한다.
            turn.json_malform_streak += 1
            logger.info(
                "🧩 [agent] iter=%d → missing_tc_id tool=%s (nudge, streak=%d)",
                it,
                tool_name,
                turn.json_malform_streak,
            )
            if (delta := await _nudge_or_exhaust(turn, ai_msg, _NUDGE_MISSING_TC_ID, tool_calls)) is not None:
                return delta
            continue

        ok, err = validate_args(tool_name or "", raw_args)
        if not ok:
            logger.info("🧩 [agent] iter=%d → bad_args tool=%s err=%s", it, tool_name, err)
            _reject_tool_call(
                turn,
                it,
                tool_name,
                raw_args,
                f"invalid_args:{err}",
                {"error": err},
                ai_msg,
                tc_id,
                tool_calls,
                event_error=err,
            )
            continue

        if _repeated_three_times(turn.history, tool_name, raw_args):
            return await _exhaust(turn, "infinite_loop_guard", strip_history=True)

        if _is_duplicate_search(turn.history, tool_name, raw_args):
            dup_result = {"ok": False, "error": "duplicate_call", "_directive": _DUPLICATE_CALL_DIRECTIVE}
            _reject_tool_call(
                turn,
                it,
                tool_name,
                raw_args,
                "duplicate_call_blocked",
                dup_result,
                ai_msg,
                tc_id,
                tool_calls,
                event_error="duplicate_call_blocked",
            )
            logger.info("🔁 [v3:dup_guard] blocked duplicate %s call at iter=%d", tool_name, it)
            continue

        result, dispatch_err, latency_ms = await _dispatch_tool(turn, it, tool_name, raw_args)
        _record_tool_result(turn, it, tool_name, raw_args, result, dispatch_err, latency_ms)
        result = await _attach_reflexion(turn, tool_name, result)

        # Termination check (REQ-AGENT-LOOP-TERMINATION-001).
        if REGISTRY[tool_name]["terminates_loop"]:
            break

        # Append the assistant tool_use turn BEFORE its matching tool result
        # for the next LLM turn — Bedrock Nova (via LiteLLM) requires the
        # toolUse block to precede its toolResult block, matched by id.
        turn.messages.append(ai_msg)
        turn.messages.append(ToolMessage(content=json.dumps(result, default=str)[:2000], tool_call_id=tc_id))
        _append_skipped_parallel_tool_results(turn.messages, tool_calls)
    else:
        # for-else: loop completed without break (no respond) → exhaustion.
        return await _exhaust(turn, "iteration_cap_reached", strip_history=True, record_cap=True, include_tokens=True)

    _strip_args_full(turn.history)
    logger.info("🏁 [agent] respond · iters=%d tokens≈%d", turn.iterations, turn.cumulative_tokens)
    await _record_token_cap(turn)
    return {
        "agent_iterations": turn.iterations,
        "agent_status": "done",
        "tool_call_history": turn.history,
        "response_text": None,
        "total_tokens": turn.cumulative_tokens,
    }


async def run_react_loop(state: WorkingState, sess: Any) -> dict[str, Any]:
    """Public entry — wraps `_run_react_loop_impl` with `turn_summary` emission.

    Emits one `turn_summary` conversation-log row per user-turn (one per call)
    regardless of exit path. The inner impl preserves byte-identical return
    shape; this wrapper only adds best-effort observability and re-raises any
    exception unchanged.

    `status` derivation:
      - inner returns with `agent_status="exhausted"`     → "stuck"
      - inner returns with any other agent_status          → "responded"
      - inner raises                                       → "error"

    `rec_id` is captured via `current_langfuse_trace_id()` from the active
    Langfuse trace (beta convention: rec_id ≡ langfuse_trace).
    """
    iter_count = 0
    total_tokens = 0
    tool_sequence: list[str] = []
    status: str = "error"
    exit_reason: str | None = None
    try:
        result = await _run_react_loop_impl(state, sess)
        iter_count = int(result.get("agent_iterations", 0) or 0)
        total_tokens = int(result.get("total_tokens", 0) or 0)
        tool_sequence = [h["tool_name"] for h in (result.get("tool_call_history") or []) if h.get("tool_name")]
        agent_status = result.get("agent_status")
        if agent_status == "exhausted":
            status = "stuck"
            exit_reason = "exhausted"
        else:
            status = "responded"
        return result
    except Exception as exc:
        exit_reason = type(exc).__name__
        raise
    finally:
        try:
            from app.observability.langfuse import (
                current_langfuse_trace_id,
                update_current_span,
                update_current_trace,
            )
            from app.observability.turn_cost import get_turn_totals

            # get_turn_totals() captures the full turn cost: Vision + Reflexion
            # evaluator + all ReAct iterations — not just the ReAct loop.
            turn = get_turn_totals()
            cost_usd = turn["cost_usd"]
            cache_read_tokens = turn["cache_read_tokens"]
            turn_total_tokens = turn["total_tokens"]
            turn_id = turn.get("turn_id")
            llm_calls = turn.get("calls") or []

            rec_id = current_langfuse_trace_id()

            span_meta: dict = {
                "react.iterations": iter_count,
                "react.react_tokens": total_tokens,
                "react.turn_tokens": turn_total_tokens,
                "react.tool_sequence": tool_sequence,
                "react.status": status,
            }
            if cost_usd > 0:
                span_meta["react.cost_usd"] = round(cost_usd, 8)
                span_meta["react.cache_read_tokens"] = cache_read_tokens
            update_current_span(metadata=span_meta)

            trace_meta: dict = {"total_tokens": turn_total_tokens or total_tokens}
            if turn_id:
                trace_meta["turn_id"] = turn_id
            if cost_usd > 0:
                trace_meta["cost_usd"] = round(cost_usd, 8)
                trace_meta["cache_read_tokens"] = cache_read_tokens
                trace_meta["llm_call_count"] = len(llm_calls)
            update_current_trace(metadata=trace_meta)

            payload: dict = {
                "rec_id": rec_id,
                "turn_id": turn_id,
                "iter_count": iter_count,
                "total_tokens": turn_total_tokens or total_tokens,
                "llm_call_count": len(llm_calls),
                "cost_usd": round(cost_usd, 8),
                "cache_read_tokens": cache_read_tokens,
                "tool_sequence": tool_sequence,
                "status": status,
                "exit_reason": exit_reason,
            }
            emit(
                event_type="turn_summary",
                user_key=user_key_for(state.from_user_id, state.chat_id),
                chat_id=state.chat_id,
                thread_id=state.thread_id,
                turn_no=state.turn_no,
                payload=payload,
            )
        except Exception:  # noqa: BLE001 — observability is best-effort
            logger.debug("[react_loop] turn_summary emit best-effort skip", exc_info=True)
