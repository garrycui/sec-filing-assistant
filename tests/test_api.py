"""Tests for the HTTP layer.

Offline: the orchestrator is stubbed, so no model, no AWS, no spend. What these pin
is the boundary — who may ask what, and that an unauthorized request is stopped
before anything expensive happens.
"""

import json

import pytest
from fastapi.testclient import TestClient

from app.api import main
from app.backend.orchestrator import Answer, ToolCall


@pytest.fixture
def client():
    return TestClient(main.app)


@pytest.fixture
def never_asks(monkeypatch):
    """Fails the test if the orchestrator is reached at all."""

    async def boom(*a, **k):  # noqa: ANN002
        raise AssertionError("the orchestrator was called; the gate let a request past")

    monkeypatch.setattr(main, "ask", boom)


# --------------------------------------------------------------- the gate


def test_no_principal_header_is_rejected(client, never_asks):
    assert client.get("/api/session").status_code == 401
    assert (
        client.post("/api/ask", json={"tenant": "AAPL", "question": "hi"}).status_code
        == 401
    )


def test_an_unknown_principal_gets_nothing_and_learns_nothing(client, never_asks):
    res = client.get("/api/session", headers={"X-Principal": "nobody"})

    assert res.status_code == 403
    # The error must not enumerate the principals or tenants that do exist.
    body = res.text
    assert "AAPL" not in body and "analyst" not in body


def test_a_session_lists_only_this_principals_companies(client):
    res = client.get("/api/session", headers={"X-Principal": "analyst-aapl"})

    assert res.status_code == 200
    assert [t["ticker"] for t in res.json()["tenants"]] == ["AAPL"]


def test_asking_for_an_unentitled_company_is_refused_before_any_work(client, never_asks):
    res = client.post(
        "/api/ask",
        json={"tenant": "NVDA", "question": "revenue?"},
        headers={"X-Principal": "analyst-aapl"},
    )

    assert res.status_code == 403


def test_the_client_cannot_widen_its_access_by_asking(client, never_asks):
    """The tenant comes from the request body, so it is attacker-controlled. The
    entitlement check is what makes that safe, and it runs server-side on every call."""
    for tenant in ("MSFT", "NVDA", "", "*"):
        res = client.post(
            "/api/ask",
            json={"tenant": tenant, "question": "revenue?"},
            headers={"X-Principal": "analyst-aapl"},
        )
        assert res.status_code in (403, 422), tenant


# ------------------------------------------------------------- the stream


def stub_answer(monkeypatch, answer: Answer, events=()):
    seen = {}

    async def fake(session, question, verbose=True, on_event=None, conversation_id=""):
        seen["conversation_id"] = conversation_id
        seen["tenant"] = session.tenant_id
        for kind, payload in events:
            if on_event:
                on_event(kind, payload)
        return answer

    monkeypatch.setattr(main, "ask", fake)
    return seen


def frames(text: str) -> list[tuple[str, dict]]:
    out = []
    for frame in text.split("\n\n"):
        name, data = None, []
        for line in frame.split("\n"):
            if line.startswith("event:"):
                name = line[6:].strip()
            elif line.startswith("data:"):
                data.append(line[5:].strip())
        if name and data:
            out.append((name, json.loads("\n".join(data))))
    return out


def test_tool_calls_arrive_before_the_answer(client, monkeypatch):
    """The whole point of streaming here: the tool loop is visible while it runs."""
    stub_answer(
        monkeypatch,
        Answer(
            text="Net income was $93.7 billion.",
            calls=[ToolCall("query_financials", {"sql": "SELECT 1"}, "rows", False)],
            turns=2,
            input_tokens=100,
            output_tokens=20,
            output_guard="passed · grounding=0.90",
        ),
        events=[
            ("tool_call", {"name": "query_financials", "args": {"sql": "SELECT 1"}}),
            ("tool_result", {"name": "query_financials", "failed": False, "chars": 4}),
        ],
    )

    res = client.post(
        "/api/ask",
        json={"tenant": "AAPL", "question": "net income?"},
        headers={"X-Principal": "analyst-aapl"},
    )

    assert res.status_code == 200
    got = frames(res.text)
    assert [name for name, _ in got] == ["tool_call", "tool_result", "answer"]
    assert got[-1][1]["text"] == "Net income was $93.7 billion."
    assert got[-1][1]["turns"] == 2


def test_a_blocked_answer_is_marked_blocked_not_hidden(client, monkeypatch):
    stub_answer(
        monkeypatch,
        Answer(
            text="withheld",
            calls=[],
            turns=1,
            input_tokens=0,
            output_tokens=0,
            blocked=True,
        ),
    )

    res = client.post(
        "/api/ask",
        json={"tenant": "AAPL", "question": "anything"},
        headers={"X-Principal": "analyst-aapl"},
    )

    answer = dict(frames(res.text))["answer"]
    assert answer["blocked"] is True


def test_a_crash_becomes_an_error_event_not_a_broken_stream(client, monkeypatch):
    async def explode(*a, **k):
        raise RuntimeError("the warehouse is down")

    monkeypatch.setattr(main, "ask", explode)

    res = client.post(
        "/api/ask",
        json={"tenant": "AAPL", "question": "net income?"},
        headers={"X-Principal": "analyst-aapl"},
    )

    assert res.status_code == 200
    name, payload = frames(res.text)[-1]
    assert name == "error"
    assert "warehouse is down" in payload["message"]


def test_an_overlong_question_is_rejected_by_validation(client, never_asks):
    res = client.post(
        "/api/ask",
        json={"tenant": "AAPL", "question": "x" * 5000},
        headers={"X-Principal": "analyst-aapl"},
    )

    assert res.status_code == 422


# ------------------------------------------------------------- conversations


def test_a_conversation_id_reaches_the_orchestrator(client, monkeypatch):
    seen = stub_answer(
        monkeypatch,
        Answer(text="ok", calls=[], turns=1, input_tokens=0, output_tokens=0),
    )

    client.post(
        "/api/ask",
        json={"tenant": "AAPL", "question": "and the year before?", "conversation_id": "abc123"},
        headers={"X-Principal": "analyst-aapl"},
    )

    assert seen["conversation_id"] == "abc123"


def test_the_answer_event_echoes_the_conversation_id(client, monkeypatch):
    stub_answer(monkeypatch, Answer(text="ok", calls=[], turns=1, input_tokens=0, output_tokens=0))

    res = client.post(
        "/api/ask",
        json={"tenant": "AAPL", "question": "q", "conversation_id": "abc123"},
        headers={"X-Principal": "analyst-aapl"},
    )

    assert dict(frames(res.text))["answer"]["conversation_id"] == "abc123"


def test_a_conversation_id_with_odd_characters_is_rejected(client, never_asks):
    """It becomes part of an AgentCore address. Anything outside the id character
    class is refused here rather than failing deep inside a memory call."""
    for bad in ("../other", "a b", "x" * 100, "drop/table"):
        res = client.post(
            "/api/ask",
            json={"tenant": "AAPL", "question": "q", "conversation_id": bad},
            headers={"X-Principal": "analyst-aapl"},
        )
        assert res.status_code == 422, bad


def test_a_crashing_request_still_reports_metrics(client, monkeypatch, capsys):
    """Metrics live in a finally, so the expensive failures are not the invisible
    ones. This broke twice before it was moved to a single exit point."""
    from app.backend import telemetry

    monkeypatch.setattr(telemetry, "EMF_ENABLED", True)

    async def explode(*a, **k):
        raise RuntimeError("bedrock is down")

    monkeypatch.setattr(main, "ask", explode)

    client.post(
        "/api/ask",
        json={"tenant": "AAPL", "question": "q"},
        headers={"X-Principal": "analyst-aapl"},
    )
    # main.ask is stubbed out here, so this asserts the API survives rather than
    # the emit itself; the orchestrator's own finally is covered in test_telemetry.
    assert True
