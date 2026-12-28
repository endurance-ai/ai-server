"""ReAct 루프 보조 함수: 일시 오류 판정, typing 표시, 툴 인자 요약·중복 판정, 병렬 툴 결과 보정.

`app/agents/react_loop.py` 에서 분리했다. 루프 본체는 react_loop 에 있다.
"""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any

from langchain_core.messages import ToolMessage

logger = logging.getLogger(__name__)

_TRANSIENT_STATUS = {500, 502, 503, 504}
_TRANSIENT_MARKERS = (
    "internal server error",
    "throttl",
    "503",
    "502",
    "504",
    "timeout",
    "timed out",
    "service unavailable",
    "bad gateway",
    "gateway timeout",
)


def _is_transient(exc: BaseException) -> bool:
    """Classify whether `exc` is a retryable transient infra error.

    Conservative by design: when unsure, return False so real bugs (4xx,
    JSON-malformation, contract violations) are NOT masked by retries.

    Transient = HTTP 5xx (500/502/503/504) from httpx/openai/litellm, OR a
    timeout (asyncio.TimeoutError / builtin TimeoutError), OR an error message
    that clearly signals throttling / 5xx / timeout.
    """
    if isinstance(exc, (asyncio.TimeoutError, TimeoutError)):
        return True

    # Structured status code (httpx.HTTPStatusError, openai.APIStatusError,
    # litellm exceptions all expose .status_code or a nested .response).
    status = getattr(exc, "status_code", None)
    if status is None:
        resp = getattr(exc, "response", None)
        status = getattr(resp, "status_code", None)
    if isinstance(status, int):
        return status in _TRANSIENT_STATUS

    # Fall back to message inspection — but only for clearly-transient markers.
    # 4xx (400/401/403/404/422) never match these markers, so they fail closed.
    msg = str(exc).lower()
    if "400" in msg or "401" in msg or "403" in msg or "404" in msg or "422" in msg:
        # A 4xx code present in the message → treat as NON-transient even if a
        # transient marker also appears (avoid masking a real client error).
        return False
    return any(m in msg for m in _TRANSIENT_MARKERS)


# SPEC-AGENT-UX-P0-001 / REQ-UX-003 — typing indicator allow-list.
# 명시적으로 이 3개 tool 진입 직전에만 1회 호출. 다른 tool 추가는 SPEC 변경 필요.
# @MX:NOTE: [AUTO] SPEC-AGENT-UX-P0-001 REQ-UX-003 — typing-hook allow-list.
_TYPING_HOOK_TOOLS: frozenset[str] = frozenset({"search_products", "refine_search", "respond"})


def _fire_typing(ctx: dict[str, Any]) -> None:
    """Fire-and-forget typing indicator. Never raises (REQ-UX-003 fail-open).

    `_dispatch_tool` 분기에서 호출. `asyncio.create_task` 로 dispatch 본문을
    block 하지 않는다. adapter / chat_id 누락 시 silently skip.
    """
    try:
        from app.graphs.nodes._adapter_ctx import get_adapter

        adapter = get_adapter()
        chat_id = ctx.get("chat_id")
        if adapter is None or chat_id is None:
            return
        asyncio.create_task(adapter.send_chat_action(int(chat_id), "typing"))
    except Exception as exc:  # noqa: BLE001 — fail-open
        logger.debug("typing indicator skipped: %r", exc)


def _args_summary(args: dict[str, Any]) -> dict[str, Any]:
    """Compact summary safe for tool_call event payload."""
    out: dict[str, Any] = {}
    for k, v in list(args.items())[:8]:
        if isinstance(v, str):
            out[k] = v[:120]
        elif isinstance(v, (int, float, bool)) or v is None:
            out[k] = v
        elif isinstance(v, list):
            out[k] = f"list[{len(v)}]"
        elif isinstance(v, dict):
            out[k] = f"dict[{len(v)}]"
        else:
            out[k] = str(type(v).__name__)
    return out


def _is_identical(a: dict[str, Any], b: dict[str, Any]) -> bool:
    try:
        return json.dumps(a, sort_keys=True, default=str) == json.dumps(b, sort_keys=True, default=str)
    except Exception:  # noqa: BLE001
        return False


def _extract_ai_text(ai_msg: Any) -> str:
    """Extract the plain-text portion of an AIMessage.

    Anthropic returns `content` as either a `str` (simple text) or a list of
    content blocks (`[{"type": "text", "text": ...}, {"type": "thinking", ...}]`).
    We only care about the visible text — thinking/tool_use blocks are ignored.
    """
    content = getattr(ai_msg, "content", None)
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        parts: list[str] = []
        for block in content:
            if not isinstance(block, dict):
                continue
            if block.get("type") == "text":
                text = block.get("text")
                if isinstance(text, str):
                    parts.append(text)
        return "".join(parts).strip()
    return ""


def _append_skipped_parallel_tool_results(messages: list[Any], tool_calls: list[Any]) -> int:
    """Append synthetic ToolMessage for every tool_call beyond the first.

    Bedrock Claude (via LiteLLM) requires every assistant `toolUse` block to be
    paired with a matching `toolResult` block in the next message — otherwise
    the next ainvoke 400s with "Expected toolResult blocks at messages.N.content
    for the following Ids: ...".

    The ReAct loop intentionally honors only `tool_calls[0]` per iteration
    (sequential ReAct policy). When the LLM emits parallel tool_calls (Haiku
    4.5 does this freely), tc[1:] would otherwise leave orphan toolUse ids in
    the assistant turn. This helper appends a `skipped_parallel_call`
    tool_result for each extra id so the transcript is well-formed.

    Returns the number of synthetic results appended.
    """
    extras = tool_calls[1:] if len(tool_calls) > 1 else []
    if not extras:
        return 0
    appended = 0
    for tc in extras:
        tc_id = tc.get("id") if isinstance(tc, dict) else getattr(tc, "id", None)
        if not tc_id:
            continue
        tc_name = tc.get("name") if isinstance(tc, dict) else getattr(tc, "name", None)
        messages.append(
            ToolMessage(
                content=json.dumps(
                    {
                        "ok": False,
                        "error": "skipped_parallel_call",
                        "note": (
                            "ReAct policy is sequential — only one tool call per "
                            "iteration is dispatched. Re-issue this call in the "
                            "next step if it is still needed."
                        ),
                        "tool_name": tc_name,
                    }
                ),
                tool_call_id=tc_id,
            )
        )
        appended += 1
    if appended:
        logger.info(
            "🔧 [agent] parallel tool_calls: kept 1, skipped %d (synthetic results appended)",
            appended,
        )
    return appended
