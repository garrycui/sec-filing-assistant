"""The assistant: spawns the MCP server, hands its tools to Claude, runs the loop.

    python -m app.backend.orchestrator analyst-aapl AAPL "What are the biggest risks?"

## Shape

1. Build a `Session` — entitlement is checked here, before any model call.
2. Spawn `app.mcp_server.server` as a stdio child process, with the session's principal
   and tenant in its environment.
3. Discover its tools over MCP and translate them into Bedrock `toolConfig`. The schemas
   are whatever the server advertises; this layer invents nothing and cannot add a tenant
   parameter even if it wanted to.
4. Run the Converse tool loop until the model stops asking for tools.

## Why a hand-written loop

The SDK tool runner was the plan, but it lives on the Anthropic SDK and this account
cannot reach the Mantle endpoint at all — see wiki/decisions/0006-bedrock-client.md. On
boto3 Converse the loop is ours to write. The three things it has to get right:

- **Every tool result goes back in ONE user message.** Splitting them across messages
  quietly teaches the model to stop issuing parallel tool calls.
- **A failed tool still returns a result**, with `status: "error"`. Dropping it leaves
  the conversation with a dangling toolUse the API rejects.
- **The loop is capped.** `MAX_ITERATIONS` is the cost ceiling on a single question,
  which on a fixed credit grant is a real control.
"""

import asyncio
import json
import os
import sys
import time
from dataclasses import dataclass
from pathlib import Path

from botocore.exceptions import ClientError
from mcp import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client

from app.backend import guardrails, memory, provenance, telemetry
from app.backend.bedrock import CHAT_MODEL, MODEL, REGION, chat_client
from app.backend.databricks_llm import DatabricksError
from app.backend.entitlements import NotEntitled, Session

REPO_ROOT = Path(__file__).resolve().parents[2]

# One question must not be able to run away with the credit grant.
MAX_ITERATIONS = 8

SYSTEM = """You answer questions about one company's SEC filings.

Rules:
- Ground every factual claim in a tool result. Cite the bracketed source markers the
  retrieval tool returns, e.g. [1], [3].
- When the answer is a precise figure, use query_financials. Never read a number out of
  narrative text and present it as the reported figure.
- If the tools do not return what is needed, say so. Do not estimate, and do not fall
  back on general knowledge about the company.
- You cover exactly one company. If asked to compare against another, explain that this
  session covers one company only.
"""


def server_params(session: Session) -> StdioServerParameters:
    # The child inherits nothing by default, so pass through only what it needs:
    # AWS config for the KB calls, the warehouse credential, plus the session
    # identity. It does no inference, so it gets no model configuration.
    #
    # The warehouse variables are on this list because the earlier comment here was
    # right about what would break. The child calls load_dotenv() itself, so on a
    # developer machine .env supplied them and this filter looked complete. In
    # Lambda there is no .env: the secret is fetched into the parent's environment
    # by app/api/boot.py and the child saw none of it, so every question answered
    # "the financial warehouse is not configured" while the agent loop itself
    # worked. Deployed, that is the whole product.
    #
    # DATABRICKS_ADMIN_TOKEN is deliberately absent. It is the write credential, the
    # tool process is the part of the system a model's output reaches, and nothing it
    # does needs more than SELECT. Prefixing the filter with "DATABRICKS_" would have
    # swept it in, which is why these are named one by one.
    import os

    WAREHOUSE = (
        "DATABRICKS_HOST",
        "DATABRICKS_TOKEN",
        "DATABRICKS_HTTP_PATH",
        "DATABRICKS_CATALOG",
        "DATABRICKS_SCHEMA",
    )

    passthrough = {
        k: v for k, v in os.environ.items() if k.startswith(("AWS_", "KNOWLEDGE_BASE_"))
    }
    passthrough |= {k: os.environ[k] for k in WAREHOUSE if os.environ.get(k)}

    return StdioServerParameters(
        command=sys.executable,
        args=["-m", "app.mcp_server.server"],
        cwd=str(REPO_ROOT),
        env={
            **passthrough,
            "PYTHONPATH": str(REPO_ROOT),
            # The only channel by which the tool process learns who it serves.
            "AICHAT_PRINCIPAL": session.principal,
            "AICHAT_TENANT_ID": session.tenant_id,
        },
    )


def to_bedrock_tools(mcp_tools) -> dict:
    """Translate MCP tool definitions into a Bedrock toolConfig."""
    return {
        "tools": [
            {
                "toolSpec": {
                    "name": t.name,
                    "description": t.description or t.name,
                    "inputSchema": {"json": t.input_schema or {"type": "object", "properties": {}}},
                }
            }
            for t in mcp_tools
        ],
        "toolChoice": {"auto": {}},
    }


async def run_tool(mcp: ClientSession, name: str, args: dict) -> tuple[str, bool]:
    """Call one MCP tool. Returns (text, is_error) — never raises, so the loop can
    always return a result block for every toolUse the model issued."""
    try:
        result = await mcp.call_tool(name, args)
    except Exception as e:
        return f"{type(e).__name__}: {e}", True

    text = "\n".join(b.text for b in result.content if getattr(b, "type", None) == "text")
    return text or "(no output)", bool(getattr(result, "is_error", False))


@dataclass
class ToolCall:
    """One tool invocation and what came back, kept so a grader can check whether a
    claim in the answer is actually supported by something a tool returned."""

    name: str
    args: dict
    result: str
    failed: bool


@dataclass
class Answer:
    text: str
    calls: list[ToolCall]
    turns: int
    input_tokens: int
    output_tokens: int
    stopped_early: bool = False

    # What the guardrail decided, as plain strings so a run file stays readable.
    # `raw_text` holds what the model actually wrote when the guardrail replaced it:
    # a blocked answer that vanishes without trace cannot be investigated, and
    # investigating blocks is how the thresholds get set.
    raw_text: str = ""
    input_guard: str = ""
    output_guard: str = ""
    blocked: bool = False

    # What the numeric provenance check saw. A signal, recorded on every answer:
    # whether it is safe to block on is a question about its false-positive rate,
    # and the eval harness is what answers that.
    provenance: str = ""

    def evidence(self) -> str:
        """Everything the model was actually shown by its tools, as one block."""
        blocks = [
            f"[{c.name} {json.dumps(c.args)}]" + "\n" + c.result for c in self.calls
        ]
        return "\n\n".join(blocks)


async def ask(
    session: Session,
    question: str,
    verbose: bool = True,
    on_event=None,
    conversation_id: str = "",
) -> Answer:
    """Answer one question, and emit its metrics however it ends.

    The metrics live here rather than beside each `return` because they were
    written that way first and it went wrong twice: a question blocked at the
    input emitted nothing, so the block rate — one of the two things the metrics
    exist to show — was always zero; and a question that died on a Bedrock error
    emitted nothing either, so the expensive failures were the invisible ones.

    One exit point, one emit, in a `finally` so an exception is measured too.
    """
    timer = telemetry.Timer()
    started = time.perf_counter()
    answer: Answer | None = None

    try:
        answer = await _run(session, question, verbose, on_event, conversation_id, timer)
        return answer
    finally:
        telemetry.emit(
            {
                "InputTokens": answer.input_tokens if answer else 0,
                "OutputTokens": answer.output_tokens if answer else 0,
                "ModelTurns": answer.turns if answer else 0,
                "ToolCalls": len(answer.calls) if answer else 0,
                "LatencyMs": (time.perf_counter() - started) * 1000,
                **timer.totals,
            },
            tenant=session.tenant_id,
            blocked=bool(answer.blocked) if answer else True,
        )


async def _run(
    session: Session,
    question: str,
    verbose: bool,
    on_event,
    conversation_id: str,
    timer: "telemetry.Timer",
) -> Answer:
    """Answer one question.

    `conversation_id` makes the turn part of a conversation: earlier turns are
    replayed into the model's context and this exchange is appended afterwards. Omit
    it and the question is answered in isolation, which is what every turn did before
    memory existed.

    `on_event(kind, payload)` is called as the loop progresses — "tool_call",
    "tool_result", "guardrail", "answer". It exists so a UI can show the tool loop
    while it happens instead of staring at a spinner for twenty seconds: the tool
    calls ARE the interesting part. Nothing in the loop depends on it, and it is
    never given anything the caller could not already see in the returned Answer.
    """
    client = chat_client()

    def emit(kind: str, **payload) -> None:
        if on_event:
            on_event(kind, payload)

    def log(msg: str) -> None:
        if verbose:
            print(msg, file=sys.stderr)

    # Screen the question first. An injection caught here costs one guardrail call
    # instead of a tool loop, and nothing reaches the model or the tenant's data.
    # Load before spending anything: a conversation whose stored tenant does not
    # match this session must stop here, not after a model call.
    with telemetry.span("memory.load", "MEMORY", conversation=conversation_id):
        with timer.phase("MemoryMs"):
            prior = memory.load(session, conversation_id)

    with telemetry.span("guardrail.input", "GUARDRAIL") as guard_span:
        with timer.phase("GuardrailMs"):
            incoming = guardrails.check_input(question)
        guard_span.set_outputs({"verdict": str(incoming)})
    log(f"[guardrail in: {incoming}]")
    emit("guardrail", where="input", verdict=str(incoming), blocked=incoming.intervened)
    if incoming.intervened:
        return Answer(
            text=incoming.message or guardrails.BLOCKED_FALLBACK,
            calls=[],
            turns=0,
            input_tokens=0,
            output_tokens=0,
            input_guard=str(incoming),
            blocked=True,
        )

    async with stdio_client(server_params(session)) as (read, write):
        async with ClientSession(read, write) as mcp:
            await mcp.initialize()
            listed = await mcp.list_tools()
            tool_config = to_bedrock_tools(listed.tools)
            log(f"[tools: {', '.join(t.name for t in listed.tools)}]")

            # Prior turns go in ahead of the question. They are replayed as plain
            # text, deliberately: re-sending old toolUse/toolResult blocks would
            # invite the model to treat stale tool output as fresh evidence, and
            # the guardrail already scored those answers once.
            history = memory.as_messages(prior)
            if history:
                log(f"[memory: {len(prior)} prior turn(s)]")
            messages = history + [{"role": "user", "content": [{"text": question}]}]

            # The relevance check scores the answer against the question, and a
            # follow-up question does not contain its own subject: "And 2023?" is
            # about nothing on its own, so a correct answer to it scored 0.02 and was
            # blocked. The check needs the same context the model had. Only the prior
            # user turns go in — replaying prior answers would let the check call an
            # answer relevant because it echoes the last one.
            prior_questions = [
                b["text"]
                for m in history
                if m.get("role") == "user"
                for b in m.get("content", [])
                if "text" in b
            ]
            guard_query = "\n".join([*prior_questions[-2:], question])

            calls: list[ToolCall] = []
            total_in = total_out = 0

            for turn in range(MAX_ITERATIONS):
                try:
                    with telemetry.span("model.converse", "LLM", turn=turn + 1):
                        with timer.phase("ModelMs"):
                            resp = client.converse(
                                modelId=CHAT_MODEL,
                                system=[{"text": SYSTEM}],
                                messages=messages,
                                toolConfig=tool_config,
                                inferenceConfig={"maxTokens": 4000},
                            )
                except DatabricksError as e:
                    return Answer(
                        text=f"[the model backend refused the call: {e}]",
                        calls=calls,
                        turns=turn + 1,
                        input_tokens=total_in,
                        output_tokens=total_out,
                    )
                except ClientError as e:
                    # A stack trace here is noise: the causes are all account
                    # configuration, and the API message already says which.
                    return Answer(
                        text=f"[Bedrock refused the call: {e.response['Error']['Message']}]",
                        calls=calls,
                        turns=turn + 1,
                        input_tokens=total_in,
                        output_tokens=total_out,
                    )

                usage = resp.get("usage", {})
                total_in += usage.get("inputTokens", 0)
                total_out += usage.get("outputTokens", 0)

                out_message = resp["output"]["message"]
                messages.append(out_message)
                stop = resp.get("stopReason")

                if stop != "tool_use":
                    if stop == "max_tokens":
                        log("[truncated at max_tokens]")
                    text = "\n".join(
                        b["text"] for b in out_message["content"] if "text" in b
                    ).strip()
                    log(f"[{turn + 1} turn(s) · tokens in {total_in} · out {total_out}]")

                    answer = Answer(
                        text=text or "[no text in response]",
                        calls=calls,
                        turns=turn + 1,
                        input_tokens=total_in,
                        output_tokens=total_out,
                    )

                    # Score the answer against what the tools actually returned.
                    # This is the layer aimed at the failure this project found:
                    # correct cited figures followed by an unsourced explanation.
                    with telemetry.span("guardrail.output", "GUARDRAIL") as out_span:
                        with timer.phase("GuardrailMs"):
                            outgoing = guardrails.check_output(
                                guard_query, answer.text, answer.evidence()
                            )
                        out_span.set_outputs(
                            {"verdict": str(outgoing), "scores": outgoing.scores}
                        )
                    log(f"[guardrail out: {outgoing}]")
                    emit(
                        "guardrail",
                        where="output",
                        verdict=str(outgoing),
                        blocked=outgoing.intervened,
                        scores=outgoing.scores,
                    )
                    answer.output_guard = str(outgoing)

                    # Arithmetic, not a model: every absolute figure in the answer
                    # against every number the tools returned. This is the half of
                    # grounding that needs no judgement, and the half Bedrock's
                    # GROUNDING filter gets wrong — it compares text, so a figure
                    # whose unit was reworded reads as unsupported.
                    sources = provenance.check(answer.text, answer.evidence())
                    answer.provenance = str(sources)
                    log(f"[provenance: {sources}]")
                    emit(
                        "provenance",
                        verdict=str(sources),
                        ok=sources.ok,
                        blocked=sources.should_block,
                    )

                    if outgoing.intervened:
                        answer.raw_text = answer.text
                        answer.text = outgoing.message or guardrails.BLOCKED_FALLBACK
                        answer.blocked = True
                    elif sources.should_block:
                        # Checked second and only when the guardrail let the answer
                        # through: a blocked answer has already been replaced by a
                        # fixed sentence, and that sentence carries no figures, so
                        # re-checking it would report on the guardrail's own text.
                        answer.raw_text = answer.text
                        answer.text = provenance.BLOCKED_MESSAGE
                        answer.blocked = True

                    # Record what the user was actually shown. Storing the raw text
                    # of a blocked answer would reintroduce it as context on the
                    # next turn — the guardrail would have to catch it twice, and
                    # the second time it would be quoting itself.
                    memory.record(session, conversation_id, question, answer.text)

                    return answer

                # Run every requested tool, then send all results back together.
                results = []
                for block in out_message["content"]:
                    if "toolUse" not in block:
                        continue
                    use = block["toolUse"]
                    log(f"[call {use['name']} {json.dumps(use['input'])}]")
                    emit("tool_call", name=use["name"], args=use["input"])

                    text, failed = await run_tool(mcp, use["name"], use["input"])
                    emit(
                        "tool_result",
                        name=use["name"],
                        failed=failed,
                        chars=len(text),
                        preview=text[:400],
                    )
                    calls.append(
                        ToolCall(
                            name=use["name"], args=use["input"], result=text, failed=failed
                        )
                    )
                    results.append(
                        {
                            "toolResult": {
                                "toolUseId": use["toolUseId"],
                                "content": [{"text": text}],
                                "status": "error" if failed else "success",
                            }
                        }
                    )

                messages.append({"role": "user", "content": results})

            return Answer(
                text=(
                    f"[stopped after {MAX_ITERATIONS} tool turns without a final "
                    "answer — raise MAX_ITERATIONS or narrow the question]"
                ),
                calls=calls,
                turns=MAX_ITERATIONS,
                input_tokens=total_in,
                output_tokens=total_out,
                stopped_early=True,
            )


def main() -> int:
    # Windows consoles default to cp1252, which cannot encode most of what a model
    # writes — an em dash or an emoji in the answer crashes the print, after the
    # question has already been paid for. Replace rather than raise.
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass

    if len(sys.argv) < 4:
        print(__doc__)
        return 2

    principal, tenant_id, question = sys.argv[1], sys.argv[2], " ".join(sys.argv[3:])
    conversation_id = os.environ.get("AICHAT_CONVERSATION", "")

    try:
        session = Session(principal=principal, tenant_id=tenant_id)
    except NotEntitled as e:
        # Never reaches the model, so an unauthorized question costs nothing.
        print(f"denied: {e}", file=sys.stderr)
        return 1

    print(f"[{CHAT_MODEL} · {REGION}]", file=sys.stderr)
    print(f"[{guardrails.describe()}]", file=sys.stderr)
    print(asyncio.run(ask(session, question, conversation_id=conversation_id)).text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
