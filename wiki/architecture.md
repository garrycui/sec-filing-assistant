# Architecture

```
Browser (React, S3 + CloudFront)
   │  Cognito JWT
   ▼
API Gateway (HTTP API) ──► Lambda: orchestrator
                              │
         ┌────────────────────┼──────────────────────┐
         ▼                    ▼                      ▼
  Bedrock Guardrails    Anthropic SDK          MCP client
  (input + output)      (Mantle/Bedrock)            │
                                           ┌────────┴────────┐
                                        MCP server (Lambda + stdio)
                                        ├─ retrieve_filings   → Bedrock KB
                                        ├─ query_financials   → Databricks SQL
                                        └─ get_company        → DynamoDB
```

## Why this shape

**Two data paths, one assistant.** Narrative text goes through vector retrieval; numeric
facts go through SQL. Putting financial figures in a vector index gives confidently wrong
numbers — the retriever has no notion of arithmetic or completeness.

**Tools, not prompt glue.** Every capability is an MCP tool with a JSON schema.
Authorization lives *inside* the tool, never in the prompt — the model deciding to call
`query_financials` says nothing about whether the caller may read that data.

**Guardrails on both sides.** Input guardrail catches jailbreak and PII submission; output
guardrail runs Bedrock's contextual grounding check, so an ungrounded answer is caught
even when retrieval succeeded.

**Isolation in the signature, not the prompt.** `retrieve()` takes `tenant_id` as a
required positional argument and builds the metadata filter from it on every call, so no
code path reaches the vector store unscoped. The MCP tool schema exposes `query`,
`fiscal_year` and `section` to the model and never `tenant_id` — that comes from the
authenticated session. A prompt injection can therefore change *what* is asked, never
*whose data* is searched.

## Tool layer (Phase 3, as built)
The orchestrator spawns `app/mcp_server/server.py` as a **stdio child process**, with the
session's principal and tenant in its environment, then converts the tools the server
advertises into Anthropic tool definitions with `async_mcp_tool` and runs
`beta.messages.tool_runner` with `max_iterations=8`.

Tools advertised, and the parameters the model can set:

| Tool | Model-settable parameters |
|---|---|
| `retrieve_filings` | `query`, `fiscal_year`, `section` |
| `get_company` | *(none)* |
| `query_financials` | `metric`, `fiscal_year` — Phase 4 stub |

No tool takes a tenant. See [0008](decisions/0008-tenant-in-env-not-tool-args.md).

Tool results are written to steer the model rather than merely report: an unknown
`section` returns the valid list so the call is correctable, an empty result set says so
in words (a bare empty string reads as a malfunction), and the `query_financials` stub
explicitly tells the model not to estimate the number from narrative text.

## Retrieval shape (Phase 2, as built)
Documents are pre-split on 10-K Item boundaries by `scripts/ingest.py`, so the Knowledge
Base's fixed-size chunker subdivides *within* a section and can never merge Risk Factors
with MD&A. Search is `SEMANTIC` only — S3 Vectors is vector-only, so hybrid keyword
search is unavailable, which Phase 6 measures on exact-term queries.

## Request flow (Phase 3 onward)
1. Cognito-authenticated request hits API Gateway.
2. Orchestrator Lambda applies the input guardrail.
3. Orchestrator calls Claude with the MCP tool list.
4. Model picks tools; each tool re-checks the caller's entitlements, then runs.
5. Retrieval results are injected as `document` blocks with citations enabled.
6. Output guardrail scores grounding; low score → the answer is replaced with a refusal.
7. Prompt, tools called, token usage, guardrail verdict all logged to CloudWatch.
