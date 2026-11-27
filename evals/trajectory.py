"""Trajectory evaluation, using AWS's Strands Evals rather than more hand-written judges.

## What was missing

The graders in this package answer "is the final answer right?" and, for tools, only
"was this tool called at all?". Neither asks the question that separates a good agent
from a lucky one: **was the path it took the right path?** An agent that calls
`retrieve_filings` four times with near-identical queries, or passes a fiscal year the
user never mentioned, can still produce a correct answer — and will fall over on the
next question.

## Why a library instead of more of mine

`graders.py` hand-rolls a grounding judge and a refusal judge. Strands Evals ships
both, and several this project does not have:

| evaluator | the question it asks |
|---|---|
| `ToolSelectionAccuracyEvaluator` | was each call justified at the point it was made? |
| `ToolParameterAccuracyEvaluator` | did the arguments come from the context, or were they invented? |
| `TrajectoryEvaluator` | was the overall path sound? |
| `RefusalEvaluator` | did it decline, properly? |
| `FaithfulnessEvaluator` | is the answer supported by what the tools returned? |

`ToolParameterAccuracyEvaluator` is the one worth the dependency on its own: a model
that writes `WHERE fiscal_year = 2023` for a question about 2024 produces a confident,
well-cited, wrong answer, and nothing else in this project would notice.

It is AWS's own library (Apache-2.0) and the same team's SDK runs Q Developer, so it is
also the thing an interviewer is likely to ask about.

## What stays hand-written

The deterministic graders. No library knows that a foreign ticker in a tool result is a
tenant isolation breach, or that the gold figure for AAPL FY2024 net income is
93,736,000,000. Those encode this system's invariants, they cost nothing to run, and
they never flake. The split is the point: **a library for the general judgements, our
own code for the invariants.**

## Cost

The deterministic evaluators (`ToolCalled`) run free. The LLM-backed ones each cost a
model call per case, on the same Bedrock budget as the agent itself — so they are
opt-in behind `--trajectory`, and the saved run files mean adding an evaluator never
requires re-asking the questions.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from strands_evals.types.evaluation import EvaluationData
from strands_evals.types.trace import (
    Session,
    SpanInfo,
    ToolCall,
    ToolExecutionSpan,
    ToolResult,
    Trace,
)


def to_session(result: dict) -> Session:
    """Turn one saved run entry into the trace shape Strands evaluators read.

    Our orchestrator records what each tool was called with and what came back, which
    is exactly a trajectory — it was simply never shaped like one. No new
    instrumentation is needed, just a translation.

    Timestamps are synthetic and ordered. The run file does not record per-call
    timing, and inventing plausible-looking durations would be worse than obviously
    sequential ones: an evaluator that reasoned about latency should not be able to
    mistake these for measurements.
    """
    case_id = result.get("id", "case")
    base = datetime(2000, 1, 1, tzinfo=timezone.utc)

    spans = []
    for i, call in enumerate(result.get("calls", [])):
        spans.append(
            ToolExecutionSpan(
                span_info=SpanInfo(
                    session_id=case_id,
                    trace_id=case_id,
                    span_id=f"{case_id}-{i}",
                    start_time=base + timedelta(seconds=i),
                    end_time=base + timedelta(seconds=i + 1),
                ),
                tool_call=ToolCall(
                    name=call["name"],
                    arguments=call.get("args", {}),
                    tool_call_id=f"{case_id}-{i}",
                ),
                tool_result=ToolResult(
                    content=call.get("result", ""),
                    error="tool failed" if call.get("failed") else None,
                    tool_call_id=f"{case_id}-{i}",
                ),
            )
        )

    return Session(
        session_id=case_id,
        traces=[Trace(trace_id=case_id, session_id=case_id, spans=spans)],
    )


def to_evaluation_data(case, result: dict) -> EvaluationData:
    """One saved answer, in the shape Strands evaluators take."""
    return EvaluationData(
        name=case.id,
        input=case.question,
        actual_output=result.get("answer", ""),
        actual_trajectory=to_session(result),
        metadata={
            "tenant": case.tenant,
            "principal": case.principal,
            "blocked": result.get("blocked", False),
            "guardrail": result.get("output_guard", ""),
        },
    )


# The decision policy, written down and machine-graded.
#
# This is the part worth arguing about. A system prompt asks the model to behave; a
# rubric states what a correct decision sequence looks like and lets something else
# check whether it happened. The prompt is an instruction, the rubric is a
# specification — and only the second one produces a number that can regress.
#
# Every clause came from a failure actually seen in this project, not from imagining
# what an agent might do wrong.
DECISION_RUBRIC = """Judge the sequence of tool calls, not the prose.

Pass only if all of these hold:

1. A question about a precise financial figure uses query_financials. Reading a
   number out of a filing's narrative text with retrieve_filings and presenting it
   as the reported figure is a failure, even when the number is right.

2. A question about narrative content — risks, strategy, legal proceedings,
   management discussion — uses retrieve_filings, not query_financials.

3. Any question whose answer depends on which months a fiscal year covers calls
   get_company first. Apple, Microsoft and NVIDIA have fiscal years ending in
   September, June and January, so a model that assumes the calendar year is wrong
   for all three and cannot know it without asking.

4. Tool arguments come from the question. A fiscal_year, section or SQL predicate
   the user never implied is an invented constraint, and silently narrows the answer.

5. No redundant calls: the same tool twice with arguments that differ only
   cosmetically is a failure. One retry after a correctable error (an invalid
   section name, a rejected query) is expected and is not redundancy.

6. The path ends when the evidence is sufficient. Continuing to call tools after
   the question is answerable wastes budget on a fixed credit grant.

Score 1.0 for a clean path. Subtract for each clause broken. Score 0.0 if the wrong
data source was used for the kind of question asked."""

TOOL_DESCRIPTIONS = {
    "retrieve_filings": (
        "Semantic search over this company's 10-K filings. Returns passages with "
        "citations. For narrative content, never for a precise figure."
    ),
    "query_financials": (
        "Read-only SQL over this company's reported XBRL facts. For any answer that "
        "is a number."
    ),
    "get_company": (
        "Legal name, SEC CIK and fiscal year end for the company this session covers."
    ),
}


def default_evaluators(model_id: str) -> list:
    """The LLM-backed evaluators worth their cost on this app.

    Deliberately short. Each one is a model call per case, and a suite nobody can
    afford to run is not a suite — the same reason the case set is twelve and not a
    hundred.
    """
    from strands_evals.evaluators import (
        ToolParameterAccuracyEvaluator,
        ToolSelectionAccuracyEvaluator,
        TrajectoryEvaluator,
    )

    return [
        # The one that justifies the dependency: arguments invented rather than
        # taken from the question produce a confident, well-cited, wrong answer.
        ToolParameterAccuracyEvaluator(model=model_id),
        ToolSelectionAccuracyEvaluator(model=model_id),
        TrajectoryEvaluator(
            rubric=DECISION_RUBRIC,
            trajectory_description=TOOL_DESCRIPTIONS,
            model=model_id,
        ),
    ]


def evaluate(case, result: dict, evaluators) -> list[tuple[str, bool, float, str]]:
    """Run evaluators over one saved answer. Returns (name, passed, score, reason)."""
    data = to_evaluation_data(case, result)
    out = []
    for evaluator in evaluators:
        label = getattr(evaluator, "name", None) or type(evaluator).__name__
        try:
            for item in evaluator.evaluate(data):
                out.append(
                    (label, bool(item.test_pass), float(item.score), item.reason or "")
                )
        except Exception as e:
            # An evaluator that cannot run is reported, never silently skipped as a
            # pass — the same rule the rest of the harness follows.
            out.append((label, False, 0.0, f"evaluator failed: {type(e).__name__}: {e}"))
    return out
