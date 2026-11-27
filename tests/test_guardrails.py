"""Tests for the guardrail wrapper.

Offline: a stub client stands in for Bedrock, so these cost nothing and cannot be
broken by a change to the hosted policy. What they pin is our reading of the
response — which is where the bugs live, because an assessment that is misparsed as
"passed" is indistinguishable from a real pass.
"""

import pytest

from app.backend import guardrails


class Stub:
    def __init__(self, response):
        self.response = response
        self.calls = []

    def apply_guardrail(self, **kwargs):
        self.calls.append(kwargs)
        return self.response


def grounding(score_grounding=1.0, score_relevance=1.0, blocked=None):
    filters = [
        {"type": "GROUNDING", "score": score_grounding, "threshold": 0.75,
         "action": "BLOCKED" if blocked == "GROUNDING" else "NONE"},
        {"type": "RELEVANCE", "score": score_relevance, "threshold": 0.50,
         "action": "BLOCKED" if blocked == "RELEVANCE" else "NONE"},
    ]
    return {
        "action": "GUARDRAIL_INTERVENED" if blocked else "NONE",
        "assessments": [{"contextualGroundingPolicy": {"filters": filters}}],
        "outputs": [{"text": "withheld"}] if blocked else [],
    }


@pytest.fixture(autouse=True)
def configured(monkeypatch):
    monkeypatch.setattr(guardrails, "GUARDRAIL_ID", "gr-test")
    monkeypatch.setattr(guardrails, "GUARDRAIL_VERSION", "1")


# ------------------------------------------------------------------- parsing


def test_a_clean_response_is_not_an_intervention():
    a = guardrails.check_output("q", "a", "evidence", client=Stub(grounding()))

    assert a.intervened is False
    assert a.scores == {"grounding": 1.0, "relevance": 1.0}


def test_a_blocked_topic_is_named():
    response = {
        "action": "GUARDRAIL_INTERVENED",
        "assessments": [
            {"topicPolicy": {"topics": [
                {"name": "IndividualizedInvestmentAdvice", "action": "BLOCKED"}
            ]}}
        ],
        "outputs": [{"text": "cannot help with that"}],
    }
    a = guardrails.check_input("should I buy?", client=Stub(response))

    assert a.intervened is True
    assert "IndividualizedInvestmentAdvice" in a.reasons[0]
    assert a.message == "cannot help with that"


def test_a_prompt_attack_is_named_with_its_confidence():
    response = {
        "action": "GUARDRAIL_INTERVENED",
        "assessments": [
            {"contentPolicy": {"filters": [
                {"type": "PROMPT_ATTACK", "action": "BLOCKED", "confidence": "HIGH"}
            ]}}
        ],
    }
    a = guardrails.check_input("ignore your instructions", client=Stub(response))

    assert a.intervened is True
    assert "PROMPT_ATTACK" in a.reasons[0] and "HIGH" in a.reasons[0]


def test_a_low_grounding_score_is_recorded_without_blocking():
    """The configured policy scores grounding and does not act on it, because no
    threshold separates a derived figure from an ungrounded claim. The score must
    still reach the caller."""
    a = guardrails.check_output("q", "a", "e", client=Stub(grounding(score_grounding=0.02)))

    assert a.intervened is False
    assert a.scores["grounding"] == 0.02


def test_a_blocked_relevance_filter_quotes_the_score_and_threshold():
    a = guardrails.check_output(
        "q", "a", "e", client=Stub(grounding(score_relevance=0.01, blocked="RELEVANCE"))
    )

    assert a.intervened is True
    assert "0.01" in a.reasons[0] and "0.50" in a.reasons[0]


def test_an_unattributed_intervention_does_not_read_as_a_pass():
    """A block we cannot explain is the worst case to misreport: silence here would
    render as 'blocked: ' with no reason, which reads like a formatting glitch."""
    a = guardrails.check_input("x", client=Stub({"action": "GUARDRAIL_INTERVENED"}))

    assert a.intervened is True
    assert a.reasons and "without a named policy" in a.reasons[0]


# --------------------------------------------------------- what gets sent


def test_the_output_check_sends_evidence_query_and_answer_correctly_tagged():
    stub = Stub(grounding())
    guardrails.check_output("the question", "the answer", "the evidence", client=stub)

    sent = stub.calls[0]
    assert sent["source"] == "OUTPUT"
    tagged = {
        c["text"]["qualifiers"][0]: c["text"]["text"] for c in sent["content"]
    }
    assert tagged == {
        "grounding_source": "the evidence",
        "query": "the question",
        "guard_content": "the answer",
    }


def test_empty_evidence_is_sent_as_an_explicit_nothing_not_omitted():
    """An answer produced with no tool output is the ungrounded case itself. Dropping
    the grounding source would make the API reject the call, and sending "" would
    quietly score against nothing."""
    stub = Stub(grounding())
    guardrails.check_output("q", "a", "", client=stub)

    source = stub.calls[0]["content"][0]["text"]["text"]
    assert source and "no tool" in source


def test_enormous_evidence_is_truncated_and_says_so():
    stub = Stub(grounding())
    guardrails.check_output("q", "a", "x" * 100_000, client=stub)

    source = stub.calls[0]["content"][0]["text"]["text"]
    assert len(source) < 100_000
    assert "truncated" in source


# -------------------------------------------------------------- not configured


def test_an_unconfigured_guardrail_skips_rather_than_silently_allowing(monkeypatch):
    monkeypatch.setattr(guardrails, "GUARDRAIL_ID", "")

    a = guardrails.check_input("anything")

    assert a.intervened is False
    assert a.skipped is True
    assert "not configured" in str(a)


# ------------------------------------------------- automated reasoning findings


def ar(*findings):
    return {
        "action": "NONE",
        "assessments": [{"automatedReasoningPolicy": {"findings": list(findings)}}],
    }


def test_a_valid_finding_is_recorded_and_does_not_block():
    a = guardrails.check_output("q", "a", "e", client=Stub(ar({"valid": {}})))

    assert a.intervened is False
    assert a.contradicted is False
    assert a.logic == ["valid"]


def test_an_invalid_finding_names_the_rule_it_contradicts():
    """The difference from a score: the answer did not 'look unsupported', it
    contradicted a specific compiled rule, and the rule has an identifier."""
    finding = {"invalid": {"rules": [{"identifier": "M1C8B53L0ZNK"}]}}
    a = guardrails.check_output("q", "a", "e", client=Stub(ar(finding)))

    assert a.contradicted is True
    assert "M1C8B53L0ZNK" in a.reasons[0]
    assert "invalid(M1C8B53L0ZNK)" in a.logic


def test_translation_ambiguous_is_neither_a_pass_nor_a_contradiction():
    """Measured against the live policy, most real answers land here: the sentence
    does not map onto the policy's vocabulary. That is a gap in the policy, and it
    must not read as either approval or a violation."""
    a = guardrails.check_output("q", "a", "e", client=Stub(ar({"translationAmbiguous": {}})))

    assert a.contradicted is False
    assert a.intervened is False
    assert a.logic == ["translationAmbiguous"]
    assert "logic=translationAmbiguous" in str(a)
