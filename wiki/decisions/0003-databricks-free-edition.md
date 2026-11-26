# 0003 — Databricks Free Edition, not the 14-day trial

**Date:** 2026-11-23 · **Status:** accepted

## Context
No existing Databricks account. Two free routes in:

| | Free Edition | AWS free trial (express setup) |
|---|---|---|
| Cost | free, no expiry | credits valid 14 days; the AWS Marketplace listing advertises $400 |
| Compute | serverless only, no custom clusters | full, scales to 50 DBU/hr |
| SQL warehouse | 1, fixed at 2X-Small | 1 per workspace |
| Unity Catalog | 1 metastore, 1 workspace | full |
| Account console / account APIs | no | yes |
| SSO / SCIM | no | yes |
| Underlying AWS charges | none | **you still pay AWS for resources it deploys** |
| When it ends | keeps working | assets deleted 60 days after the trial unless you add a card |

## Decision
Free Edition.

## Why
A 14-day clock is the wrong shape for evening work, and the trial still bills your own AWS
account for the resources it deploys — which collides with the under-$30/month target.
Free Edition's limits (serverless only, one 2X-Small warehouse, one metastore) are all
above what a text-to-SQL tool over a handful of Delta tables needs.

Note the Marketplace route is *not* the same as express setup: serverless compute for
notebooks, jobs and pipelines is unsupported on the Marketplace trial type.

## Consequences
- No account console or account-level API, so the Databricks *account* cannot be managed
  from Terraform. Workspace-level objects (catalogs, schemas, tables, grants) still can be,
  via the Databricks provider with a workspace PAT.
- No SSO/SCIM, so the identity-federation story stays architectural, not demonstrated.
- Free Edition is for non-commercial use and has a daily fair-use quota; exceeding it shuts
  compute down for the rest of the day. Fine for a lab — say so if asked.
- Limits change. Re-check the official limitations page before Phase 4.
