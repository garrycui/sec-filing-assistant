"""Conversation memory, on AgentCore Memory.

Without this the assistant answers one question at a time and "what about the year
before?" means nothing. That is the largest gap between this project and what the word
*agent* implies: an agent that cannot remember what it just said is a search box with
a model attached.

## Why AgentCore Memory rather than a DynamoDB table

A table would work and would be cheaper to reason about. Two things decided it:

- **The namespacing is the security model.** Events are addressed by `actorId` and
  `sessionId`. Binding the tenant into the actor id makes cross-tenant memory access
  not a bug to avoid but an address that does not exist — the same argument as
  `tenant_id` being absent from every tool schema, applied to state.
- **Extraction is the part worth not writing.** Summarising a long conversation into
  durable facts is a real piece of engineering, and the managed strategies do it
  behind one config block. Not enabled yet (see below), but the shape is here.

## The isolation property, extended to memory

    actorId = "<principal>/<tenant>"

A conversation started by `analyst-megacap` about AAPL writes under
`analyst-megacap/AAPL`. The same person asking about MSFT writes under a different
actor, and a different principal cannot reach either. There is no code path that
reads one actor's events while serving another, because the actor id is derived from
the authenticated session and never from input.

Every event also carries the tenant in its metadata, and `load` refuses a conversation
whose stored tenant does not match the session. That check should be unreachable — it
exists because "should be unreachable" is exactly where breaches live, and the same
defensive check in `retrieve.py` is what proved the retrieval filter was really
applied.

## Extraction is deliberately off

Events are written with `extractionMode="SKIP"`. The strategies (summary, semantic,
user preference) run models over stored events, which costs tokens on an account with
a daily ceiling this project has already hit — and more to the point, nothing here has
exercised them, so turning them on would mean shipping a feature nobody has watched
work. The namespace design that extraction would need is in `provision.py`; enabling
it is one config block and one honest test run.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from datetime import datetime, timezone

import boto3
from dotenv import load_dotenv

from app.backend.bedrock import REGION
from app.backend.entitlements import Session

load_dotenv()

MEMORY_ID = os.environ.get("AGENTCORE_MEMORY_ID", "")

# How much of the conversation to replay into a new turn. The tool loop already has
# a per-question cost ceiling; an unbounded history would quietly defeat it, since
# every earlier turn is re-sent as input tokens on every later one.
MAX_TURNS = 12


class TenantMismatch(Exception):
    """A stored event belongs to a different tenant than the session reading it."""


@dataclass(frozen=True)
class Turn:
    role: str  # "user" or "assistant"
    text: str


def configured() -> bool:
    return bool(MEMORY_ID)


def actor_id(session: Session) -> str:
    """The address memory is written under. Derived, never supplied.

    A slash, not a '#': actorId is validated against
    [a-zA-Z0-9][a-zA-Z0-9-_/]*(?::[a-zA-Z0-9-_/]+)* and '#' is rejected.
    """
    return f"{session.principal}/{session.tenant_id}"


def _client():
    return boto3.client("bedrock-agentcore", region_name=REGION)


def load(session: Session, conversation_id: str, client=None) -> list[Turn]:
    """Earlier turns of this conversation, oldest first.

    A conversation that does not exist is an empty history, not an error: the first
    turn of a new conversation is the normal case.
    """
    if not configured() or not conversation_id:
        return []

    client = client or _client()
    try:
        response = client.list_events(
            memoryId=MEMORY_ID,
            actorId=actor_id(session),
            sessionId=conversation_id,
            includePayloads=True,
            maxResults=MAX_TURNS * 2,
        )
    except client.exceptions.ResourceNotFoundException:
        return []

    # Collected per event, because ListEvents returns events newest-first while the
    # payload inside one event is already in order. Reversing the flattened list
    # would put the assistant's reply before the question it answered.
    per_event: list[list[Turn]] = []
    for event in response.get("events", []):
        stored = ((event.get("metadata") or {}).get("tenant") or {}).get("stringValue")
        if stored and stored != session.tenant_id:
            # Unreachable by construction — the actor id already scopes the read.
            # Kept because the same check in retrieve.py is what turned the
            # isolation claim from an argument into a verified property.
            raise TenantMismatch(
                f"conversation {conversation_id} holds {stored} data, "
                f"session is {session.tenant_id}"
            )
        exchange: list[Turn] = []
        for item in event.get("payload", []):
            conversational = item.get("conversational")
            if not conversational:
                continue
            role = conversational.get("role", "OTHER")
            text = (conversational.get("content") or {}).get("text", "")
            if role in ("USER", "ASSISTANT") and text:
                exchange.append(Turn(role=role.lower(), text=text))
        if exchange:
            per_event.append(exchange)

    per_event.reverse()
    turns = [turn for exchange in per_event for turn in exchange]
    return turns[-MAX_TURNS:]


def record(session: Session, conversation_id: str, question: str, answer: str, client=None) -> None:
    """Append one exchange. Failures are logged, never raised.

    A memory write that fails must not lose an answer the user already paid for.
    """
    if not configured() or not conversation_id:
        return

    client = client or _client()
    try:
        client.create_event(
            memoryId=MEMORY_ID,
            actorId=actor_id(session),
            sessionId=conversation_id,
            eventTimestamp=datetime.now(timezone.utc),
            # Metadata values are typed, not bare strings.
            metadata={
                "tenant": {"stringValue": session.tenant_id},
                "principal": {"stringValue": session.principal},
            },
            # No extraction: see the module docstring. This keeps the write free of
            # model cost and keeps the event an exact record rather than a summary.
            extractionMode="SKIP",
            payload=[
                {"conversational": {"role": "USER", "content": {"text": question}}},
                {"conversational": {"role": "ASSISTANT", "content": {"text": answer}}},
            ],
        )
    except Exception as e:
        print(f"[memory] could not record turn: {type(e).__name__}: {e}")


def as_messages(turns: list[Turn]) -> list[dict]:
    """Prior turns in the shape Converse takes."""
    return [
        {"role": t.role, "content": [{"text": t.text}]}
        for t in turns
        if t.text.strip()
    ]
