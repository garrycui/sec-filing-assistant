"""HTTP API for the web client.

    uvicorn app.api.main:app --reload --port 8000

Two endpoints. `GET /api/session` tells the client who it is and which companies it
may ask about; `POST /api/ask` streams an answer as it is produced.

## The principal comes from a header, and that is a stand-in

`X-Principal` is where a verified identity would arrive. In production that is a
Cognito JWT the API validates, and the principal is a claim inside it. Here the client
sends a name, which means anyone can claim to be `admin`.

This is a deliberate, documented shortcut and it is confined to one function —
`principal_of()`. Everything downstream already behaves correctly: the entitlement
check runs server-side on every request, the tenant never reaches a tool schema, and
`facts` is still a CTE bound to the session's tenant. Swapping the header for a
validated JWT changes this one function and nothing else.

What the API must never do is trust the client's *tenant* choice. It does not: the
tenant arrives in the request body, and `Session(...)` re-authorizes the pairing
before any work happens. A client asking for a company it is not entitled to gets a
403 and costs nothing.

## Why streaming

A question takes several seconds and two or three tool calls. Sending only the final
answer wastes the most interesting thing this system does — watching the model choose
`retrieve_filings`, get a correctable error, and retry. The SSE stream carries each
tool call, each guardrail verdict, and then the answer.
"""

from __future__ import annotations

import asyncio
import json
import queue
import threading

from fastapi import FastAPI, Header, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from app.backend import guardrails, memory
from app.backend.bedrock import MODEL, REGION
from app.backend.entitlements import NotEntitled, Session, allowed_tenants
from app.backend.orchestrator import ask

app = FastAPI(title="SEC Filing Assistant")

# The dev server runs on another port. Narrow rather than "*": a wildcard here
# would let any page in the browser call this API with the user's headers.
app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://localhost:5173", "http://127.0.0.1:5173"],
    allow_methods=["GET", "POST"],
    allow_headers=["*"],
)

COMPANY_NAMES = {
    "AAPL": "Apple Inc.",
    "MSFT": "Microsoft Corporation",
    "NVDA": "NVIDIA Corporation",
}


def principal_of(header: str | None) -> str:
    """The one place the demo differs from a real deployment. See the module docstring."""
    principal = (header or "").strip()
    if not principal:
        raise HTTPException(status_code=401, detail="X-Principal header is required")
    return principal


class AskRequest(BaseModel):
    tenant: str = Field(min_length=1, max_length=10)
    question: str = Field(min_length=1, max_length=2000)
    # Opaque to the client and scoped by the server: memory is addressed by
    # principal and tenant, so a guessed id reaches a namespace the caller is
    # already entitled to and nothing else. The pattern keeps it to the character
    # class AgentCore accepts in an id.
    conversation_id: str = Field(default="", max_length=64, pattern=r"^[A-Za-z0-9_-]*$")


@app.get("/api/session")
def session(x_principal: str | None = Header(default=None)) -> dict:
    principal = principal_of(x_principal)
    tenants = sorted(allowed_tenants(principal))

    if not tenants:
        # An unknown principal is told it has no access, not which names exist.
        raise HTTPException(status_code=403, detail="this principal has no entitlements")

    return {
        "principal": principal,
        "tenants": [{"ticker": t, "name": COMPANY_NAMES.get(t, t)} for t in tenants],
        "model": MODEL,
        "region": REGION,
        "guardrail": guardrails.describe(),
        "memory": "on" if memory.configured() else "off",
    }


def sse(event: str, data: dict) -> str:
    return f"event: {event}\ndata: {json.dumps(data)}\n\n"


@app.post("/api/ask")
def ask_endpoint(body: AskRequest, x_principal: str | None = Header(default=None)):
    principal = principal_of(x_principal)

    # Authorize before streaming starts, so an unentitled request is a clean 403
    # rather than an error event inside a 200 response.
    try:
        user_session = Session(principal=principal, tenant_id=body.tenant)
    except NotEntitled as e:
        raise HTTPException(status_code=403, detail=str(e)) from e

    def generate():
        # The orchestrator is async and its event callback is synchronous, so the
        # run happens on its own thread and events cross on a queue. Simpler than
        # threading an async generator through the tool loop, and the loop stays
        # unaware that a web client exists.
        events: queue.Queue = queue.Queue()

        def on_event(kind: str, payload: dict) -> None:
            events.put((kind, payload))

        result: dict = {}

        def run() -> None:
            try:
                answer = asyncio.run(
                    ask(
                        user_session,
                        body.question,
                        verbose=False,
                        on_event=on_event,
                        conversation_id=body.conversation_id,
                    )
                )
                result["answer"] = answer
            except Exception as e:  # surfaced to the client as an error event
                result["error"] = f"{type(e).__name__}: {e}"
            finally:
                events.put(("__done__", {}))

        worker = threading.Thread(target=run, daemon=True)
        worker.start()

        while True:
            kind, payload = events.get()
            if kind == "__done__":
                break
            yield sse(kind, payload)

        worker.join()

        if "error" in result:
            yield sse("error", {"message": result["error"]})
            return

        answer = result["answer"]
        yield sse(
            "answer",
            {
                "text": answer.text,
                "blocked": answer.blocked,
                "turns": answer.turns,
                "input_tokens": answer.input_tokens,
                "output_tokens": answer.output_tokens,
                "output_guard": answer.output_guard,
                "conversation_id": body.conversation_id,
            },
        )

    return StreamingResponse(
        generate(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.get("/api/health")
def health() -> dict:
    return {"ok": True, "model": MODEL, "region": REGION}
