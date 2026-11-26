# Cost

**Funding: a fixed $100 AWS credit grant. No personal spend.** The lifetime number is
the constraint; the monthly number is a burn-rate limit. See
[0007](decisions/0007-credit-funded-cost-controls.md).

Runway target: ~$20/month → about 5 months.

## Controls, all in Phase 0 before anything else exists
| Control | Setting |
|---|---|
| Monthly burn budget | $20 — alerts at 50%, 80%, and forecast >100% |
| Lifetime grant budget | $100, `ANNUALLY` — alerts at 50% and 85% |
| IAM kill switch | at 85% of the grant, deny policy attached automatically |
| `include_credit` | **false** on both budgets |

`include_credit = false` is the one that is easy to get wrong: AWS Budgets defaults it
to true, nets credits off, and a credit-covered project reports ~$0 — so the budget
stays silent until the grant is gone. Tracking gross spend is the only way to see the
grant draining.

## Known traps

| Choice | Monthly floor | Verdict |
|---|---|---|
| OpenSearch Serverless as vector store | ~$345–350 (2 OCU minimum) | ❌ 3.5× the grant, per month |
| Aurora Serverless v2 + pgvector | ~$45 (0.5 ACU, never zero) | ❌ half the grant per quarter, idle |
| S3 Vectors | single-digit $ | ✅ chosen |
| NAT Gateway for Lambda egress | ~$33 + data | ❌ use interface VPC endpoints |
| Databricks Free Edition | $0, Databricks-hosted | ✅ chosen |
| Databricks 14-day AWS trial | Databricks free, **AWS resources billed to you** | ❌ eats the grant |

NAT Gateway is the one most people walk into: putting Lambda in a VPC "for security",
then adding a NAT so it can reach Bedrock, costs more than everything else here
combined. Interface VPC endpoints for Bedrock keep the traffic private *and* cheaper.

## Variable cost
Token spend dominates once eval runs start. A 50-question golden set across 3 retrieval
configurations is 150 generations per run. Put the eval behind a manual trigger plus a
nightly schedule — never on every push.

Per-push CI runs the **offline** suite only (`tests/`), which uses stub clients and
costs nothing. That split is deliberate.

## Idle cost of the current stack
S3 storage for a handful of filings, S3 Vectors storage for a few thousand vectors, one
CloudWatch log group with 30-day retention, one KMS key ($1/month). Call it low
single-digit dollars with nothing running.
