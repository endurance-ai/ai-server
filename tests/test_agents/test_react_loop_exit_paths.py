"""ReAct 루프 종료 경로별 반환 형태 고정 테스트.

루프 본체를 단계 함수로 나눌 때 기존 테스트가 실행하지 않던 경로(id 없는 tool_call,
라우터 모델 전환)와, 종료 경로마다 다른 반환 형태(total_tokens 포함 여부, args_full 정리,
일일 토큰 한도 기록)를 분리 전 동작 그대로 고정한다.
"""

from __future__ import annotations

from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.agents import react_loop as rl
from app.channels.schemas import ChannelMessage
from app.core import config as cfg
from app.graphs.state import WorkingState
from app.infrastructure.memory.session import Session, SessionState


class _AIMessage:
    def __init__(self, tool_calls: list[dict], content: str = "", tokens: int = 100) -> None:
        self.tool_calls = tool_calls
        self.content = content
        self.usage_metadata = {"total_tokens": tokens}


class _LLM:
    """ainvoke 마다 준비된 응답을 하나씩 돌려주고, 받은 메시지를 복사해 기록한다."""

    def __init__(self, responses: list, name: str = "base") -> None:
        self._responses = list(responses)
        self.name = name
        self.calls: list[list] = []

    async def ainvoke(self, messages, **_kw):
        self.calls.append(list(messages))
        resp = self._responses.pop(0) if self._responses else _AIMessage([])
        if isinstance(resp, BaseException):
            raise resp
        return resp


def _respond(tc_id: str | None = "r1") -> dict:
    return {"name": "respond", "args": {"text": "골라봤어"}, "id": tc_id}


def _history_call(n: int, tc_id: str | None = "h1") -> dict:
    return {"name": "get_recent_history", "args": {"n": n}, "id": tc_id}


# 교정 지시 원문 — 분리 전 코드와 비교할 수 있도록 상수 이름 대신 문구를 직접 둔다.
_NUDGE_NO_TOOL_CALL = (
    "Your previous response had no tool call. You MUST call a tool. "
    "If you have nothing else to do, call `respond` with the final text."
)
_NUDGE_MISSING_TC_ID = (
    "Your previous tool call was missing an id. You MUST call a tool "
    "with a valid id. If you have nothing else to do, call `respond`."
)


def _state() -> WorkingState:
    msg = ChannelMessage(chat_id=42, text="hello", received_at=datetime.now(UTC))
    return WorkingState(message=msg, chat_id=42, from_user_id=99)


def _session() -> Session:
    return Session(chat_id=42, state=SessionState.IDLE)


@pytest.fixture
def cap_increment(monkeypatch) -> AsyncMock:
    """일일 토큰 한도 카운터 기록을 가로챈다."""
    mock = AsyncMock()
    monkeypatch.setattr("app.infrastructure.cache.token_cap.increment", mock)
    return mock


@pytest.fixture(autouse=True)
def _env(monkeypatch) -> None:
    adapter = MagicMock()
    adapter.send_text = AsyncMock()
    monkeypatch.setattr("app.graphs.nodes._adapter_ctx.get_adapter", lambda: adapter)
    monkeypatch.setattr(
        "app.agents.tools.get_recent_history.dispatch",
        AsyncMock(return_value={"ok": True, "events": []}),
    )
    monkeypatch.setattr(rl, "_LLM_BACKOFF", (0.0, 0.0))
    monkeypatch.setattr(rl, "_TOOL_BACKOFF", (0.0,))
    monkeypatch.setattr(cfg.settings, "AGENT_ROUTER_LLM_MODEL", "", raising=False)


@pytest.mark.asyncio
async def test_missing_tool_call_id_nudges_then_continues(monkeypatch, cap_increment) -> None:
    llm = _LLM([_AIMessage([_history_call(5, tc_id=None)]), _AIMessage([_respond()])])
    monkeypatch.setattr(rl, "get_llm", lambda: llm)

    delta = await rl.run_react_loop(_state(), _session())

    assert delta["agent_status"] == "done"
    assert delta["agent_iterations"] == 2
    assert delta["total_tokens"] == 200
    # 두 번째 호출의 마지막 메시지가 id 누락 교정 지시다.
    assert llm.calls[1][-1] == {"role": "user", "content": _NUDGE_MISSING_TC_ID}
    cap_increment.assert_awaited_once()


@pytest.mark.asyncio
async def test_missing_tool_call_id_streak_resets_each_time(monkeypatch, cap_increment) -> None:
    """분리 전 동작: tool_call 이 있으면 id 검사 전에 연속 오류 횟수를 0으로 되돌린다.

    그래서 id 누락만 반복되면 횟수가 1에서 더 오르지 않고, 뒤이어 빈 응답이 와야 2가 되어 종료한다.
    """
    llm = _LLM(
        [
            _AIMessage([_history_call(5, tc_id=None)]),
            _AIMessage([_history_call(6, tc_id=None)]),
            _AIMessage([]),
        ]
    )
    monkeypatch.setattr(rl, "get_llm", lambda: llm)

    delta = await rl.run_react_loop(_state(), _session())

    assert delta["agent_status"] == "exhausted"
    assert delta["agent_iterations"] == 3
    assert "total_tokens" not in delta
    cap_increment.assert_not_awaited()


@pytest.mark.asyncio
async def test_empty_response_twice_exhausts(monkeypatch, cap_increment) -> None:
    llm = _LLM([_AIMessage([]), _AIMessage([])])
    monkeypatch.setattr(rl, "get_llm", lambda: llm)

    delta = await rl.run_react_loop(_state(), _session())

    assert delta["agent_status"] == "exhausted"
    assert delta["agent_iterations"] == 2
    assert llm.calls[1][-1] == {"role": "user", "content": _NUDGE_NO_TOOL_CALL}
    assert "total_tokens" not in delta
    cap_increment.assert_not_awaited()


@pytest.mark.asyncio
async def test_infinite_loop_guard_strips_args_without_tokens(monkeypatch, cap_increment) -> None:
    llm = _LLM([_AIMessage([_history_call(5)]) for _ in range(3)])
    monkeypatch.setattr(rl, "get_llm", lambda: llm)

    delta = await rl.run_react_loop(_state(), _session())

    assert delta["agent_status"] == "exhausted"
    assert delta["agent_iterations"] == 3
    assert len(delta["tool_call_history"]) == 2
    assert all("args_full" not in h for h in delta["tool_call_history"])
    assert "total_tokens" not in delta
    cap_increment.assert_not_awaited()


@pytest.mark.asyncio
async def test_iteration_cap_records_tokens(monkeypatch, cap_increment) -> None:
    llm = _LLM([_AIMessage([_history_call(n)]) for n in range(3)])
    monkeypatch.setattr(rl, "get_llm", lambda: llm)
    monkeypatch.setattr(cfg.settings, "AGENT_MAX_ITERATIONS", 3, raising=False)

    delta = await rl.run_react_loop(_state(), _session())

    assert delta["agent_status"] == "exhausted"
    assert delta["total_tokens"] == 300
    assert all("args_full" not in h for h in delta["tool_call_history"])
    cap_increment.assert_awaited_once()
    assert cap_increment.await_args.args[1] == 300


@pytest.mark.asyncio
async def test_token_budget_exceeded_records_cap_keeps_args(monkeypatch, cap_increment) -> None:
    llm = _LLM([_AIMessage([_history_call(5)]), _AIMessage([_respond()])])
    monkeypatch.setattr(rl, "get_llm", lambda: llm)
    monkeypatch.setattr(cfg.settings, "AGENT_TURN_TOKEN_BUDGET", 50, raising=False)

    delta = await rl.run_react_loop(_state(), _session())

    assert delta["agent_status"] == "exhausted"
    assert delta["agent_iterations"] == 2
    assert len(llm.calls) == 1
    assert "total_tokens" not in delta
    # 분리 전 동작: 이 경로는 args_full 을 지우지 않는다.
    assert "args_full" in delta["tool_call_history"][0]
    cap_increment.assert_awaited_once()
    assert cap_increment.await_args.args[1] == 100


@pytest.mark.asyncio
async def test_llm_error_exhausts_without_cap(monkeypatch, cap_increment) -> None:
    llm = _LLM([_AIMessage([_history_call(5)]), ValueError("boom")])
    monkeypatch.setattr(rl, "get_llm", lambda: llm)

    delta = await rl.run_react_loop(_state(), _session())

    assert delta["agent_status"] == "exhausted"
    assert delta["agent_iterations"] == 2
    assert "total_tokens" not in delta
    # 분리 전 동작: LLM 실패 경로는 앞선 iteration 의 토큰을 일일 한도에 기록하지 않는다.
    cap_increment.assert_not_awaited()


@pytest.mark.asyncio
async def test_router_model_handles_first_iterations(monkeypatch, cap_increment) -> None:
    base = _LLM([_AIMessage([_respond()])], name="base")
    router = _LLM([_AIMessage([_history_call(5)])], name="router")
    monkeypatch.setattr(rl, "get_llm", lambda model=None: router if model == "router-model" else base)
    monkeypatch.setattr(cfg.settings, "AGENT_ROUTER_LLM_MODEL", "router-model", raising=False)
    monkeypatch.setattr(cfg.settings, "AGENT_ROUTER_ITERATIONS", 1, raising=False)

    delta = await rl.run_react_loop(_state(), _session())

    assert delta["agent_status"] == "done"
    assert len(router.calls) == 1
    assert len(base.calls) == 1
