"""Runtime tests with a fake Managed Agents client: no network, no cost.

The fake replays a scripted session: the agent narrates, calls run_sql, reads our result,
then calls final_answer with a number taken from that result.
"""
import json
from types import SimpleNamespace as NS

import anthropic

from agent.runtime import AgentRuntime


def ev(type_, **kw):
    ev.n += 1
    return NS(id=f"sevt_{ev.n}", type=type_, **kw)


ev.n = 0


class FakeEvents:
    def __init__(self, script, drop_after=None):
        self.script = script          # function(sent_events) -> generator of events
        self.sent = []
        self.history = []
        self.drop_after = drop_after  # drop the first stream after N events
        self.streams_opened = 0

    def send(self, session_id, events):
        out = []
        for e in events:
            ev.n += 1
            rec = NS(id=f"sevt_{ev.n}", **e)
            self.sent.append(e)
            self.history.append(rec)
            out.append(rec)
        return NS(data=out)

    def stream(self, session_id):
        self.streams_opened += 1
        fake = self
        first = self.streams_opened == 1

        class _Ctx:
            def __enter__(self_inner):
                return fake._iter(first)

            def __exit__(self_inner, *a):
                return False

        return _Ctx()

    def _iter(self, first):
        if not hasattr(self, "_gen"):
            self._gen = self.script(self)
        count = 0
        for e in self._gen:
            self.history.append(e)
            yield e
            count += 1
            if first and self.drop_after and count >= self.drop_after:
                raise anthropic.APIConnectionError(message="dropped", request=None)

    def list(self, session_id, order="asc"):
        return list(self.history)


def fake_client(events):
    return NS(beta=NS(sessions=NS(events=events, create=lambda **kw: NS(id="sesn_test"))))


def usage():
    return NS(input_tokens=1000, output_tokens=200, cache_read_input_tokens=5000, cache_creation_input_tokens=0)


def happy_script(fake):
    yield ev("agent.message", content=[NS(type="text", text="Checking revenue by year.")])
    yield ev("span.model_request_end", model_usage=usage())
    call = ev("agent.custom_tool_use", name="run_sql", input={
        "purpose": "revenue by year",
        "sql": "SELECT extract(year FROM o.order_date)::int AS year, "
               "round(sum(oi.quantity * oi.unit_price * (1 - oi.discount)), 2) AS revenue "
               "FROM sales.order_items oi JOIN sales.orders o USING (order_id) "
               "WHERE o.status = 'completed' GROUP BY 1 ORDER BY 1"})
    yield call
    yield ev("session.status_idle", stop_reason=NS(type="requires_action"))
    result = next(e for e in fake.sent if e.get("custom_tool_use_id") == call.id)
    rows = json.loads(result["content"][0]["text"])["rows"]
    yield ev("span.model_request_end", model_usage=usage())
    final = ev("agent.custom_tool_use", name="final_answer", input={
        "answer": "Revenue grew from 2024 to 2025.", "confidence": "high", "sql": "SELECT ...",
        "key_numbers": [{"label": "2025 revenue", "value": rows[1][1], "unit": "USD"}]})
    yield final
    yield ev("session.status_idle", stop_reason=NS(type="requires_action"))
    yield ev("session.status_idle", stop_reason=NS(type="end_turn"))


def test_happy_path(executor):
    events = FakeEvents(happy_script)
    rt = AgentRuntime(client=fake_client(events), ids={"agent_id": "a", "agent_version": 1, "environment_id": "e"})
    out = list(rt.ask("sesn_test", executor, "How did revenue change by year?"))
    types = [o["type"] for o in out]
    assert events.sent[0]["type"] == "user.message"
    assert types.count("tool_start") == 2 and types.count("tool_end") == 2
    sql_end = next(o for o in out if o["type"] == "tool_end" and o["name"] == "run_sql")
    assert sql_end["ok"] and sql_end["row_count"] == 2
    answer = next(o for o in out if o["type"] == "tool_end" and o["name"] == "final_answer")["answer"]
    assert answer["ungrounded_numbers"] == []
    done = out[-1]
    assert done["type"] == "done" and done["stop_reason"] == "end_turn"
    assert done["usage"]["model_requests"] == 2
    # 2 x (1000 in * $4 + 200 out * $20 + 5000 cache-read * $0.20) / 1e6
    assert abs(done["usage"]["token_cost_usd"] - 0.018) < 1e-9
    results = [e for e in events.sent if e["type"] == "user.custom_tool_result"]
    assert len(results) == 2 and all(r["is_error"] is False for r in results)


def test_reconnect_answers_pending_tool_once(executor, monkeypatch):
    monkeypatch.setattr("agent.runtime.time.sleep", lambda s: None)
    # Drop the stream right after the run_sql call arrives, before it is answered.
    events = FakeEvents(happy_script, drop_after=4)
    rt = AgentRuntime(client=fake_client(events), ids={"agent_id": "a", "agent_version": 1, "environment_id": "e"})
    out = list(rt.ask("sesn_test", executor, "How did revenue change by year?"))
    assert events.streams_opened == 2
    results = [e for e in events.sent if e["type"] == "user.custom_tool_result"]
    assert len({r["custom_tool_use_id"] for r in results}) == len(results) == 2
    assert out[-1]["stop_reason"] == "end_turn"


def test_budget_reached_is_reported(executor):
    def script(fake):
        yield ev("session.status_idle", stop_reason=NS(type="budget_reached"))

    rt = AgentRuntime(client=fake_client(FakeEvents(script)), ids={"agent_id": "a", "agent_version": 1, "environment_id": "e"})
    out = list(rt.ask("sesn_test", executor, "q"))
    assert any(o["type"] == "error" and "spending limit" in o["text"] for o in out)


def test_missing_final_answer_falls_back_to_low_confidence(executor):
    def script(fake):
        yield ev("agent.message", content=[NS(type="text", text="I could not find that.")])
        yield ev("session.status_idle", stop_reason=NS(type="end_turn"))

    rt = AgentRuntime(client=fake_client(FakeEvents(script)), ids={"agent_id": "a", "agent_version": 1, "environment_id": "e"})
    out = list(rt.ask("sesn_test", executor, "q"))
    ans = next(o for o in out if o["type"] == "answer")["answer"]
    assert ans["confidence"] == "low" and "could not find" in ans["answer"]
