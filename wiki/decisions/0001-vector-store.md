# 0001 — Vector store: S3 Vectors, not OpenSearch Serverless

**Date:** 2026-11-23 · **Status:** accepted · **Availability confirmed:** 2026-11-23

## Context
Bedrock Knowledge Bases can back onto OpenSearch Serverless, Aurora PostgreSQL with
pgvector, Pinecone, Redis, or S3 Vectors.

Funding is a fixed $100 credit grant — see [0007](0007-credit-funded-cost-controls.md).
Any store with a monthly idle floor is spending the grant while the lab sits unused.

## Decision
S3 Vectors.

## Why
| Store | Idle floor | Verdict |
|---|---|---|
| OpenSearch Serverless | ~$345–350/mo (2 OCU minimum, zero traffic) | ❌ 3.5× the entire grant, per month |
| Aurora Serverless v2 + pgvector | ~$45/mo (0.5 ACU never scales to zero) | ❌ half the grant per quarter, idle |
| S3 Vectors | no idle floor; storage + per-query, single-digit $/mo at this size | ✅ |

S3 Vectors is generally available and supported as a Knowledge Base vector store.
Knowledge Bases themselves carry no separate fee — the store is the cost.

## Consequences
- **Slower retrieval.** Published benchmarks put S3 Vectors around 2.3s versus ~1.7s for
  OpenSearch on comparable workloads. Irrelevant at lab scale. Worth saying out loud in
  an interview that a latency-sensitive production tenant would reverse this decision,
  and that the reversal is a one-resource change because the retrieval interface is ours.
- **No hybrid search.** S3 Vectors is a pure vector store, so Knowledge Base `HYBRID`
  search (which needs a keyword index) is unavailable. `app/backend/retrieve.py` pins
  `SEMANTIC`. Phase 6 measures what that costs on exact-term queries — ticker symbols
  and dollar figures are where pure vector search is weakest.
- **Terraform surface is new.** S3 Vectors resources and the `S3_VECTORS` storage type
  landed in the AWS provider recently (reportedly v6.27.0), and sources disagree on
  exact argument names (`aws_s3vectors_vector_bucket`/`vector_bucket_name` vs
  `aws_s3vectors_bucket`/`bucket_name`). The config in
  `infra/terraform/02-knowledge-base/` uses the former. **`terraform plan` is the
  verification step** — an unknown-argument error means bump the provider and check the
  registry docs, not fall back to OpenSearch.
- **If S3 Vectors turns out unusable**, the fallback is *not* Aurora. In order of
  preference: Pinecone serverless free tier (external dependency, verify the tier is
  still free), or self-hosted retrieval in Lambda over `sqlite-vec` — the corpus is
  3 companies × ~10 sections, which fits in a Lambda layer and costs nothing.

See [costs.md](../costs.md).
