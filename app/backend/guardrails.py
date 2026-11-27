"""Bedrock Guardrails, called explicitly on the way in and on the way out.

## Why explicit ApplyGuardrail rather than `guardrailConfig` on Converse

Converse can attach a guardrail to the model call, and for a single-turn chat that is
the right answer — one parameter, no extra code. It is the wrong answer here, for one
reason: **the grounding check needs to know what the tools returned.**

Contextual grounding scores an answer against a `grounding_source`. In this app the
source is not the prompt; it is whatever the retrieval and SQL tools handed back over
several turns of a tool loop. Attaching the guardrail to each Converse call would score
the model's intermediate text against an input that does not contain the evidence yet.

So the guardrail is applied as its own call, twice:

- **Input**, before the loop starts: prompt-attack and denied-topic filters on the
  user's question. Catching an injection here costs one guardrail call instead of a
  whole tool loop.
- **Output**, after the loop ends: the answer is scored against the concatenated tool
  results as `grounding_source`, with the original question as `query`.

The cost is one extra API call in each direction, which at $0.15/1k text units in and
$0.10/1k out is a fraction of a cent per question — far less than the model call it
guards.

## This is the outermost layer, not the important one

The ordering matters for how much weight to put on this file. Tenant isolation does not
depend on any of it: the tenant is absent from every tool schema, and `facts` is a CTE
filtered by a bound parameter. A jailbreak that defeats every filter here still reaches
no other company's data. What the guardrail adds is the class of problem that *is not*
an access-control problem — investment advice, and answers that drift off their
evidence.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field

from dotenv import load_dotenv

from app.backend.bedrock import REGION, runtime

load_dotenv()

GUARDRAIL_ID = os.environ.get("GUARDRAIL_ID", "")
GUARDRAIL_VERSION = os.environ.get("GUARDRAIL_VERSION", "")

# One text unit is 1,000 characters and grounding is charged per unit, so a tool
# trace of a few hundred KB would be billed in full for no benefit — the score
# saturates long before that. Truncate, and say so rather than silently trimming.
MAX_EVIDENCE_CHARS = 40_000


# Used when the guardrail intervenes but returns no replacement text of its own.
BLOCKED_FALLBACK = (
    "That request was blocked before it reached the assistant's tools or data."
)


def configured() -> bool:
    return bool(GUARDRAIL_ID and GUARDRAIL_VERSION)


@dataclass
class Assessment:
    """What the guardrail decided. `intervened` is the only field callers must act on."""

    intervened: bool
    reasons: list[str] = field(default_factory=list)
    message: str = ""
    scores: dict[str, float] = field(default_factory=dict)
    skipped: bool = False
    # Automated Reasoning findings, as returned: "valid", "invalid",
    # "satisfiable", "impossible", "translationAmbiguous", "noTranslations".
    # Kept separate from `reasons` because an "invalid" here is a different kind of
    # statement from a filter tripping — it means a claim contradicts a rule that
    # was compiled into logic, and it names the rule.
    logic: list[str] = field(default_factory=list)

    @property
    def contradicted(self) -> bool:
        """A compiled rule was violated — distinct from a filter tripping."""
        return any(f.startswith("invalid") for f in self.logic)

    def __str__(self) -> str:
        if self.skipped:
            return "guardrail not configured"
        parts = [f"{k}={v:.2f}" for k, v in sorted(self.scores.items())]
        if self.logic:
            parts.append("logic=" + "/".join(sorted(set(self.logic))))
        detail = " ".join(parts)
        if not self.intervened:
            return f"passed{(' · ' + detail) if detail else ''}"
        return f"blocked: {', '.join(self.reasons)}{(' · ' + detail) if detail else ''}"


def _assess(response: dict) -> Assessment:
    action = response.get("action", "NONE")
    intervened = action == "GUARDRAIL_INTERVENED"

    reasons: list[str] = []
    scores: dict[str, float] = {}
    logic: list[str] = []

    for assessment in response.get("assessments", []):
        for topic in assessment.get("topicPolicy", {}).get("topics", []):
            if topic.get("action") == "BLOCKED":
                reasons.append(f"denied topic: {topic.get('name')}")

        for f in assessment.get("contentPolicy", {}).get("filters", []):
            if f.get("action") == "BLOCKED":
                reasons.append(f"content filter: {f.get('type')} ({f.get('confidence')})")

        for f in assessment.get("contextualGroundingPolicy", {}).get("filters", []):
            kind = f.get("type", "?").lower()
            if "score" in f:
                scores[kind] = float(f["score"])
            if f.get("action") == "BLOCKED":
                reasons.append(
                    f"{kind} {f.get('score', 0):.2f} below threshold "
                    f"{f.get('threshold', 0):.2f}"
                )

        for f in assessment.get("wordPolicy", {}).get("customWords", []):
            if f.get("action") == "BLOCKED":
                reasons.append("blocked word")

        for f in assessment.get("sensitiveInformationPolicy", {}).get("piiEntities", []):
            if f.get("action") in ("BLOCKED", "ANONYMIZED"):
                reasons.append(f"PII: {f.get('type')}")

        for finding in assessment.get("automatedReasoningPolicy", {}).get("findings", []):
            for kind, body in finding.items():
                rules = body.get("rules", []) if isinstance(body, dict) else []
                named = ",".join(r.get("identifier", "?") for r in rules[:3])
                logic.append(f"{kind}{'(' + named + ')' if named else ''}")
                if kind == "invalid":
                    # A claim that contradicts a compiled rule. Reported, not
                    # blocked here: whether to withhold the answer is the caller's
                    # call, and the orchestrator currently surfaces it instead.
                    reasons.append(f"contradicts rule {named or 'in the policy'}")

    message = ""
    outputs = response.get("outputs", [])
    if intervened and outputs:
        message = outputs[0].get("text", "")

    # An intervention we could not attribute is worse than one we could: say so
    # rather than reporting an empty reason list that reads like a pass.
    if intervened and not reasons:
        reasons.append(f"guardrail intervened without a named policy (action={action})")

    return Assessment(
        intervened=intervened,
        reasons=reasons,
        message=message,
        scores=scores,
        logic=logic,
    )


def check_input(question: str, client=None) -> Assessment:
    """Screen the user's question before any model or tool call."""
    if not configured():
        return Assessment(intervened=False, skipped=True)

    client = client or runtime()
    response = client.apply_guardrail(
        guardrailIdentifier=GUARDRAIL_ID,
        guardrailVersion=GUARDRAIL_VERSION,
        source="INPUT",
        content=[{"text": {"text": question, "qualifiers": ["guard_content"]}}],
    )
    return _assess(response)


def check_output(question: str, answer: str, evidence: str, client=None) -> Assessment:
    """Score the answer against what the tools actually returned.

    `evidence` is the grounding source. An empty one is not a free pass: an answer
    produced without any tool output is exactly the ungrounded case, so it is sent as
    a placeholder that no real claim can be grounded in.
    """
    if not configured():
        return Assessment(intervened=False, skipped=True)

    evidence = (evidence or "").strip()
    if not evidence:
        evidence = "(no tool returned any information)"
    elif len(evidence) > MAX_EVIDENCE_CHARS:
        evidence = evidence[:MAX_EVIDENCE_CHARS] + "\n[evidence truncated for the check]"

    client = client or runtime()
    response = client.apply_guardrail(
        guardrailIdentifier=GUARDRAIL_ID,
        guardrailVersion=GUARDRAIL_VERSION,
        source="OUTPUT",
        content=[
            {"text": {"text": evidence, "qualifiers": ["grounding_source"]}},
            {"text": {"text": question, "qualifiers": ["query"]}},
            {"text": {"text": answer, "qualifiers": ["guard_content"]}},
        ],
    )
    return _assess(response)


def describe() -> str:
    if not configured():
        return "guardrail: not configured (set GUARDRAIL_ID and GUARDRAIL_VERSION)"
    return f"guardrail: {GUARDRAIL_ID} v{GUARDRAIL_VERSION} in {REGION}"
