"""Tests for conversation memory.

Offline — a stub stands in for AgentCore. What these pin is the address memory is
written under and the behaviour when something stored does not belong to the session
reading it, which is where a memory layer leaks if it is going to.
"""

import pytest

from app.backend import memory
from app.backend.entitlements import Session

AAPL = Session(principal="analyst-megacap", tenant_id="AAPL")
MSFT = Session(principal="analyst-megacap", tenant_id="MSFT")


class Stub:
    """Records writes and serves reads back, keyed the way AgentCore keys them."""

    class exceptions:
        class ResourceNotFoundException(Exception):
            pass

    def __init__(self, events=None):
        self.events = events or {}
        self.written = []

    def create_event(self, **kwargs):
        self.written.append(kwargs)

    def list_events(self, **kwargs):
        key = (kwargs["actorId"], kwargs["sessionId"])
        return {"events": list(reversed(self.events.get(key, [])))}


def event(user: str, assistant: str, tenant: str = "AAPL"):
    return {
        "metadata": {"tenant": {"stringValue": tenant}},
        "payload": [
            {"conversational": {"role": "USER", "content": {"text": user}}},
            {"conversational": {"role": "ASSISTANT", "content": {"text": assistant}}},
        ],
    }


@pytest.fixture(autouse=True)
def enabled(monkeypatch):
    monkeypatch.setattr(memory, "MEMORY_ID", "mem-test")


# ------------------------------------------------------------- the address


def test_the_actor_id_binds_principal_and_tenant():
    """Cross-tenant memory access is not a check that must pass, it is an address
    that does not exist."""
    assert memory.actor_id(AAPL) == "analyst-megacap/AAPL"
    assert memory.actor_id(MSFT) == "analyst-megacap/MSFT"
    assert memory.actor_id(AAPL) != memory.actor_id(MSFT)


def test_the_actor_id_matches_the_character_class_agentcore_accepts():
    import re

    pattern = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9\-_/]*$")

    assert pattern.match(memory.actor_id(AAPL))


def test_one_tenants_conversation_is_invisible_to_another_under_the_same_id():
    """The same conversation id, two tenants, no overlap — because the id is only
    half of the address."""
    stub = Stub({("analyst-megacap/AAPL", "c1"): [event("q", "a")]})

    assert len(memory.load(AAPL, "c1", client=stub)) == 2
    assert memory.load(MSFT, "c1", client=stub) == []


# ------------------------------------------------------------- reading back


def test_turns_come_back_oldest_first_with_the_question_before_its_answer():
    stub = Stub({("analyst-megacap/AAPL", "c1"): [event("first?", "1st"), event("second?", "2nd")]})

    turns = memory.load(AAPL, "c1", client=stub)

    assert [(t.role, t.text) for t in turns] == [
        ("user", "first?"),
        ("assistant", "1st"),
        ("user", "second?"),
        ("assistant", "2nd"),
    ]


def test_history_is_capped_so_it_cannot_outgrow_the_cost_ceiling():
    many = [event(f"q{i}", f"a{i}") for i in range(40)]
    stub = Stub({("analyst-megacap/AAPL", "c1"): many})

    turns = memory.load(AAPL, "c1", client=stub)

    assert len(turns) == memory.MAX_TURNS
    # The cap keeps the most recent turns, not the oldest.
    assert turns[-1].text == "a39"


def test_an_unknown_conversation_is_empty_not_an_error():
    assert memory.load(AAPL, "never-seen", client=Stub()) == []


def test_memory_off_means_every_question_stands_alone(monkeypatch):
    monkeypatch.setattr(memory, "MEMORY_ID", "")

    assert memory.load(AAPL, "c1") == []


# ----------------------------------------------------------- poisoned state


def test_a_stored_turn_from_another_tenant_raises_rather_than_being_replayed():
    """Should be unreachable: the actor id already scopes the read. It is checked
    because this is exactly where a breach would be silent — replayed into the
    model's context as if the session had said it."""
    stub = Stub({("analyst-megacap/AAPL", "c1"): [event("q", "a", tenant="MSFT")]})

    with pytest.raises(memory.TenantMismatch):
        memory.load(AAPL, "c1", client=stub)


# ------------------------------------------------------------- writing


def test_a_recorded_turn_carries_the_tenant_and_lands_under_the_right_actor():
    stub = Stub()

    memory.record(AAPL, "c1", "question", "answer", client=stub)

    written = stub.written[0]
    assert written["actorId"] == "analyst-megacap/AAPL"
    assert written["sessionId"] == "c1"
    assert written["metadata"]["tenant"]["stringValue"] == "AAPL"
    assert [p["conversational"]["role"] for p in written["payload"]] == ["USER", "ASSISTANT"]


def test_extraction_is_skipped_so_a_turn_costs_no_model_tokens():
    stub = Stub()

    memory.record(AAPL, "c1", "q", "a", client=stub)

    assert stub.written[0]["extractionMode"] == "SKIP"


def test_a_failed_write_does_not_lose_the_answer():
    """The user already paid for that answer. Memory is best-effort."""

    class Broken(Stub):
        def create_event(self, **kwargs):
            raise RuntimeError("throttled")

    memory.record(AAPL, "c1", "q", "a", client=Broken())  # must not raise


def test_nothing_is_written_without_a_conversation_id():
    stub = Stub()

    memory.record(AAPL, "", "q", "a", client=stub)

    assert stub.written == []
