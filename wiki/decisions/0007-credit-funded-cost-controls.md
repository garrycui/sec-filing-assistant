# 0007 — Credit-funded: gross-spend budgets and an IAM kill switch

**Date:** 2026-11-23 · **Status:** accepted

## Context
The project is funded by a **fixed $100 AWS credit grant**. There is no monthly
allowance and no willingness to spend personal money. That inverts the usual budget
design: the lifetime number is the hard constraint, and the monthly number is only a
burn-rate limit on it.

## Decision
Three controls in Phase 0, before any other resource exists:

1. **Monthly burn budget** — $20 default, so the grant lasts ~5 months.
2. **Lifetime grant budget** — $100, `time_unit = ANNUALLY`.
3. **IAM kill switch** — at 85% of the grant, AWS Budgets attaches a deny policy to
   the roles named in `kill_switch_role_names`.

All budgets set `include_credit = false` and `include_refund = false`.

## Why `include_credit = false` matters
AWS Budgets defaults `IncludeCredit` to **true**, which nets credits off the reported
cost. A fully credit-covered project therefore reports roughly **$0 spend** — so a
budget left on the default stays completely silent right up to the moment the credits
run out and real charges begin. Exactly backwards from what is wanted here.

Setting it false makes the budget track **gross** consumption: the number that actually
eats the grant.

**Unverified:** AWS's reference says `IncludeCredit` covers "credits" but does not
state whether *promotional* credits specifically fall under it, or only under the
newer net-cost metrics. Check the first real bill in Cost Explorer against the budget's
reported figure before trusting the alerting.

## Why a kill switch and not just alerts
Email at 85% does nothing about a retry loop at 2am, and the eval harness is exactly
the kind of thing that can loop. The deny policy covers what scales with use —
`bedrock:InvokeModel*`, `Converse*`, `Retrieve*`, `StartIngestionJob`, Textract,
`s3vectors:QueryVectors`/`PutVectors` — and deliberately leaves S3 and CloudWatch reads
alone so the lab is still inspectable after it trips.

## Consequences
- The kill switch is **opt-in**: `kill_switch_role_names` defaults to empty. It needs the
  role name you actually call AWS with, which differs between an IAM user, an assumed
  role, and IAM Identity Center. Budget actions attach to roles, users or groups —
  reserved SSO roles are awkward targets, so a dedicated lab role is the clean answer.
- Recovery is manual: detach the policy once spend is understood. That is the point.
- Rules out the Aurora fallback in [0001](0001-vector-store.md) entirely — $45/month is
  nearly half the grant per quarter for an idle database.
- Eval runs must be metered. A 50-question set across 3 retrieval configs is 150
  generations; behind a manual trigger plus a nightly schedule, never per push.
- The offline test suite (`tests/`) exists partly for this reason: tenant-isolation and
  ingest logic are verified against stubs, so CI on every push costs nothing.
