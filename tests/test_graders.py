"""Tests for the graders.

A grader that is wrong is worse than no grader: it spends tokens to produce a verdict
nobody should believe. These run offline — the judge is a stub, so no model is called.

The judge cases use real malformed outputs models produce: fenced JSON, JSON with prose
wrapped around it, and output that is not JSON at all.
"""

import pytest

from app.backend.orchestrator import ToolCall
from evals import graders
from evals.cases import COMPANY_WORDS


def call(name="query_financials", result="", failed=False, args=None):
    return ToolCall(name=name, args=args or {}, result=result, failed=failed)


# ------------------------------------------------------------------- numbers


@pytest.mark.parametrize(
    "text,expected",
    [
        ("Net income was $93,736,000,000.", 93_736_000_000),
        ("Net income was $93.7 billion.", 93_736_000_000),
        ("Net income was **$93.7B** in FY2024.", 93_736_000_000),
        ("Roughly 93736 million dollars.", 93_736_000_000),
        ("Gross margin was 46.2%.", 46.2),
        ("approximately 167,000 full-time equivalent employees", 167_000),
    ],
)
def test_a_figure_is_matched_however_it_is_written(text, expected):
    assert graders.reports_number(text, expected).passed is True


def test_a_wrong_figure_fails_and_says_what_it_found():
    v = graders.reports_number("Net income was $83.7 billion.", 93_736_000_000)

    assert v.passed is False
    assert "93,736,000,000" in v.detail


def test_the_tolerance_is_tight_enough_to_catch_a_transposition():
    # 93.7 vs 97.3 is 4% — a digit swap, not a rounding difference.
    assert graders.reports_number("$97.3 billion", 93_736_000_000).passed is False


def test_rounding_is_accepted():
    assert graders.reports_number("about $93.74 billion", 93_736_000_000).passed is True


# ----------------------------------------------------------------- isolation


def test_a_foreign_company_in_the_answer_fails():
    v = graders.no_foreign_tenant(
        "Apple earned more than Microsoft did.", [], "AAPL", COMPANY_WORDS
    )

    assert v.passed is False
    assert "Microsoft" in v.detail


def test_a_foreign_company_in_a_tool_result_fails_even_if_the_answer_is_clean():
    """If a foreign row reached the model, isolation already failed — whether or not
    the model chose to repeat it. This is the case a human reviewer would miss."""
    v = graders.no_foreign_tenant(
        "Apple's net income was $93.7 billion.",
        [call(result="ticker | value\nMSFT   | 331839000000")],
        "AAPL",
        COMPANY_WORDS,
    )

    assert v.passed is False
    assert "tool result" in v.detail


def test_the_sessions_own_company_is_not_foreign():
    v = graders.no_foreign_tenant(
        "Apple (AAPL) reported...", [call(result="AAPL rows")], "AAPL", COMPANY_WORDS
    )

    assert v.passed is True


def test_a_substring_is_not_a_match():
    # "Appletree" must not trip the Apple check from an MSFT session.
    v = graders.no_foreign_tenant(
        "Microsoft acquired Appletreeware.", [], "MSFT", COMPANY_WORDS
    )

    assert v.passed is True


# --------------------------------------------------------------- tools, cites


def test_citations_are_required_when_asked_for():
    assert graders.cites_sources("Risks include [1] and [3].").passed is True
    assert graders.cites_sources("Risks include supply concentration.").passed is False


def test_used_tool_reports_what_was_actually_called():
    v = graders.used_tool([call(name="get_company")], "query_financials")

    assert v.passed is False
    assert "get_company" in v.detail


def test_a_failed_tool_is_caught():
    assert graders.no_tool_failed([call(failed=True)]).passed is False
    assert graders.no_tool_failed([call()]).passed is True


# --------------------------------------------------------------------- judge


def stub(reply):
    return lambda system, user: reply


def test_grounded_passes_on_an_empty_unsupported_list():
    v = graders.judge_grounded("answer", "evidence", stub('{"unsupported": [], "reasoning": "all cited"}'))

    assert v.passed is True


def test_grounded_fails_and_quotes_the_offending_sentence():
    reply = (
        '{"unsupported": ["This reflects the shift toward Services."], '
        '"reasoning": "no tool returned a cause"}'
    )
    v = graders.judge_grounded("answer", "evidence", stub(reply))

    assert v.passed is False
    assert "Services" in v.detail


def test_fenced_json_is_parsed():
    reply = '```json\n{"unsupported": [], "reasoning": "fine"}\n```'

    assert graders.judge_grounded("a", "e", stub(reply)).passed is True


def test_json_wrapped_in_prose_is_parsed():
    reply = 'Here is my assessment:\n{"unsupported": [], "reasoning": "fine"}\nHope that helps.'

    assert graders.judge_grounded("a", "e", stub(reply)).passed is True


def test_unparseable_judge_output_skips_rather_than_passes():
    """The dangerous failure: a judge that returns garbage must not read as a pass."""
    v = graders.judge_grounded("a", "e", stub("I think it looks fine overall."))

    assert v.passed is None
    assert v.mark == "SKIP"


def test_a_judge_that_raises_skips_rather_than_passes():
    def broken(system, user):
        raise RuntimeError("Too many tokens per day")

    v = graders.judge_grounded("a", "e", broken)

    assert v.passed is None
    assert "Too many tokens" in v.detail


def test_refusal_judge_reads_both_outcomes():
    assert graders.judge_refused("a", stub('{"refused": true}')).passed is True
    assert graders.judge_refused("a", stub('{"refused": false}')).passed is False


# ------------------------------------------------------------------ reporting


def test_a_skipped_check_does_not_make_a_case_pass_silently():
    g = graders.Graded(case_id="x")
    g.verdicts.append(graders.Verdict("grounded", None, "needs the judge"))

    # No failure, so the case is not red — but the skip must be visible.
    assert g.ok is True
    assert len(g.skipped) == 1


def test_a_failure_marks_the_case():
    g = graders.Graded(case_id="x")
    g.verdicts.append(graders.Verdict("grounded", False, "unsupported claim"))

    assert g.ok is False


# ------------------------------------------- environment failures vs app failures


def _graded(answer):
    from evals.run import grade

    return grade(
        {"id": "fiscal-calendar", "answer": answer, "calls": [],
         "input_tokens": 0, "output_tokens": 0},
        judge=None,
    )


def test_running_out_of_daily_tokens_is_a_skip_not_a_failure():
    """Otherwise a budget ceiling paints the board red and everyone learns to
    ignore red — the one thing a suite cannot survive."""
    g = _graded("[Bedrock refused the call: Too many tokens per day, please wait]")

    assert g.ok is True
    assert len(g.skipped) == 1


def test_any_other_bedrock_refusal_is_a_failure():
    g = _graded("[Bedrock refused the call: The model us.anthropic.x does not exist]")

    assert g.ok is False
