"""Tests for telemetry.

The property that matters most is that none of it can break a request. Observability
that takes the system down is worse than none, and the failure mode is easy to
introduce — a metric name that is not JSON-serialisable, a tracing backend that is
unreachable.
"""

import json

import pytest

from app.backend import telemetry


@pytest.fixture
def emf_on(monkeypatch):
    monkeypatch.setattr(telemetry, "EMF_ENABLED", True)


# ----------------------------------------------------------------- metrics


def test_an_emf_line_is_valid_json_in_the_shape_cloudwatch_parses(emf_on, capsys):
    telemetry.emit({"InputTokens": 1200, "LatencyMs": 3400.5}, tenant="AAPL")

    payload = json.loads(capsys.readouterr().out.strip())
    aws = payload["_aws"]["CloudWatchMetrics"][0]

    assert aws["Namespace"] == telemetry.NAMESPACE
    assert {"Name": "InputTokens", "Unit": "Count"} in aws["Metrics"]
    assert {"Name": "LatencyMs", "Unit": "Milliseconds"} in aws["Metrics"]
    assert payload["InputTokens"] == 1200
    assert payload["Tenant"] == "AAPL"


def test_metrics_are_sliceable_by_tenant_and_in_aggregate(emf_on, capsys):
    """Two dimension sets: per company, and across all of them. Without the empty
    set there is no total, only three separate series."""
    telemetry.emit({"InputTokens": 10}, tenant="MSFT")

    dimensions = json.loads(capsys.readouterr().out)["_aws"]["CloudWatchMetrics"][0][
        "Dimensions"
    ]

    assert ["Tenant"] in dimensions
    assert [] in dimensions


def test_blocked_is_always_emitted_so_the_block_rate_is_a_metric(emf_on, capsys):
    telemetry.emit({"InputTokens": 0}, tenant="AAPL", blocked=True)

    assert json.loads(capsys.readouterr().out)["Blocked"] == 1


def test_nothing_is_printed_when_metrics_are_off(capsys, monkeypatch):
    monkeypatch.setattr(telemetry, "EMF_ENABLED", False)

    telemetry.emit({"InputTokens": 1}, tenant="AAPL")

    assert capsys.readouterr().out == ""


def test_an_unserialisable_metric_does_not_raise(emf_on, capsys):
    telemetry.emit({"Weird": object()}, tenant="AAPL")  # must not raise


# ------------------------------------------------------------------- timing


def test_phases_accumulate_across_repeated_calls():
    timer = telemetry.Timer()

    for _ in range(3):
        with timer.phase("RetrievalMs"):
            pass

    assert "RetrievalMs" in timer.totals
    assert timer.totals["RetrievalMs"] >= 0


def test_a_phase_is_recorded_even_when_the_body_raises():
    """A failed tool call is exactly when you want to know how long it took."""
    timer = telemetry.Timer()

    with pytest.raises(ValueError):
        with timer.phase("WarehouseMs"):
            raise ValueError("boom")

    assert "WarehouseMs" in timer.totals


# ------------------------------------------------------------------- spans


def test_a_span_is_a_no_op_when_tracing_is_off(monkeypatch):
    monkeypatch.setattr(telemetry, "TRACING_ENABLED", False)

    with telemetry.span("x", "TOOL") as s:
        s.set_outputs({"anything": 1})
        s.set_attribute("k", "v")  # must not raise


def test_a_broken_tracing_backend_does_not_break_the_caller(monkeypatch):
    monkeypatch.setattr(telemetry, "TRACING_ENABLED", True)

    import builtins

    real_import = builtins.__import__

    def explode(name, *args, **kwargs):
        if name == "mlflow":
            raise RuntimeError("databricks unreachable")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", explode)

    with telemetry.span("x", "TOOL") as s:
        s.set_outputs({"ok": True})  # the request continues regardless


# --------------------------------------------------------------- documents


def test_retrieval_output_becomes_one_document_per_passage():
    """A scorer that sees one blob cannot say which passage was irrelevant."""
    text = "[1] filings/AAPL/2024  (0.74)\nFirst passage.\n\n[2] filings/AAPL/2023  (0.71)\nSecond passage."

    docs = telemetry.as_documents(text, "retrieve_filings")

    assert len(docs) == 2
    assert "First passage" in docs[0].page_content
    assert docs[0].metadata["tool"] == "retrieve_filings"
    assert docs[0].id != docs[1].id


def test_empty_retrieval_output_yields_no_documents():
    assert telemetry.as_documents("", "retrieve_filings") == []


def test_blocked_is_declared_as_a_metric_not_just_carried_as_a_field(emf_on, capsys):
    """A field CloudWatch is not told about stays a log field forever. This was
    shipped once with Blocked in the payload and absent from the declaration, so
    the block rate looked present and could not be graphed."""
    telemetry.emit({"InputTokens": 5}, tenant="AAPL", blocked=True)

    declared = [
        m["Name"]
        for m in json.loads(capsys.readouterr().out)["_aws"]["CloudWatchMetrics"][0]["Metrics"]
    ]

    assert "Blocked" in declared


def test_every_exit_path_of_ask_emits_exactly_once(emf_on, capsys, monkeypatch):
    """The property that two separate bugs violated: a request measured whatever
    way it ends — answered, blocked, or crashed."""
    import asyncio

    from app.backend import orchestrator
    from app.backend.entitlements import Session

    async def crash(*a, **k):
        raise RuntimeError("bedrock is down")

    monkeypatch.setattr(orchestrator, "_run", crash)

    with pytest.raises(RuntimeError):
        asyncio.run(orchestrator.ask(Session(principal="analyst-aapl", tenant_id="AAPL"), "q"))

    lines = [l for l in capsys.readouterr().out.splitlines() if l.startswith("{")]
    assert len(lines) == 1
    payload = json.loads(lines[0])
    assert payload["Blocked"] == 1        # unanswered counts as not delivered
    assert payload["LatencyMs"] >= 0
