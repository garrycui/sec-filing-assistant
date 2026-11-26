# PLAN — get it actually running

Goal: one question in, one cited answer out, on real AWS. Everything else waits.

Funding: $100 AWS credit. No personal spend.

## The account (discovered 2026-11-23, corrects earlier assumptions)
Not a personal AWS account. A **Console Dot Dream** sandbox: $100 vendor credits,
**170 days** remaining, account `<sandbox-account-id>` inside org `<org-id>` whose
management account is `<org-management-account-id>`.

We sign in as `assumed-role/AccountFullAccessRole` — not root, no IAM user needed.
Organizations reads are denied from here, so the SCPs cannot be inspected or changed.

**The SCPs are region-scoped, and that is the whole story.** In `us-east-1`,
`s3vectors`, Bedrock Knowledge Base actions, `aoss` and `textract` are explicitly
denied. In **`us-east-2` they are all permitted**. The sandbox is bound to us-east-2.
Nothing needs to be loosened; the project just moves region. Allowed either way:
`iam:CreateRole`, S3, KMS, CloudWatch Logs, Bedrock inference.

## Steps
- [x] 1. Identity confirmed: assumed role in a vendor sandbox, not root
- [x] 2. `aws login` done, `botocore[crt]` installed (its credentials need it)
- [x] 2b. Region switched to us-east-2 across code and Terraform
- [ ] 3. Submit the Bedrock **Anthropic use case details form** (us-east-2) — blocks all inference
- [x] 4. Provisioned with boto3 instead of Terraform (budget, bucket, S3 Vectors, KB)
- [x] 5. 6 filings fetched → 205 documents → indexed, 0 failed → retrieval verified live
- [ ] 6. `orchestrator.py` returns a cited answer — blocked on the use case form
- [ ] 7. Databricks warehouse connected and `query_financials` answering

## Then (not now)
Guardrails + injection tests · eval + CI gate · Databricks text-to-SQL · React frontend

## Decisions locked
- `aws login` over `aws configure` — temporary auto-refreshing credentials, no long-lived
  access keys on disk. CLI v2.33 supports it.
- Terraform stays, for `destroy` alone. Multi-cloud (its original reason) is gone.
- boto3 for operations, not infrastructure: ingestion jobs, sync status, logging toggles.
  Those are actions, not resources — putting them in Terraform desyncs state from reality.
- CloudFormation skipped. Direct Terraform substitute, redundant once Terraform is known.
- Phase ceremony dropped (was 8, now 3 real milestones).

## Open
- Terraform S3 Vectors argument names unverified → `plan` on 02-knowledge-base settles it.
- Kill switch targets IAM roles; the session role is `AccountFullAccessRole`, but the SCP
  may block attaching policies to it. Test before relying on it.
- The $100 is **vendor** credit, not an AWS credit grant. AWS Budgets may not see it at
  all, which would make `include_credit = false` moot. Check against the vendor's own
  usage display rather than trusting Budgets alone.
- 170-day clock. Anything meant to outlive that needs to be reproducible from this repo —
  which is the argument for keeping Terraform.
