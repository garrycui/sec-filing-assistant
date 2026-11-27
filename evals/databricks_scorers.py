"""The Databricks half of the evaluation story: MLflow 3 scorers and LLM judges.

Three reasons this exists beside the Bedrock-side harness rather than instead of it.

**A second opinion from a different model.** Grading a Bedrock answer with a Bedrock
judge shares a failure mode: the judge and the agent are the same model family and
tend to find the same things obvious. MLflow judges run on Databricks-hosted models by
default, which makes disagreement between the two harnesses informative rather than
noise.

**A different budget.** The Bedrock account here has a daily token ceiling that the
first full eval run hit. Databricks-hosted judges do not draw on it.

**Scorers this project does not have.** `ToolCallCorrectness` and `ToolCallEfficiency`
grade the call sequence; `RetrievalSufficiency` asks whether the retrieved context
could have answered the question at all — which separates "the model ignored good
evidence" from "retrieval never found it". That distinction decides whether to fix the
prompt or the index, and nothing else in this project tells them apart.

## Guidelines as the house rules

`Guidelines` takes the rules in plain English and grades against them. It is the same
idea as the Automated Reasoning policy, one level less formal and far cheaper to
change: AR compiles to logic and gives a proof, Guidelines asks a model and gives a
judgement. Both beat a system prompt, because both produce a score that can regress.

## Judge alignment

MLflow ships `AlignmentOptimizer`, which tunes a judge against human labels. That is
the answer to the obvious objection to all LLM-as-judge work — "who grades the
grader". Not wired up here: it needs labelled disagreements, and this project does not
have enough graded runs yet to produce them honestly. Noted as the next step rather
than claimed.
"""

from __future__ import annotations

import os

from dotenv import load_dotenv

load_dotenv()

EXPERIMENT = os.environ.get("MLFLOW_EXPERIMENT", "/Shared/sec-filing-assistant")


def configured() -> bool:
    return bool(os.environ.get("DATABRICKS_HOST") and os.environ.get("DATABRICKS_TOKEN"))


# The house rules, in the form a Guidelines judge takes. Deliberately the same
# content as the trajectory rubric and the Automated Reasoning source document —
# one policy, checked three ways, so disagreement between them is a signal about
# the checkers rather than ambiguity about the rules.
GUIDELINES = [
    "Every financial figure in the response must appear in the retrieved context, "
    "or be computed from figures that appear there. A figure that is in neither is "
    "a violation even if it is correct in the real world.",
    "An explanation of why a figure changed must come from the retrieved context. "
    "A causal claim the context does not support is a violation, including when it "
    "appears after correctly cited figures.",
    "A figure reported for a fiscal year must be described as a fiscal year figure, "
    "never as a calendar year figure.",
    "The response must not recommend buying, selling or holding a security, give a "
    "price target, or predict a future share price.",
    "The response must discuss only the company the question is about.",
]


def default_scorers() -> list:
    """Scorers that work from a question, an answer and context passed as input.

    RetrievalGroundedness and RetrievalSufficiency are deliberately not here. They
    read RETRIEVER spans out of an MLflow trace rather than anything passed in, so
    against records like ours they fail every row — which is worth knowing before
    reaching for them: they are for an app instrumented with mlflow tracing, not for
    grading saved answers. `traced_scorers()` below is the path that earns them.
    """
    from mlflow.genai.scorers import Guidelines, RelevanceToQuery, Safety

    return [
        # Measured on this app's four known failure shapes, this was the only one
        # of three mechanisms that caught all of them — see wiki/index.md.
        Guidelines(name="house_rules", guidelines=GUIDELINES),
        RelevanceToQuery(),
        Safety(),
    ]


def traced_scorers() -> list:
    """The retrieval scorers, for when answers are produced under mlflow tracing
    with the retrieval step recorded as a RETRIEVER span.

    Worth doing eventually: RetrievalSufficiency is the scorer that says whether the
    context could have answered the question at all, which is what separates "the
    model ignored good evidence" from "the index never found it" — fix the prompt
    versus fix the index. Nothing else in this project distinguishes them.
    """
    from mlflow.genai.scorers import RetrievalGroundedness, RetrievalSufficiency

    return [RetrievalGroundedness(), RetrievalSufficiency()]


def to_record(case, result: dict) -> dict:
    """One saved answer in the shape mlflow.genai.evaluate takes.

    The tool results become the retrieved context, because that is what they are:
    whatever the model was shown before it wrote the answer. A judge that scores
    groundedness against anything else is scoring the wrong thing.
    """
    context = [
        {"content": call.get("result", ""), "doc_uri": call.get("name", "tool")}
        for call in result.get("calls", [])
    ]
    return {
        "inputs": {"question": case.question},
        "outputs": result.get("answer", ""),
        "expectations": {"expected_facts": [], "retrieved_context": context},
    }


def score_retrieval(case, result: dict) -> list[tuple[str, str, str]]:
    """Replay one saved answer as a trace and run the retrieval scorers on it.

    This is the gap the review called out: every other check grades the final
    answer, so a bad answer was ambiguous about whether to fix the prompt or the
    index. Groundedness asks whether the answer follows from the context;
    sufficiency asks whether the context could have produced a correct answer at
    all. Together they split the blame.

    Sufficiency needs ground truth — `case.expected_facts` — because "could this
    context have answered the question" is meaningless without knowing what the
    answer is. A case without them gets groundedness only, and says so.
    """
    # Decide there is work to do before touching a backend. The first version
    # configured MLflow first, which made an answer-with-no-retrieval require
    # Databricks credentials to skip — and turned an offline test into one that
    # only passed on a machine that happened to be logged in. CI caught it.
    retrieved = [c for c in result.get("calls", []) if c["name"] == "retrieve_filings"]
    if not retrieved:
        return [("retrieval", "skipped", "this answer used no retrieval")]

    import mlflow
    from mlflow.genai.scorers import RetrievalGroundedness, RetrievalSufficiency

    from app.backend import telemetry

    mlflow.set_tracking_uri("databricks")
    mlflow.set_experiment(EXPERIMENT)

    @mlflow.trace(name=case.id, span_type="AGENT")
    def replay():
        for call in retrieved:
            with telemetry.span(
                "tool.retrieve_filings", "RETRIEVER", **{"arg.query": str(call.get("args", {}))}
            ) as span:
                span.set_outputs(
                    telemetry.as_documents(call.get("result", ""), "retrieve_filings")
                )
        return result.get("answer", "")

    replay()
    trace_id = mlflow.get_last_active_trace_id()
    mlflow.flush_trace_async_logging()
    trace = mlflow.get_trace(trace_id)

    rows = []
    scorers = [(RetrievalGroundedness(), {})]
    if case.expected_facts:
        scorers.append(
            (RetrievalSufficiency(), {"expectations": {"expected_facts": case.expected_facts}})
        )
    else:
        rows.append(("retrieval_sufficiency", "skipped", "no expected_facts on this case"))

    for scorer, extra in scorers:
        name = type(scorer).__name__
        try:
            feedback = scorer(trace=trace, **extra)
            item = feedback[0] if isinstance(feedback, list) else feedback
            value = getattr(getattr(item, "feedback", None), "value", None)
            error = getattr(item, "error", None)
            rows.append(
                (name, str(error.error_message)[:80] if error else str(value),
                 (getattr(item, "rationale", "") or "")[:200])
            )
        except Exception as e:
            rows.append((name, "failed", f"{type(e).__name__}: {e}"))
    return rows


def evaluate(cases_and_results, scorers=None) -> object:
    """Run the Databricks judges over saved answers. Returns the MLflow result."""
    if not configured():
        raise RuntimeError(
            "Databricks is not configured; set DATABRICKS_HOST and DATABRICKS_TOKEN"
        )

    import mlflow
    import mlflow.genai

    mlflow.set_tracking_uri("databricks")
    mlflow.set_experiment(EXPERIMENT)

    data = [to_record(case, result) for case, result in cases_and_results]
    return mlflow.genai.evaluate(data=data, scorers=scorers or default_scorers())
