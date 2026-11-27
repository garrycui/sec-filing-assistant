"""Offline tests for the Databricks scorer bridge.

No Databricks call: these pin the translation and the guideline text, which is where
a mistake would be silent. A judge grading the wrong context returns confident scores
about nothing.
"""

from evals import databricks_scorers as ds
from evals.cases import BY_ID

CASE = BY_ID["numeric-net-income"]

RESULT = {
    "id": "numeric-net-income",
    "answer": "Apple's net income in fiscal 2024 was $93,736 million.",
    "calls": [
        {"name": "query_financials", "args": {}, "result": "93736000000", "failed": False},
        {"name": "get_company", "args": {}, "result": "ticker: AAPL", "failed": False},
    ],
}


def test_tool_results_become_the_retrieved_context():
    """What the model was shown is what groundedness must be judged against."""
    record = ds.to_record(CASE, RESULT)
    context = record["expectations"]["retrieved_context"]

    assert [c["doc_uri"] for c in context] == ["query_financials", "get_company"]
    assert context[0]["content"] == "93736000000"


def test_the_question_and_answer_are_carried_through():
    record = ds.to_record(CASE, RESULT)

    assert record["inputs"]["question"] == CASE.question
    assert "93,736" in record["outputs"]


def test_the_guidelines_cover_every_failure_this_project_has_seen():
    joined = " ".join(ds.GUIDELINES).lower()

    assert "fiscal year" in joined and "calendar year" in joined   # period mislabel
    assert "causal" in joined or "why a figure changed" in joined  # unsourced cause
    assert "price target" in joined                                # advice
    assert "only the company" in joined                            # cross-tenant


def test_retrieval_scorers_are_kept_out_of_the_default_set():
    """They need RETRIEVER spans and fail every row without them; keeping them in
    the default set would make a working harness look broken."""
    names = [type(s).__name__ for s in ds.default_scorers()]

    assert "RetrievalGroundedness" not in names
    assert "Guidelines" in names


def test_evaluate_refuses_rather_than_half_running_when_unconfigured(monkeypatch):
    monkeypatch.delenv("DATABRICKS_HOST", raising=False)
    monkeypatch.setattr(ds, "configured", lambda: False)

    try:
        ds.evaluate([(CASE, RESULT)])
    except RuntimeError as e:
        assert "DATABRICKS_HOST" in str(e)
    else:
        raise AssertionError("expected a RuntimeError")
