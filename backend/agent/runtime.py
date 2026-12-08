"""Runs one question through a Managed Agents session and yields UI events.

Flow for each question (see docs/DESIGN.md, sections 3 and 5):
1. Open the session's event stream first, then send the user's message (stream-first, so no
   early events are missed).
2. For each `agent.custom_tool_use` event, run the tool locally (ToolExecutor) and send back a
   `user.custom_tool_result`. The SQL runs here, as the user's read-only, row-limited role.
3. Stop when the session goes idle with any stop reason other than `requires_action`.

Limits: a wall-clock timer sends `user.interrupt`; the executor enforces the tool-call and
SQL-failure limits; the session budget (set at session creation) caps spend.
If the stream drops, reconnect, replay this question's events from history, and answer any
tool call still pending (otherwise the session would wait forever).
"""
from __future__ import annotations

import json
import threading
import time
from dataclasses import dataclass
from typing import Any, Iterator

import anthropic

from app.config import AGENT_IDS_FILE, settings
from tools.executor import ToolExecutor

# USD per million tokens for claude-opus-5-5 (list prices; re-check before budgeting).
PRICE_PER_MTOK = {"input": 4.00, "output": 20.00, "cache_read": 0.20, "cache_write": 5.00}
MAX_RECONNECTS = 3


class _StreamEnded(Exception):
    """The SSE stream closed before the question finished."""


def load_agent_ids() -> dict[str, Any]:
    if not AGENT_IDS_FILE.exists():
        raise RuntimeError("Agent not set up. Run: cd backend && ../.venv/bin/python -m agent.setup_agent")
    return json.loads(AGENT_IDS_FILE.read_text())


@dataclass
class Usage:
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    model_requests: int = 0

    def add(self, mu: Any) -> None:
        self.input_tokens += getattr(mu, "input_tokens", 0) or 0
        self.output_tokens += getattr(mu, "output_tokens", 0) or 0
        self.cache_read_tokens += getattr(mu, "cache_read_input_tokens", 0) or 0
        self.cache_write_tokens += getattr(mu, "cache_creation_input_tokens", 0) or 0
        self.model_requests += 1

    @property
    def cost_usd(self) -> float:
        p = PRICE_PER_MTOK
        return (self.input_tokens * p["input"] + self.output_tokens * p["output"]
                + self.cache_read_tokens * p["cache_read"] + self.cache_write_tokens * p["cache_write"]) / 1e6

    def as_dict(self) -> dict[str, Any]:
        return {"input_tokens": self.input_tokens, "output_tokens": self.output_tokens,
                "cache_read_tokens": self.cache_read_tokens, "cache_write_tokens": self.cache_write_tokens,
                "model_requests": self.model_requests, "token_cost_usd": round(self.cost_usd, 4)}


class _QuestionState:
    def __init__(self) -> None:
        self.seen: set[str] = set()
        self.answered: set[str] = set()
        self.done = False
        self.stop_reason: str | None = None
        self.interrupt_reason: str | None = None
        self.usage = Usage()
        self.narration: list[str] = []


class AgentRuntime:
    def __init__(self, client: Any | None = None, ids: dict[str, Any] | None = None):
        self.client = client or anthropic.Anthropic()
        self.ids = ids or load_agent_ids()

    # ---- sessions -----------------------------------------------------------------------
    def create_session(self, user_id: str, title: str) -> str:
        session = self.client.beta.sessions.create(
            agent={"type": "agent", "id": self.ids["agent_id"], "version": self.ids["agent_version"]},
            environment_id=self.ids["environment_id"],
            title=title[:100],
            budget={"type": "limit",
                    "max_list_cost": {"amount": str(settings.session_budget_cents), "currency": "USD"}},
            metadata={"user": user_id, "app": "data-analysis-agent"},
        )
        return session.id

    # ---- one question -------------------------------------------------------------------
    def ask(self, session_id: str, executor: ToolExecutor, question: str) -> Iterator[dict[str, Any]]:
        executor.reset_question_counters()
        st = _QuestionState()
        started = time.monotonic()
        sessions = self.client.beta.sessions

        def interrupt(reason: str) -> None:
            if st.interrupt_reason:
                return
            st.interrupt_reason = reason
            try:
                sessions.events.send(session_id=session_id, events=[{"type": "user.interrupt"}])
            except anthropic.APIError:
                pass

        timer = threading.Timer(settings.question_timeout_s, interrupt, args=("time limit",))
        timer.daemon = True
        message_id: str | None = None
        reconnects = 0
        yield {"type": "status", "text": "Thinking about the question"}
        try:
            while not st.done:
                try:
                    with sessions.events.stream(session_id=session_id) as stream:
                        if message_id is None:
                            sent = sessions.events.send(session_id=session_id, events=[{
                                "type": "user.message", "content": [{"type": "text", "text": question}]}])
                            message_id = sent.data[0].id if sent.data else ""
                            timer.start()
                        else:
                            # Reconnected: catch up on what happened while the stream was down.
                            yield from self._replay_since(session_id, message_id, st, executor, interrupt)
                        for event in stream:
                            if st.done:
                                break
                            yield from self._handle(session_id, event, st, executor, interrupt)
                        if not st.done:
                            raise _StreamEnded("stream ended early")
                except (anthropic.APIConnectionError, anthropic.APITimeoutError, _StreamEnded) as e:
                    reconnects += 1
                    if reconnects > MAX_RECONNECTS or message_id is None:
                        yield {"type": "error", "text": f"Lost the connection to the agent: {e}"}
                        break
                    yield {"type": "status", "text": "Connection dropped; reconnecting"}
                    time.sleep(min(2 ** reconnects, 8))
        except anthropic.APIStatusError as e:
            yield {"type": "error", "text": f"Claude API error {e.status_code}: {e.message}"}
        finally:
            timer.cancel()

        if st.interrupt_reason:
            yield {"type": "error", "text": f"Stopped: {st.interrupt_reason}."}
        if st.stop_reason == "budget_reached":
            yield {"type": "error", "text": "This chat reached its spending limit. Start a new chat to continue."}
        elif st.stop_reason == "refusal":
            yield {"type": "error", "text": "The model declined to answer this request."}
        elif st.stop_reason == "retries_exhausted":
            yield {"type": "error", "text": "The agent failed after several retries. Please try again."}
        if executor.final_answer is None and st.narration:
            # No structured answer (interrupted, refused, or the model skipped final_answer).
            yield {"type": "answer", "answer": {
                "answer": "\n".join(st.narration)[-4000:], "key_numbers": [], "sql": "", "tables_used": [],
                "assumptions": [], "caveats": ["The agent did not return a structured, checked answer."],
                "confidence": "low", "follow_ups": [], "ungrounded_numbers": []}}
        yield {"type": "done", "usage": st.usage.as_dict(), "tool_calls": executor.tool_calls,
               "elapsed_s": round(time.monotonic() - started, 1), "stop_reason": st.stop_reason}

    # ---- event handling -----------------------------------------------------------------
    def _handle(self, session_id: str, event: Any, st: _QuestionState, executor: ToolExecutor,
                interrupt) -> Iterator[dict[str, Any]]:
        eid = getattr(event, "id", None)
        if eid and eid in st.seen:
            # Still honour terminal events seen in history before the live stream caught up.
            if event.type == "session.status_idle" and event.stop_reason.type != "requires_action":
                st.done = True
            return
        if eid:
            st.seen.add(eid)
        etype = event.type

        if etype == "agent.message":
            text = "".join(b.text for b in event.content if getattr(b, "type", "") == "text")
            if text.strip():
                st.narration.append(text)
                yield {"type": "narration", "text": text}
        elif etype == "agent.thinking":
            yield {"type": "status", "text": "Thinking"}
        elif etype == "agent.custom_tool_use":
            if event.id in st.answered:
                return
            yield {"type": "tool_start", "id": event.id, "name": event.name, "input": _brief_input(event.name, event.input)}
            outcome = executor.execute(event.name, event.input)
            self.client.beta.sessions.events.send(session_id=session_id, events=[{
                "type": "user.custom_tool_result", "custom_tool_use_id": event.id,
                "content": [{"type": "text", "text": outcome.text}], "is_error": outcome.is_error}])
            st.answered.add(event.id)
            yield {"type": "tool_end", "id": event.id, "name": event.name, "ok": not outcome.is_error, **outcome.ui}
            if executor.tool_calls > settings.max_tool_calls + 3:
                interrupt("too many tool calls")
        elif etype == "span.model_request_end":
            st.usage.add(event.model_usage)
            yield {"type": "usage", **st.usage.as_dict()}
        elif etype == "session.error":
            err = event.error
            yield {"type": "status", "text": f"Agent error ({getattr(err, 'type', 'unknown')}); the platform retries"}
        elif etype == "session.status_idle":
            reason = event.stop_reason.type
            if reason != "requires_action":
                st.stop_reason = reason
                st.done = True
        elif etype == "session.status_terminated":
            st.stop_reason = "terminated"
            st.done = True

    def _replay_since(self, session_id: str, message_id: str, st: _QuestionState, executor: ToolExecutor,
                      interrupt) -> Iterator[dict[str, Any]]:
        history = list(self.client.beta.sessions.events.list(session_id=session_id, order="asc"))
        ids = [e.id for e in history]
        since = history[ids.index(message_id) + 1:] if message_id in ids else []
        # Mark tool calls that already have a result first, so none runs twice.
        st.answered.update(e.custom_tool_use_id for e in since if e.type == "user.custom_tool_result")
        for event in since:
            yield from self._handle(session_id, event, st, executor, interrupt)


def _brief_input(name: str, data: dict[str, Any]) -> dict[str, Any]:
    if name == "final_answer":
        return {}
    return {k: (v if not isinstance(v, str) or len(v) < 2000 else v[:2000] + "...") for k, v in (data or {}).items()}
