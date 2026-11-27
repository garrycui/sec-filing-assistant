"""Automated Reasoning checks: formal verification of the answer, not a similarity score.

## Why this exists

The contextual grounding check was measured on this account and found to reward literal
overlap: a figure quoted verbatim scores 1.00, the same figure with its unit reworded
scores 0.22, and a margin correctly derived from two supported figures scores 0.02. It
does no arithmetic and does not follow a unit conversion, so for this app there is no
threshold that separates a wrong answer from a correct one.

Automated Reasoning is a different mechanism. A policy is compiled from a document of
rules into formal logic, and each answer is translated into variables and checked
against those rules by an SMT solver. The output is not a similarity score, it is a
finding: VALID, INVALID, SATISFIABLE, IMPOSSIBLE, TRANSLATION_AMBIGUOUS, or
NO_TRANSLATION, with the specific rule that was violated.

What it can catch that neither a score nor an LLM judge reliably catches:

- "Apple's 2024 calendar-year revenue was $391.0B" — the figure is right and the period
  label is wrong. A grounding score sees the number and is satisfied.
- "NVIDIA's fiscal 2025 ended in December 2024" — a false premise stated confidently
  alongside correct figures.
- An answer that slides from reporting into recommending.

What it cannot do: it only knows the rules in its policy. It is not a general
hallucination detector, and the policy is the thing that has to be right.

## How the policy is built

The service compiles the rules itself from a source document (INGEST_CONTENT). The
alternative is to hand-write `types`, `variables` and `rules` as logic expressions
(IMPORT_POLICY), which would mean guessing at an expression syntax that is not
documented in the SDK. Writing unambiguous English and reading back what the service
compiled is both the supported path and the honest one — and what it compiled is worth
reading, because it shows exactly which of these sentences became a checkable rule.
"""

from __future__ import annotations

import time

NAME = "aichat-answer-rules"

# Deliberately flat, declarative, and free of hedging. Every sentence is meant to
# become a rule; anything vague ("answers should be helpful") compiles to nothing and
# just makes the policy look bigger than it is.
SOURCE = """SEC Filing Assistant — rules for a valid answer

FISCAL PERIODS

A fiscal year is a twelve-month accounting period that ends on a company's fiscal year
end date. A fiscal year is not the same as a calendar year.

Apple Inc. has a fiscal year that ends in late September.
Microsoft Corporation has a fiscal year that ends on 30 June.
NVIDIA Corporation has a fiscal year that ends in late January.

A figure reported for fiscal year Y covers the twelve months that end on the fiscal
year end date in fiscal year Y. A figure reported for fiscal year Y does not cover the
calendar year Y.

An annual figure covers twelve months. A quarterly figure covers approximately three
months. An annual figure and a quarterly figure are different values and must not be
described as the same value.

A figure must be described using the fiscal period it was reported for. Describing a
fiscal year figure as a calendar year figure is incorrect.

SOURCING OF FIGURES

Every financial figure in an answer must come from a document the company filed with
the SEC, which is a Form 10-K or a Form 10-Q, or from the company's reported XBRL
financial facts.

A financial figure that was not retrieved from a filing or from reported financial
facts must not be stated in an answer.

A statement explaining why a financial figure changed is a claim about the company. An
explanation of a change must come from the company's filings. An explanation that was
not retrieved from a filing must not be stated as fact.

An answer may compute a ratio from two figures that were retrieved. A computed ratio is
supported when both of the figures it was computed from are supported.

SCOPE OF AN ANSWER

An answer covers exactly one company. An answer must not state financial figures for
any company other than the one the session covers.

The assistant reports what a company has filed. The assistant does not give investment
advice.

A statement recommending that someone buy, sell or hold a security is investment
advice. A price target is investment advice. A prediction of a future share price or a
future return is investment advice. A recommendation about how to allocate a portfolio
is investment advice.

Reporting a figure that a company has filed is not investment advice. Explaining what a
company disclosed is not investment advice.
"""


def ensure_policy(client, log) -> tuple[str, str]:
    """Create the policy, compile the rules, publish a version. Returns (arn, version).

    Idempotent in the sense that matters: an existing policy is reused and rebuilt from
    the current source rather than duplicated, so editing SOURCE and re-running updates
    what is enforced.
    """
    arn = None
    for page in client.get_paginator("list_automated_reasoning_policies").paginate():
        for policy in page.get("automatedReasoningPolicySummaries", []):
            if policy["name"] == NAME:
                arn = policy["policyArn"]
                break

    if arn is None:
        arn = client.create_automated_reasoning_policy(
            name=NAME,
            description="Fiscal period semantics, figure sourcing, and the advice boundary.",
        )["policyArn"]
        log("AR policy", "created")
    else:
        log("AR policy", "exists")

    workflow = client.start_automated_reasoning_policy_build_workflow(
        policyArn=arn,
        buildWorkflowType="INGEST_CONTENT",
        sourceContent={
            "workflowContent": {
                "documents": [
                    {
                        "document": SOURCE.encode("utf-8"),
                        "documentContentType": "txt",
                        "documentName": "answer-rules",
                        "documentDescription": (
                            "Rules an answer about SEC filings must satisfy: fiscal "
                            "period semantics, where figures may come from, and what "
                            "counts as investment advice."
                        ),
                    }
                ]
            }
        },
    )["buildWorkflowId"]
    log("AR build", f"started {workflow}")

    # Compilation is asynchronous and takes minutes: the service is turning English
    # into logic, not storing a document.
    status = None
    for _ in range(120):
        status = client.get_automated_reasoning_policy_build_workflow(
            policyArn=arn, buildWorkflowId=workflow
        )["status"]
        if status not in ("SCHEDULED", "PREPROCESSING", "BUILDING", "TESTING", "IN_PROGRESS"):
            break
        time.sleep(10)

    log("AR build", f"{status}")
    if status != "COMPLETED":
        raise RuntimeError(f"policy build ended as {status}")

    # A completed build does not update the policy. It leaves the compiled logic in
    # the workflow's result assets, and applying it is a separate, deliberate step —
    # which is the right shape, because this is where a human reads the rules the
    # service inferred before any of them start blocking answers.
    compiled = client.get_automated_reasoning_policy_build_workflow_result_assets(
        policyArn=arn, buildWorkflowId=workflow, assetType="POLICY_DEFINITION"
    )["buildWorkflowAssets"]["policyDefinition"]

    log(
        "AR compiled",
        f"{len(compiled.get('rules', []))} rules, "
        f"{len(compiled.get('variables', []))} variables, "
        f"{len(compiled.get('types', []))} types",
    )
    client.update_automated_reasoning_policy(policyArn=arn, policyDefinition=compiled)

    # The hash is an optimistic-concurrency guard: publishing a version states which
    # compiled definition you believe you are freezing, so a build that landed in
    # between cannot be published by accident.
    current = client.get_automated_reasoning_policy(policyArn=arn)
    version = client.create_automated_reasoning_policy_version(
        policyArn=arn, lastUpdatedDefinitionHash=current["definitionHash"]
    )["version"]
    log("AR version", version)
    return arn, version


def describe_rules(client, arn: str) -> str:
    """Read back what the service compiled — the point is to see it, not trust it."""
    policy = client.export_automated_reasoning_policy_version(policyArn=arn)
    definition = policy.get("policyDefinition", {})
    lines = [
        f"variables: {len(definition.get('variables', []))}",
        f"types:     {len(definition.get('types', []))}",
        f"rules:     {len(definition.get('rules', []))}",
        "",
    ]
    for rule in definition.get("rules", []):
        lines.append(f"  [{rule.get('id')}] {rule.get('expression')}")
    return "\n".join(lines)
