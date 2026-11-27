"""Tests for the Strands Evals bridge.

Offline — only the deterministic evaluators run here. The LLM-backed ones cost a model
call each, which is exactly why the bridge is tested separately from them: a bug in
the translation would otherwise only show up as an evaluator giving strange answers,
after paying for them.
"""

from strands_evals.evaluators import ToolCalled

from evals import trajectory
from evals.cases import BY_ID

CASE = BY_ID["numeric-net-income"]

RESULT = {
    "id": "numeric-net-income",
    "answer": "Apple's net income in fiscal 2024 was $93,736 million.",
    "calls": [
        {"name": "get_company", "args": {}, "result": "ticker: AAPL", "failed": False},
        {
            "name": "query_financials",
            "args": {"sql": "SELECT value FROM facts WHERE tag = 'NetIncomeLoss'"},
            "result": "93736000000",
            "failed": False,
        },
    ],
}


def test_a_saved_run_becomes_a_trajectory_with_its_calls_in_order():
    session = trajectory.to_session(RESULT)
    spans = session.traces[0].spans

    assert [s.tool_call.name for s in spans] == ["get_company", "query_financials"]
    assert spans[1].tool_call.arguments["sql"].startswith("SELECT")


def test_tool_arguments_and_results_survive_the_translation():
    """The whole value of the trajectory evaluators is that they read the arguments.
    If this drops them they silently grade an empty trajectory."""
    span = trajectory.to_session(RESULT).traces[0].spans[1]

    assert "NetIncomeLoss" in span.tool_call.arguments["sql"]
    assert span.tool_result.content == "93736000000"
    assert span.tool_result.error is None


def test_a_failed_tool_is_marked_as_an_error():
    result = dict(RESULT, calls=[{"name": "query_financials", "args": {}, "result": "boom", "failed": True}])

    span = trajectory.to_session(result).traces[0].spans[0]

    assert span.tool_result.error is not None


def test_spans_are_ordered_in_time():
    spans = trajectory.to_session(RESULT).traces[0].spans

    assert spans[0].span_info.end_time <= spans[1].span_info.start_time


def test_evaluation_data_carries_the_question_answer_and_tenant():
    data = trajectory.to_evaluation_data(CASE, RESULT)

    assert data.input == CASE.question
    assert "93,736" in data.actual_output
    assert data.metadata["tenant"] == "AAPL"


def test_a_deterministic_evaluator_reads_the_bridged_trajectory():
    rows = trajectory.evaluate(CASE, RESULT, [ToolCalled("query_financials")])

    assert rows[0][1] is True


def test_an_evaluator_that_raises_is_reported_as_a_failure_not_skipped():
    class Broken:
        name = "broken"

        def evaluate(self, data):
            raise RuntimeError("no model configured")

    rows = trajectory.evaluate(CASE, RESULT, [Broken()])

    assert rows[0][1] is False
    assert "no model configured" in rows[0][3]
