"""What the system says about itself while it runs.

Before this, a question printed its token counts to stderr and then they were gone.
The deployed Lambda was a black box the moment it answered someone who was not
watching a terminal — no cost per question, no latency breakdown, no way to tell a
slow retrieval from a slow model.

Two mechanisms, because they answer different questions and have very different
costs.

## Metrics: CloudWatch Embedded Metric Format

EMF is a JSON line printed to stdout. CloudWatch Logs parses it and creates metrics
from it — no API call, no SDK, no extra latency, and it works in Lambda for free
because the log line is being written anyway. That is the whole implementation:
`print(json.dumps(...))` in the right shape.

It answers the operational questions. What does a question cost? Is p95 latency
drifting? How often is the guardrail blocking? Those need to be cheap enough to emit
on every request forever, which rules out anything that makes a network call.

## Traces: MLflow, and only when asked

A trace answers "what happened in *this* request" — which tool ran, what it returned,
where the seconds went. It costs a round trip to Databricks per span batch, so it is
off unless `MLFLOW_TRACING=1`.

The span types matter more than they look. Marking retrieval as `RETRIEVER` with its
chunks as `Document`s is what makes MLflow's `RetrievalGroundedness` and
`RetrievalSufficiency` scorers work at all — they read retriever spans out of the
trace and ignore anything passed in beside it. That was a documented gap in the eval
harness: nothing could distinguish "the model ignored good evidence" from "the index
never found it". Tracing is what closes it, which is why tracing is in the same
commit as the scorers that need it.

Everything here degrades to a no-op. Telemetry that can break a request is worse than
no telemetry.
"""

from __future__ import annotations

import json
import os
import sys
import time
from contextlib import contextmanager

NAMESPACE = "SecFilingAssistant"

# EMF is only meaningful where CloudWatch reads stdout. Locally it would just be
# noise in the terminal, so it is on in Lambda and opt-in everywhere else.
EMF_ENABLED = bool(os.environ.get("AWS_LAMBDA_FUNCTION_NAME")) or os.environ.get(
    "EMF_METRICS"
) == "1"

TRACING_ENABLED = os.environ.get("MLFLOW_TRACING") == "1"

_UNITS = {
    "InputTokens": "Count",
    "OutputTokens": "Count",
    "ToolCalls": "Count",
    "ModelTurns": "Count",
    "Blocked": "Count",
    "PriorTurns": "Count",
    "LatencyMs": "Milliseconds",
    "RetrievalMs": "Milliseconds",
    "WarehouseMs": "Milliseconds",
    "GuardrailMs": "Milliseconds",
}


def emit(metrics: dict[str, float], tenant: str = "", blocked: bool = False) -> None:
    """One EMF line. Never raises — a metric must not be able to fail a request."""
    if not EMF_ENABLED or not metrics:
        return
    try:
        payload = {
            "_aws": {
                "Timestamp": int(time.time() * 1000),
                "CloudWatchMetrics": [
                    {
                        "Namespace": NAMESPACE,
                        # Tenant is low cardinality here (three companies) and is
                        # the dimension worth slicing by: one company's questions
                        # are mostly numeric, another's mostly narrative, and the
                        # cost profiles differ.
                        "Dimensions": [["Tenant"], []],
                        # Blocked is declared here, not just carried in the
                        # payload. A field CloudWatch is not told about stays a
                        # log field and never becomes a metric — which made the
                        # block rate unqueryable while looking present.
                        "Metrics": [
                            {"Name": name, "Unit": _UNITS.get(name, "None")}
                            for name in [*metrics, "Blocked"]
                        ],
                    }
                ],
            },
            "Tenant": tenant or "unknown",
            "Blocked": 1 if blocked else 0,
            **{k: round(float(v), 3) for k, v in metrics.items()},
        }
        print(json.dumps(payload), flush=True)
    except Exception as e:  # pragma: no cover - defensive
        print(f"[telemetry] could not emit: {type(e).__name__}: {e}", file=sys.stderr)


class Timer:
    """Accumulates per-phase durations so a slow answer can be attributed."""

    def __init__(self) -> None:
        self.totals: dict[str, float] = {}

    @contextmanager
    def phase(self, name: str):
        started = time.perf_counter()
        try:
            yield
        finally:
            elapsed = (time.perf_counter() - started) * 1000
            self.totals[name] = self.totals.get(name, 0.0) + elapsed


@contextmanager
def span(name: str, span_type: str = "UNKNOWN", **attributes):
    """An MLflow span, or nothing at all.

    Yields an object with `.set_outputs()` / `.set_attribute()` when tracing is on
    and a silent stand-in when it is off, so call sites never branch on it.
    """
    if not TRACING_ENABLED:
        yield _Nothing()
        return

    try:
        import mlflow

        with mlflow.start_span(name=name, span_type=span_type) as active:
            for key, value in attributes.items():
                active.set_attribute(key, value)
            yield active
    except Exception as e:
        # Tracing is diagnostics. If it breaks, the request still has to work.
        print(f"[telemetry] span {name!r} failed: {type(e).__name__}: {e}", file=sys.stderr)
        yield _Nothing()


class _Nothing:
    """Absorbs every call so instrumented code reads the same either way."""

    def set_attribute(self, *a, **k) -> None: ...
    def set_attributes(self, *a, **k) -> None: ...
    def set_inputs(self, *a, **k) -> None: ...
    def set_outputs(self, *a, **k) -> None: ...
    def set_status(self, *a, **k) -> None: ...


def as_documents(text: str, tool_name: str) -> list:
    """Retrieval output as MLflow Documents, one per cited passage.

    The retrieval tool returns passages separated by blank lines and prefixed with
    a bracketed marker. Splitting them back out is what lets a retrieval scorer
    reason about individual chunks instead of one undifferentiated blob — and a
    scorer that sees one blob cannot tell you which passage was irrelevant.
    """
    try:
        from mlflow.entities import Document
    except Exception:  # pragma: no cover - mlflow is optional at runtime
        return []

    chunks = [c.strip() for c in text.split("\n\n") if c.strip()]
    return [
        Document(page_content=chunk, metadata={"tool": tool_name}, id=f"{tool_name}-{i}")
        for i, chunk in enumerate(chunks)
    ]


def configure_tracing(experiment: str) -> bool:
    """Point MLflow at Databricks once per process. Returns whether tracing is live."""
    if not TRACING_ENABLED:
        return False
    try:
        import mlflow

        mlflow.set_tracking_uri("databricks")
        mlflow.set_experiment(experiment)
        return True
    except Exception as e:
        print(f"[telemetry] tracing unavailable: {type(e).__name__}: {e}", file=sys.stderr)
        return False
