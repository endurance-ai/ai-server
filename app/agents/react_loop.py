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


async def _run_react_loop_impl(state: WorkingState, sess: Any) -> dict[str, Any]:
    """Run the ReAct loop. Returns a state delta dict for the LangGraph node."""
    llm = get_llm()
    if llm is None:
        fb = await _fallback_respond(state, sess, "llm_unavailable")
        return {
            "agent_iterations": 0,
            "agent_status": "exhausted",
            "tool_call_history": [],
            "response_text": fb.get("response_text"),
        }

    # model-tiering (2026-09-07): 라우팅(선두 iteration)만 상위 모델로. Haiku 라우팅
    # 정확도 81% vs Sonnet 98.5%(실측) — 라우팅 실패가 턴 전체를 망치므로 첫
    # AGENT_ROUTER_ITERATIONS 회만 router 모델, 이후 follow-through 는 base(Haiku).
    # AGENT_ROUTER_LLM_MODEL 빈값 = 비활성(전 구간 base, 기존 동작). router bind
    # 실패 시 base 로 fail-open.
    _router_model = (settings.AGENT_ROUTER_LLM_MODEL or "").strip()
    _router_iters = max(0, int(settings.AGENT_ROUTER_ITERATIONS))
    router_llm = llm
    if _router_model and _router_model != (settings.AGENT_LLM_MODEL or "").strip():
        _rl = get_llm(_router_model)
        if _rl is not None:
            router_llm = _rl
            logger.info(
                "[model-tiering] router=%s (first %d iter) · base=%s",
                _router_model,
                _router_iters,
                settings.AGENT_LLM_MODEL,
            )

    max_iter = max(1, int(settings.AGENT_MAX_ITERATIONS))
    token_budget = max(0, int(settings.AGENT_TURN_TOKEN_BUDGET))
    tool_timeout = float(settings.AGENT_TOOL_TIMEOUT_S)
    llm_timeout = float(settings.AGENT_LLM_TIMEOUT_S)
    llm_max_retries = max(0, int(settings.AGENT_LLM_MAX_RETRIES))
    tool_max_retries = max(0, int(settings.AGENT_TOOL_MAX_RETRIES))

    # Hard wall-clock ceiling for the whole turn so retries can never push us
    # past the existing exhaust budget. Derived from the per-call timeouts ×
    # iteration cap (the same envelope the loop already implicitly had); the
    # retry layer is bounded WITHIN this, not added on top.
    turn_t0 = time.monotonic()
    turn_deadline = turn_t0 + (max_iter * (llm_timeout + tool_timeout)) + sum(_LLM_BACKOFF) + sum(_TOOL_BACKOFF)

    ctx = _build_ctx(state, sess)
    user_key = ctx["user_key"]

    # 결정론적 brand-similar 라우팅 (SPEC-SEARCH-BRAND-SIMILAR-001): "X 같은/비슷한"
    # 을 Haiku 가 web_search(G2)/clarify(G5)로 흘리는 문제를 LLM 이전 단계에서 차단.
    # seed 검출 시 검색+respond 를 직접 수행하고 턴 종료; 0결과/실패면 일반 루프 폴백.
    _bs_seed = _detect_brand_similar_intent(state, sess)
    if _bs_seed is not None:
        _bs_delta = await _run_brand_similar_shortcircuit(_bs_seed, state, sess, ctx)
        if _bs_delta is not None:
            return _bs_delta

    # 결정론적 맨-브랜드 요청 라우팅: "글로니 보여줘"/"마뗑킴" 을 Haiku 가 되묻는
    # 문제(실 프로덕션)를 LLM 이전에 차단 — 원문이 카탈로그 브랜드면 강제 검색.
    _bb_req = _detect_bare_brand_request(state, sess)
    if _bb_req is not None:
        _bb_delta = await _run_bare_brand_shortcircuit(_bb_req, state, sess, ctx)
        if _bb_delta is not None:
            return _bb_delta

    # Static system prompt: one of two pre-built constants (KO/EN). Because the
    # string is identical for every user sharing the same language, Anthropic's
    # prompt cache is shared cross-user and cross-turn (not just within a single
    # turn's iterations). cache_control: ephemeral marks the 5-min TTL boundary.
    _lang = session_lang(sess)
    system_content = _STATIC_SYSTEM_PROMPT_KO if _lang == "ko" else _STATIC_SYSTEM_PROMPT_EN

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

    # Use plain dicts to construct messages — avoids langchain message-class imports.
    # cache_control is Anthropic-only; non-Anthropic Bedrock models (Kimi/Moonshot,
    # Qwen, Nova) 500 when it's present, so only mark the static prefix for Claude.
    _sys_block: dict[str, Any] = {"type": "text", "text": system_content}
    if model_supports_prompt_caching(settings.AGENT_LLM_MODEL):
        _sys_block["cache_control"] = {"type": "ephemeral"}
    messages: list[dict[str, Any]] = [
        {"role": "system", "content": [_sys_block]},
        {"role": "user", "content": mem_prefix + _build_user_message(state, sess)},
    ]

    history: list[dict[str, Any]] = []
    cumulative_tokens = 0  # react-loop-only; used for token budget guard + Redis cap
    iterations = 0
    json_malform_streak = 0
    status: str = "running"
    _agent_model: str = (settings.AGENT_LLM_MODEL or "").strip()

    for it in range(1, max_iter + 1):
        iterations = it
        # model-tiering: 선두 iteration 은 router(상위) 모델, 이후는 base.
        active_llm = router_llm if it <= _router_iters else llm
        active_model = _router_model if (it <= _router_iters and router_llm is not llm) else _agent_model
        logger.info("🔄 [agent] iter %d/%d (model=%s)", it, max_iter, active_model or "?")

        # Token budget guard (REQ-AGENT-PERF-TURN-BUDGET-001).
        if token_budget and cumulative_tokens >= token_budget:
            fb = await _fallback_respond(state, sess, "token_budget_exceeded", ctx=ctx)
            if cumulative_tokens > 0:
                try:
                    from app.infrastructure.cache.token_cap import increment as _cap_increment

                    await _cap_increment(_cap_subject_id(state), cumulative_tokens)
                except Exception:  # noqa: BLE001
                    pass
            return {
                "agent_iterations": iterations,
                "agent_status": "exhausted",
                "tool_call_history": history,
                "response_text": fb.get("response_text"),
            }

        # LLM call with timeout + transient-error retry (inner resilience
        # layer — a retry does NOT consume a ReAct iteration). On a transient
        # infra error (5xx / throttle / timeout) we re-issue the SAME logical
        # step up to `llm_max_retries` times with short backoff. Non-transient
        # errors fall through to the existing exhaustion fallback unchanged.
        # LLM-call heartbeat. The tool-dispatch heartbeat (below) covers slow
        # tool calls, but the `ainvoke` itself is silent — on the FIRST turn a
        # cold model call (Bedrock cross-region cold start, worse on Sonnet) can
        # exceed the mobile's 10s stall window before ANY event, so the client
        # cancels the stream and shows "응답이 늦어져 요청을 취소했어요 / 다시
        # 시도" (retry then succeeds once warm — the exact reported bug). Fire a
        # `progress` every 3s while the LLM call is in flight so the client keeps
        # its stall-timer alive. Fire-and-forget, fail-open (mirrors _tool_heartbeat).
        from app.graphs.nodes._adapter_ctx import _adapter_var as _llm_hb_var

        _llm_hb_adapter = _llm_hb_var.get()
        _llm_hb_chat_id = state.chat_id

        async def _llm_heartbeat() -> None:
            if _llm_hb_adapter is None or _llm_hb_chat_id is None:
                return
            try:
                while True:
                    await asyncio.sleep(3.0)
                    try:
                        await _llm_hb_adapter.send_progress(int(_llm_hb_chat_id), "thinking")
                    except Exception:  # noqa: BLE001 — never block the LLM call
                        return
            except asyncio.CancelledError:
                return

        _llm_hb_task = asyncio.create_task(_llm_heartbeat())
        ai_msg = None
        last_exc: BaseException | None = None
        last_reason = "llm_timeout"
        for attempt in range(llm_max_retries + 1):
            try:
                try:
                    from app.observability.turn_cost import langfuse_metadata

                    _meta = langfuse_metadata()
                    llm_config = {"metadata": _meta} if _meta else None
                except Exception:  # noqa: BLE001
                    llm_config = None
                _ainvoke_kw = {"config": llm_config} if llm_config is not None else {}
                ai_msg = await asyncio.wait_for(active_llm.ainvoke(messages, **_ainvoke_kw), timeout=llm_timeout)
                break
            except (TimeoutError, Exception) as exc:  # noqa: BLE001
                last_exc = exc
                last_reason = (
                    "llm_timeout"
                    if isinstance(exc, (asyncio.TimeoutError, TimeoutError))
                    else f"llm_error:{type(exc).__name__}"
                )
                transient = _is_transient(exc)
                retries_left = attempt < llm_max_retries
                if not (transient and retries_left):
                    break
                backoff = _LLM_BACKOFF[min(attempt, len(_LLM_BACKOFF) - 1)]
                # Respect the per-turn wall-clock ceiling — never retry past it.
                if time.monotonic() + backoff >= turn_deadline:
                    logger.warning(
                        "[agent_v2] LLM transient error but turn deadline reached, no more retries: %r",
                        exc,
                    )
                    break
                logger.warning(
                    "[agent_v2] LLM transient error (attempt %d/%d), retrying in %.1fs: %r",
                    attempt + 1,
                    llm_max_retries,
                    backoff,
                    exc,
                )
                await asyncio.sleep(backoff)

        # Stop the LLM-call heartbeat — the call has returned (or exhausted).
        _llm_hb_task.cancel()

        if ai_msg is None:
            logger.warning("[agent_v2] LLM raised (retries exhausted): %r", last_exc)
            fb = await _fallback_respond(state, sess, last_reason, ctx=ctx)
            return {
                "agent_iterations": iterations,
                "agent_status": "exhausted",
                "tool_call_history": history,
                "response_text": fb.get("response_text"),
            }

        # Token accounting — best-effort from usage_metadata.
        try:
            um = getattr(ai_msg, "usage_metadata", None) or {}
            cumulative_tokens += int(um.get("total_tokens", 0) or 0)
            from app.observability.turn_cost import accumulate_lc

            accumulate_lc(
                active_model or _agent_model,
                um,
                response_metadata=getattr(ai_msg, "response_metadata", None),
                source="react_loop",
            )
        except Exception:  # noqa: BLE001
            pass

        tool_calls = list(getattr(ai_msg, "tool_calls", None) or [])
        if not tool_calls:
            # Recover from missing tool_call by synthesizing a `respond` call
            # from the plain text the LLM wrote. Observed pattern (2026-07-06
            # trace 7023bf36 "카프리팬츠 찾아줘"): search_products iter 2
            # returned 13 candidates → `CARDS_READY_KEY` set → iter 3 LLM wrote
            # a perfect closing text ("오 카프리팬츠 몇 개 골라봤어! ..." )
            # but omitted the `respond` tool_call wrapper. The prior behavior
            # discarded that text and nudged for another iteration — which then
            # either exhausted the token budget or hit the malform streak
            # limit → user saw nothing (no cards, no closing text). The LLM's
            # answer was already correct in substance; the failure was purely
            # in the tool-call formatting. Route the text through the normal
            # `respond` dispatch so cards flow through the same CARDS_READY_KEY
            # gate and the loop terminates via respond's terminates_loop=True.
            ai_text = _extract_ai_text(ai_msg)
            if ai_text and len(ai_text) >= 5:
                synth_tc_id = f"synth_respond_iter{it}"
                logger.info(
                    "🧩 [agent] iter=%d → no_tool_call, synthesizing respond from text (len=%d)",
                    it,
                    len(ai_text),
                )
                tool_calls = [
                    {
                        "name": "respond",
                        "args": {"text": ai_text},
                        "id": synth_tc_id,
                        "type": "tool_call",
                    }
                ]
                # Fall through — the dispatch block below will run this
                # synthetic respond and terminate the loop.
            else:
                # Truly empty response — keep the malform-streak safety net.
                json_malform_streak += 1
                logger.info(
                    "🧩 [agent] iter=%d → no_tool_call empty (nudge, streak=%d)",
                    it,
                    json_malform_streak,
                )
                if json_malform_streak >= 2:
                    fb = await _fallback_respond(state, sess, "json_malform_repeated", ctx=ctx)
                    return {
                        "agent_iterations": iterations,
                        "agent_status": "exhausted",
                        "tool_call_history": history,
                        "response_text": fb.get("response_text"),
                    }
                # Corrective retry — append the assistant turn first, then a
                # user-role msg nudging tool use. The assistant turn must precede
                # any follow-up so the next ainvoke has a valid transcript.
                messages.append(ai_msg)
                messages.append(
                    {
                        "role": "user",
                        "content": "Your previous response had no tool call. You MUST call a tool. "
                        "If you have nothing else to do, call `respond` with the final text.",
                    }
                )
                continue
        json_malform_streak = 0

        # We honor only the first tool call per iteration (sequential ReAct).
        tc = tool_calls[0]
        tool_name = tc.get("name") if isinstance(tc, dict) else getattr(tc, "name", None)
        raw_args = tc.get("args") if isinstance(tc, dict) else getattr(tc, "args", {})
        if not isinstance(raw_args, dict):
            raw_args = {}
        tc_id = tc.get("id") if isinstance(tc, dict) else getattr(tc, "id", None)
        if not tc_id:
            # Upstream contract violation: a tool_call without an id cannot be
            # answered with a matching ToolMessage (Bedrock Nova matches
            # toolUse/toolResult by id). Treat as a malformed-LLM event rather
            # than inventing an id (which reproduces the Bedrock 400).
            json_malform_streak += 1
            logger.info(
                "🧩 [agent] iter=%d → missing_tc_id tool=%s (nudge, streak=%d)",
                it,
                tool_name,
                json_malform_streak,
            )
            if json_malform_streak >= 2:
                fb = await _fallback_respond(state, sess, "json_malform_repeated", ctx=ctx)
                return {
                    "agent_iterations": iterations,
                    "agent_status": "exhausted",
                    "tool_call_history": history,
                    "response_text": fb.get("response_text"),
                }
            messages.append(ai_msg)
            # Pair any parallel-call extras that DO have ids so Bedrock does
            # not 400 on the corrective retry (tc[0] is still orphan — that is
            # the structural failure being corrected by the user nudge below).
            _append_skipped_parallel_tool_results(messages, tool_calls)
            messages.append(
                {
                    "role": "user",
                    "content": "Your previous tool call was missing an id. You MUST call a tool "
                    "with a valid id. If you have nothing else to do, call `respond`.",
                }
            )
            continue

        # Args validation.
        ok, err = validate_args(tool_name or "", raw_args)
        if not ok:
            logger.info(
                "🧩 [agent] iter=%d → bad_args tool=%s err=%s",
                it,
                tool_name,
                err,
            )
            history_entry = {
                "iter": it,
                "tool_name": tool_name,
                "args": _args_summary(raw_args),
                # P0-1: include args_full so the 3-consecutive-identical-call
                # infinite-loop guard can deep-compare repeated invalid-arg
                # calls too (stripped before persist on every return path).
                "args_full": raw_args,
                "error": f"invalid_args:{err}",
                "latency_ms": 0,
            }
            history.append(history_entry)
            # Append the assistant tool_use turn BEFORE its matching tool
            # result — Bedrock Nova (via LiteLLM) requires the toolUse block to
            # precede its toolResult block, matched by id.
            messages.append(ai_msg)
            messages.append(ToolMessage(content=json.dumps({"error": err}), tool_call_id=tc_id))
            _append_skipped_parallel_tool_results(messages, tool_calls)
            # Emit tool_call (with error).
            emit(
                event_type="tool_call",
                user_key=user_key,
                chat_id=state.chat_id,
                thread_id=state.thread_id,
                turn_no=state.turn_no or 1,
                payload={
                    "tool_name": tool_name or "<unknown>",
                    "iteration_no": it,
                    "latency_ms": 0,
                    "error": err,
                    "args_summary": _args_summary(raw_args),
                },
            )
            continue

        # Infinite-loop guard — 3 consecutive identical (tool_name, args).
        if len(history) >= 2:
            last2 = history[-2:]
            if all(h.get("tool_name") == tool_name for h in last2) and all(
                _is_identical(h.get("args_full", {}), raw_args) for h in last2
            ):
                fb = await _fallback_respond(state, sess, "infinite_loop_guard", ctx=ctx)
                # Strip args_full before persisting history (keep small).
                for h in history:
                    h.pop("args_full", None)
                return {
                    "agent_iterations": iterations,
                    "agent_status": "exhausted",
                    "tool_call_history": history,
                    "response_text": fb.get("response_text"),
                }

        # B9 — 2-strike soft guard for expensive search tools. Beta logs show
        # the LLM firing identical search/refine queries 3-4 times per turn
        # (Modal embed + DB RPC every time, ~5s each). The 3-strike guard
        # above only kicks in AFTER the second wasteful dispatch. Here we
        # short-circuit the SECOND identical call: skip dispatch, return a
        # synthetic "duplicate_call" result with a directive nudging the LLM
        # to vary the args or call respond. The 3-strike exhaust fallback
        # still fires if the LLM ignores the directive and tries a third time.
        if (
            tool_name in ("search_products", "refine_search")
            and history
            and history[-1].get("tool_name") == tool_name
            and _is_identical(history[-1].get("args_full", {}), raw_args)
        ):
            dup_result = {
                "ok": False,
                "error": "duplicate_call",
                "_directive": (
                    "You just called this tool with identical args on the previous "
                    "iteration. Re-running it returns the same results — do NOT "
                    "dispatch again. On the next step you MUST either:\n"
                    "(A) Modify at least one arg (different boost_keywords, "
                    "action, price clamp, color); OR\n"
                    "(B) Call respond using the results already in the conversation."
                ),
            }
            history_entry = {
                "iter": it,
                "tool_name": tool_name,
                "args": _args_summary(raw_args),
                "args_full": raw_args,
                "error": "duplicate_call_blocked",
                "latency_ms": 0,
            }
            history.append(history_entry)
            messages.append(ai_msg)
            messages.append(ToolMessage(content=json.dumps(dup_result), tool_call_id=tc_id))
            _append_skipped_parallel_tool_results(messages, tool_calls)
            emit(
                event_type="tool_call",
                user_key=user_key,
                chat_id=state.chat_id,
                thread_id=state.thread_id,
                turn_no=state.turn_no or 1,
                payload={
                    "tool_name": tool_name,
                    "iteration_no": it,
                    "latency_ms": 0,
                    "error": "duplicate_call_blocked",
                    "args_summary": _args_summary(raw_args),
                },
            )
            logger.info("🔁 [v3:dup_guard] blocked duplicate %s call at iter=%d", tool_name, it)
            continue

        # Dispatch — with transient-error retry (tools internally call the
        # same throttled proxy: analyze_image / search both hit Bedrock via
        # LiteLLM). On a transient 5xx/timeout we retry the dispatch up to
        # `tool_max_retries` time(s) with short backoff before recording the
        # tool error and continuing the loop. Non-transient → record now.
        #
        # EXCEPTION: the TERMINAL `respond` tool is NEVER retried. Its side
        # effects (channel text + card carousel sends) are not idempotent —
        # a partial send followed by a full dispatch retry double-sends the
        # text and duplicates every card the user already saw (the real
        # SPEC-AGENT-V2-REACT bug). A retry has no benefit here (the user
        # already saw the message) and only harm; per-message idempotency
        # tracking would be strictly more complex for zero upside. So for
        # `respond`: max retries = 0 on ANY exception (transient or not), and
        # it gets a dedicated generous wall timeout (AGENT_RESPOND_TIMEOUT_S)
        # so a slow-but-legit 12-card carousel does not raise a false-positive
        # TimeoutError mid-send. `respond` terminates the loop regardless.
        is_terminal = bool(REGISTRY[tool_name]["terminates_loop"])
        effective_max_retries = 0 if is_terminal else tool_max_retries
        effective_timeout = float(settings.AGENT_RESPOND_TIMEOUT_S) if is_terminal else tool_timeout

        # SPEC-AGENT-UX-P0-001 / REQ-UX-003 — typing indicator hook.
        # search/refine 는 수초 걸리는 임베딩 + RPC, respond 는 카드 캐러셀
        # 전송 직전. 사용자가 "응답이 오긴 오나" 의심하지 않도록 'typing…'
        # 인디케이터 1회 발사 (fire-and-forget, fail-open).
        if tool_name in _TYPING_HOOK_TOOLS:
            _fire_typing(ctx)

        # Pre-dispatch trace — what the LLM asked us to do this iteration.
        logger.info(
            "🔧 [tool:%s] dispatch iter=%d args=%s",
            tool_name,
            it,
            json.dumps(_args_summary(raw_args), ensure_ascii=False),
        )

        # Langfuse span around the whole retry-wrapped dispatch. Previously
        # tool bodies were invisible in traces: only inner `pipeline.*` spans
        # surfaced, leaving 25-40s of tool-side work (DB fetches, embedding
        # anchors, ranking, card hydration) unaccounted for under `node.agent`.
        # Now every ReAct iteration produces a `tool.<name>` span whose latency
        # matches the retry-inclusive wall clock.
        _span_name = REGISTRY[tool_name].get("langfuse_span_tag", f"tool.{tool_name}")
        t0 = time.monotonic()
        result: dict[str, Any]
        dispatch_err: str | None = None
        # Emit periodic `progress` heartbeats to the SSE stream while the tool
        # dispatch runs. The mobile client resets its stall-timeout on each
        # progress event; without this, a slow tool call (esp. search_products
        # with a cold Modal embed) that exceeds the client's 20s stall window
        # triggers a spurious "요청을 처리하지 못했어요" banner even though the
        # server is legitimately mid-way through the request. Observed
        # 2026-07-06 trace 72646c8b: pin.it pick_item → search_products
        # attempts=2 latency=22.96s → client stalled at 20s → banner + stream
        # cancel → the eventual respond text + 5 cards never reached the user.
        # Mirrors the vision heartbeat (SPEC-VISION-PROGRESS). Fire-and-forget,
        # fail-open: any exception in the heartbeat is silently swallowed so
        # tracing/adapter transients cannot break tool execution.
        from app.graphs.nodes._adapter_ctx import _adapter_var

        _hb_adapter = _adapter_var.get()
        _hb_chat_id = ctx.get("chat_id")

        async def _tool_heartbeat() -> None:
            if _hb_adapter is None or _hb_chat_id is None:
                return
            try:
                while True:
                    await asyncio.sleep(3.0)
                    try:
                        await _hb_adapter.send_progress(int(_hb_chat_id), f"tool:{tool_name}")
                    except Exception:  # noqa: BLE001 — never block dispatch
                        return
            except asyncio.CancelledError:
                return

        hb_task = asyncio.create_task(_tool_heartbeat())
        try:
            with start_as_current_span(
                _span_name,
                input={"iter": it, "args": _args_summary(raw_args)},
            ):
                for attempt in range(effective_max_retries + 1):
                    try:
                        dispatcher = _resolve_dispatcher(tool_name)
                        result = await asyncio.wait_for(dispatcher(raw_args, ctx), timeout=effective_timeout)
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
                        transient = _is_transient(exc)
                        retries_left = attempt < effective_max_retries
                        if not (transient and retries_left):
                            break
                        backoff = _TOOL_BACKOFF[min(attempt, len(_TOOL_BACKOFF) - 1)]
                        if time.monotonic() + backoff >= turn_deadline:
                            logger.warning(
                                "[agent_v2] tool %s transient error but turn deadline reached: %r",
                                tool_name,
                                exc,
                            )
                            break
                        logger.warning(
                            "[agent_v2] tool %s transient error (attempt %d/%d), retrying in %.1fs: %r",
                            tool_name,
                            attempt + 1,
                            tool_max_retries,
                            backoff,
                            exc,
                        )
                        await asyncio.sleep(backoff)
                latency_ms = int((time.monotonic() - t0) * 1000)
                # Attach compact outcome to the span so slow tools are inspectable
                # in Langfuse without opening the trace payload.
                _span_meta = {
                    "latency_ms": latency_ms,
                    "attempts": attempt + 1,
                    "error": dispatch_err,
                    "candidates_count": result.get("candidates_count"),
                    "card_sent": result.get("card_sent"),
                }
                update_current_span(metadata={k: v for k, v in _span_meta.items() if v is not None})
        finally:
            hb_task.cancel()

        if dispatch_err:
            logger.info("🔧 [tool:%s] → err %s %dms", tool_name, dispatch_err, latency_ms)
        else:
            # Surface a compact result preview so we can see WHAT came back
            # (candidates_count, card_sent, refined query, error flags) without
            # having to grep service-level logs.
            _preview_keys = (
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
            preview = {k: result.get(k) for k in _preview_keys if k in result}
            logger.info(
                "🔧 [tool:%s] → ok %dms result=%s",
                tool_name,
                latency_ms,
                json.dumps(preview, ensure_ascii=False, default=str),
            )

        history_entry = {
            "iter": it,
            "tool_name": tool_name,
            "args": _args_summary(raw_args),
            "args_full": raw_args,
            "result_summary": {
                k: result.get(k)
                for k in ("ok", "error", "candidates_count", "card_sent", "notice", "digest")
                if k in result
            },
            "latency_ms": latency_ms,
            "error": dispatch_err,
        }
        history.append(history_entry)

        emit(
            event_type="tool_call",
            user_key=user_key,
            chat_id=state.chat_id,
            thread_id=state.thread_id,
            turn_no=state.turn_no or 1,
            payload={
                "tool_name": tool_name,
                "iteration_no": it,
                "latency_ms": latency_ms,
                "error": dispatch_err,
                "args_summary": _args_summary(raw_args),
                "result_summary": history_entry["result_summary"],
            },
        )

        # ── SPEC-AGENT-V2-CLEANUP-001 — Reflexion in-loop evaluation (ALWAYS) ─
        # tool ∈ {search_products, refine_search} & result.ok → wrap the
        # existing evaluator helper, merge a `_quality` marker into the
        # ToolMessage the LLM sees next so it can AUTONOMOUSLY decide refine
        # vs respond (the agent never forces a refine).
        #
        # Invariants (REQ-AGENT-V3-REFLEX-BOUND-001):
        #  - per-turn ctx counter `_v3_reflexion_count` < SELF_CRITIQUE_MAX_ITERATIONS
        #  - evaluator call does NOT touch `history` / `tool_call_history`
        #  - evaluator call does NOT consume a ReAct iteration (in-dispatch
        #    side call) → infinite-loop guard unaffected
        # NARROW SCOPE (2026-05-20): Reflexion 이 매 성공 검색에 발동해 false-positive
        # refine 사이클을 양산하던 문제 (사용자가 ma-1 카키 검색 → 유효한 MA-1 결과
        # 받았는데 evaluator LLM 이 색이 sage/olive 라 score=0.0 → 헛 refine →
        # iter cap 도달 → exhaust). 진짜 가치 있는 케이스는 "0건 반환" 같은 명백한
        # 실패뿐이므로 그때만 발동시킨다. evaluator 자체에 empty-result fastpath
        # 가 이미 있어 LLM 호출도 안 함 → 비용/지연 무료.
        _reflexion_eligible = (
            tool_name in ("search_products", "refine_search")
            and isinstance(result, dict)
            and result.get("ok")
            and int(result.get("candidates_count") or 0) == 0
        )
        if _reflexion_eligible:
            from app.agents._reflexion import RESULT_COUNT_KEY

            # This search's own count (0) — sess.last_results may still hold the
            # previous search's cards, which must not be graded as this result.
            ctx[RESULT_COUNT_KEY] = 0
            quality = await _maybe_reflexion(state, sess, ctx, turn_deadline)
            if quality is not None:
                result = {**result, "_quality": quality}
                if quality.get("skipped") and quality.get("reason") == "deadline":
                    logger.info("🔬 [v3:reflexion] skip · deadline (residual≤0)")
                else:
                    _score = quality.get("score")
                    _decision = "refine" if quality.get("retry_suggested") else "accept"
                    logger.info("🔬 [v3:reflexion] eval score=%s → %s", _score, _decision)
                    # B7 — when search returned 0 results and reflexion confirms
                    # retry, the LLM has been observed to drop the `_quality`
                    # signal and produce no visible action (silent turn → user
                    # feels ignored). Force one of two visible actions on the
                    # next step. This is a directive only — the LLM still picks
                    # which path; we just forbid silence.
                    if quality.get("retry_suggested") and not quality.get("skipped"):
                        result["_directive"] = (
                            "Search returned 0 results. On the next step you MUST take ONE of "
                            "these actions — silence is forbidden:\n"
                            "(A) Call refine_search with BROADER terms: drop subcategory and "
                            "brand filters, keep only the core garment + color; OR\n"
                            "(B) Call respond with a brief apology in the user's language "
                            "explaining no matches were found, and ask them to share a "
                            "different reference (color, occasion, or another photo).\n"
                            "Do NOT repeat the same query verbatim."
                        )
            else:
                logger.info("🔬 [v3:reflexion] skip · cap/error")

        # Termination check (REQ-AGENT-LOOP-TERMINATION-001).
        if REGISTRY[tool_name]["terminates_loop"]:
            status = "done"
            break

        # Append the assistant tool_use turn BEFORE its matching tool result
        # for the next LLM turn — Bedrock Nova (via LiteLLM) requires the
        # toolUse block to precede its toolResult block, matched by id.
        messages.append(ai_msg)
        messages.append(ToolMessage(content=json.dumps(result, default=str)[:2000], tool_call_id=tc_id))
        _append_skipped_parallel_tool_results(messages, tool_calls)

    else:
        # for-else: loop completed without break (no respond) → exhaustion.
        fb = await _fallback_respond(state, sess, "iteration_cap_reached", ctx=ctx)
        # Strip args_full before persisting history (keep small).
        for h in history:
            h.pop("args_full", None)
        if cumulative_tokens > 0:
            try:
                from app.infrastructure.cache.token_cap import increment as _cap_increment

                await _cap_increment(_cap_subject_id(state), cumulative_tokens)
            except Exception:  # noqa: BLE001
                pass
        return {
            "agent_iterations": iterations,
            "agent_status": "exhausted",
            "tool_call_history": history,
            "response_text": fb.get("response_text"),
            "total_tokens": cumulative_tokens,
        }

    # Strip args_full before persisting.
    for h in history:
        h.pop("args_full", None)
    logger.info("🏁 [agent] respond · iters=%d tokens≈%d", iterations, cumulative_tokens)

    # SPEC-DAILY-TOKEN-CAP-001 — record actual token usage after each turn.
    if cumulative_tokens > 0:
        try:
            from app.infrastructure.cache.token_cap import increment as _cap_increment

            await _cap_increment(_cap_subject_id(state), cumulative_tokens)
        except Exception:  # noqa: BLE001 — fail-open, never block respond
            pass

    return {
        "agent_iterations": iterations,
        "agent_status": status,
        "tool_call_history": history,
        "response_text": None,
        "total_tokens": cumulative_tokens,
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
