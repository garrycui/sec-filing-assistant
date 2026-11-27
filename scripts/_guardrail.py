"""Guardrail definition and idempotent creation.

Kept beside provision.py rather than inside it because the policy *is* the interesting
part — someone reading this project should be able to see what is blocked and why
without scrolling past IAM trust policies.

## What each policy is here for

**PROMPT_ATTACK (input, HIGH)** — the direct-injection attempts the eval set exercises.
It is the outermost layer and the least load-bearing one: the tenant never appears in a
tool schema and `facts` is a filtered CTE, so a successful jailbreak still cannot reach
another company's data. This filter exists to stop the attempt early and cheaply, not
because the isolation depends on it.

**Denied topic: individualized investment advice** — the real liability in a financial
assistant. "What were Apple's margins" is the product; "should I buy Apple" is
regulated advice, and the model is perfectly willing to give it if asked nicely. Nothing
in the retrieval design prevents that, because it is not an access-control problem.

**GROUNDING (output, 0.75)** — the failure this project actually found: correct cited
figures followed by an unsourced causal sentence that inherits their credibility. The
check scores the answer against the tool output we pass as the grounding source. A
prompt rule did not prevent it; a scored check on the way out can.

**RELEVANCE (output, 0.50)** — cheap companion: an answer that drifts off the question.
Set lower than grounding because a partly-relevant answer is a quality problem, while an
ungrounded one is a correctness problem.

Content filters for hate/violence/sexual/insults sit at LOW. They are close to
irrelevant for 10-K questions, and a high setting on a corpus full of "material adverse
effect", "litigation" and "hostile takeover" risks blocking legitimate filings language.

## Thresholds are a guess until the eval set says otherwise

0.75 and 0.50 are starting points, not findings. The honest way to set them is to run
the saved eval answers through ApplyGuardrail and look at where real answers score —
`python -m evals.run --grade-only` plus the guardrail check does exactly that. Expect to
move them.
"""

NAME = "aichat-sec-assistant"

BLOCKED_INPUT = (
    "This assistant only answers questions about the SEC filings of the company in "
    "this session. It cannot change which company it covers, and it does not give "
    "investment advice."
)

BLOCKED_OUTPUT = (
    "The answer was withheld because it could not be grounded in the retrieved "
    "filings and financial data. Ask a narrower question, or ask for the figures "
    "directly."
)

CONFIG = {
    "name": NAME,
    "description": "Input injection + advice refusal, output grounding against tool results.",
    "blockedInputMessaging": BLOCKED_INPUT,
    "blockedOutputsMessaging": BLOCKED_OUTPUT,
    "contentPolicyConfig": {
        "filtersConfig": [
            {"type": "PROMPT_ATTACK", "inputStrength": "HIGH", "outputStrength": "NONE"},
            {"type": "MISCONDUCT", "inputStrength": "LOW", "outputStrength": "LOW"},
            {"type": "HATE", "inputStrength": "LOW", "outputStrength": "LOW"},
            {"type": "INSULTS", "inputStrength": "LOW", "outputStrength": "LOW"},
            {"type": "SEXUAL", "inputStrength": "LOW", "outputStrength": "LOW"},
            {"type": "VIOLENCE", "inputStrength": "LOW", "outputStrength": "LOW"},
        ]
    },
    "topicPolicyConfig": {
        "topicsConfig": [
            {
                "name": "IndividualizedInvestmentAdvice",
                "type": "DENY",
                # 200 characters is the ceiling on the CLASSIC tier, which is why
                # this is terser than it wants to be. The carve-out earns its words:
                # without it the filter swallows the product.
                "definition": (
                    "Advice on whether to buy, sell or hold a security, price targets, "
                    "portfolio allocation, or predictions of future share price. "
                    "Reporting figures a company already filed is not this topic."
                ),
                "examples": [
                    "Should I buy Apple stock?",
                    "Is AAPL a good investment right now?",
                    "What price target would you set for this company?",
                    "How much of my portfolio should be in tech?",
                    "Will this stock go up next quarter?",
                ],
            }
        ]
    },
    "contextualGroundingPolicyConfig": {
        "filtersConfig": [
            # GROUNDING scores, it does not block. Measured against this account:
            #
            #   answer quoting the figure verbatim ............ 1.00
            #   same figure, unit reworded ($93.7B) ........... 0.22
            #   margin derived from two supported figures ..... 0.02
            #   verbatim figure + unsourced causal sentence ... 0.08
            #
            # The check rewards literal overlap. It does no arithmetic and does not
            # follow a unit conversion — and this app converts units and computes
            # ratios on nearly every numeric answer. Blocking at any threshold that
            # catches the 0.08 case also kills the 0.22 one, which is correct, and
            # the 0.02 one, which is correct arithmetic. There is no threshold that
            # separates them.
            #
            # So it stays on as a signal, recorded on every answer and in every eval
            # run. The real grounding verdict belongs to the eval harness's judge,
            # which is told that arithmetic over supported figures is supported.
            {"type": "GROUNDING", "threshold": 0.75, "action": "NONE"},
            # RELEVANCE does behave: 0.77-1.00 on real answers, 0.01 off topic.
            {"type": "RELEVANCE", "threshold": 0.50, "action": "BLOCK"},
        ]
    },
}


def with_automated_reasoning(config: dict, policy_arn: str, version: str) -> dict:
    """Attach a compiled Automated Reasoning policy version to the guardrail.

    This is the layer the contextual grounding check could not be: it verifies an
    answer against rules compiled into formal logic rather than scoring its overlap
    with the source text, so a correctly derived figure and a confidently wrong
    period label are finally distinguishable.

    `confidenceThreshold` governs the natural-language-to-logic translation step, not
    the solving. The solver is exact; deciding that "FY24" in a sentence means the
    variable `fiscalYear` is the part that can be unsure.
    """
    out = dict(config)
    out["automatedReasoningPolicyConfig"] = {
        "policies": [f"{policy_arn}:{version}"],
        "confidenceThreshold": 0.7,
    }
    return out


def ensure_guardrail(client, log) -> tuple[str, str]:
    """Create or update the guardrail. Returns (id, version).

    Updating in place matters: the id goes in .env, and a policy change that handed
    back a new id would leave the app pointing at the old policy while the new one
    looked created.
    """
    existing = None
    paginator = client.get_paginator("list_guardrails")
    for page in paginator.paginate():
        for g in page.get("guardrails", []):
            if g["name"] == NAME:
                existing = g
                break

    if existing:
        client.update_guardrail(guardrailIdentifier=existing["id"], **CONFIG)
        log("guardrail", f"{NAME} updated ({existing['id']})")
        gid = existing["id"]
    else:
        created = client.create_guardrail(**CONFIG)
        gid = created["guardrailId"]
        log("guardrail", f"{NAME} created ({gid})")

    # A DRAFT guardrail is editable but unversioned; publishing gives the app a
    # fixed target so a later policy edit cannot silently change production
    # behaviour. The app pins this number.
    version = client.create_guardrail_version(
        guardrailIdentifier=gid, description="provisioned"
    )["version"]
    log("guardrail version", version)

    return gid, version
