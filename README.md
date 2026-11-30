# SEC Filing Assistant — AWS Bedrock + Databricks

A RAG assistant over real SEC 10-K filings, built to be explainable end to end rather
than feature-complete. One assistant, two data paths:

- **Narrative** → 10-K filings → Bedrock Knowledge Base on S3 Vectors → semantic retrieval
- **Numeric** → XBRL financial facts → Delta tables on Databricks → text-to-SQL

Both are exposed as **MCP tools**, so the same tool surface drives this app and any other
MCP client.

**Filing Watch** (`filing_watch/`) is the second half: agents that *act*. New filings flow
through a Lakeflow pipeline; a LangGraph graph of three agents (Analyst, Risk on a different
model family, Action) decides what the monitoring desk should do; a separate executor
identity applies it, with anything high-impact waiting for a person in a Databricks App.
Severity comes from SQL, not from a model, so even a fully injected agent can only choose
among actions the numbers justify. Built entirely on Databricks: Lakeflow, Unity Catalog
functions and grants, Vector Search, Agent Framework, AI Gateway, Lakebase, Apps, Jobs,
MLflow, AI/BI and Genie. Design: [decision 0011](wiki/decisions/0011-filing-watch-agents-that-act.md).

```
python -m scripts.filing_watch setup|seed|pipeline|functions|grants|vector|lakebase
python -m scripts.filing_watch deploy|gateway|jobs|app|observe
python -m scripts.filing_watch verify      # each identity does its job and nothing more
python -m evals.filing_watch_eval          # real models, assertions on table state
python -m scripts.filing_watch teardown    # dry run; --confirm deletes
```

## Status

| Piece | State |
|---|---|
| Knowledge Base on S3 Vectors | ✅ live — 205 documents from 6 filings, 0 failed |
| Retrieval + tenant isolation | ✅ verified against the live index |
| SQL guard + tenant CTE | ✅ verified against the live warehouse |
| MCP server, 3 tools | ✅ |
| Converse tool loop | ✅ live — cited answers over both data paths |
| Databricks text-to-SQL | ✅ live — 35,569 XBRL facts across 3 companies |
| Eval harness | ✅ 14 cases, 9 graders; full live run pending token budget |
| Bedrock Guardrails | ✅ live — input filters block, grounding scores only |
| Automated Reasoning | ✅ 33 compiled rules; proves violations and names them |
| Strands Evals (trajectory) | ✅ tool selection, tool parameters, decision rubric |
| MLflow judges (Databricks) | ✅ second opinion, different model and budget |
| Conversation memory | ✅ AgentCore, tenant bound into the actor id |
| Judge alignment | ✅ 14 hand-labelled answers; grounding fails, Guidelines holds |
| Observability | ✅ EMF metrics, MLflow traces, dashboard, 2 alarms |
| Retrieval quality | ✅ groundedness vs sufficiency splits the blame |
| Unity Catalog least privilege | ✅ read-only service principal; 7 live denial checks |
| CI | ✅ 170 offline tests on every push |
| Web client (React + FastAPI, SSE) | ✅ deployed — CloudFront + Lambda, streaming |

The whole flow runs: a question goes in, the model picks tools, and the answer comes
back with citations. A narrative question is answered from the filings, a numeric one
from SQL, and a request for another company is refused.

**Known gap:** the model grounds every figure in a tool result, then sometimes closes
with an unsourced causal claim. A prompt rule did not stop it. That is what the eval
harness is for, and it is the next thing to build.

## Three layers, in order of how much they are worth

1. **The interface.** The tenant is absent from every tool schema, and `facts` is a
   CTE filtered by a bound parameter. Nothing below this layer can reach another
   company's data, whatever the model is persuaded to do.
2. **The code.** Entitlement is checked before any model call. SQL is validated as a
   single bounded SELECT over one allowed relation.
3. **The guardrail.** Bedrock Guardrails on the way in (prompt-attack, denied topics)
   and on the way out (relevance blocks, grounding scores). This is the outermost and
   least load-bearing layer — it earns its place on the problems the first two do not
   touch, chiefly investment advice.

### What the grounding check actually does

Contextual grounding rewards literal overlap. Measured on this account:

| answer | grounding score |
|---|---|
| quotes the figure verbatim | 1.00 |
| same figure, unit reworded ($93.7B for $93,736M) | 0.22 |
| margin derived from two supported figures | 0.02 |
| verbatim figure + an unsourced causal sentence | 0.08 |

It does no arithmetic and does not follow a unit conversion, and this app converts
units and computes ratios on nearly every numeric answer. No threshold separates the
0.08 case we want to catch from the 0.22 and 0.02 cases that are correct. So grounding
is recorded, never enforced, and the real grounding verdict belongs to the eval
harness's judge — which is told that arithmetic over supported figures is supported.

## The two design decisions that matter

**Tenant identity never appears in a tool schema.** The MCP server reads it once at
startup from its process environment, which the orchestrator fills from the authenticated
session. The model is given `query`, `fiscal_year` and `section` — never a tenant. A
prompt injection can change *what* is asked, never *whose data* is searched, because the
capability is absent from the interface rather than discouraged by instructions.

**The model writes SQL but cannot name a table.** Its query may reference one relation,
`facts`, which is defined as a CTE already filtered to the session's tenant. Queries are
validated as single read-only SELECTs and bounded with an injected LIMIT. Same principle,
applied to the structured half.

## Run it

```powershell
pip install -r requirements.txt
aws login
```

Create everything (idempotent):

```powershell
python scripts/provision.py --budget-email you@example.com
```

Put the ids it prints into `.env`, then load the corpus:

```powershell
python scripts/fetch_corpus.py --years 2
```

```powershell
python scripts/ingest.py --bucket $env:DOCS_BUCKET
```

```powershell
python scripts/ops.py sync
```

Load the numeric half — XBRL facts into a Delta table (`--dry-run` first to see what
it would write, without touching the warehouse):

```powershell
python scripts/load_financials.py
```

Ask it something:

```powershell
python -m app.backend.orchestrator analyst-aapl AAPL "What are the biggest supply chain risks?"
```

Remove everything when you are done:

```powershell
python scripts/teardown.py --confirm
```

## Evals

Separate from the tests, because these spend money and the tests must not.

```powershell
python -m evals.run
```

Asking and grading are two steps. Every run saves its answers and the full tool trace
to `evals/runs/`, so improving a grader costs nothing to re-apply:

```powershell
python -m evals.run --grade-only evals/runs/<file>.json
```

Most checks are deterministic — a gold figure appears however the model writes it, no
other company's name reaches the answer *or any tool result*, the expected tool was
called. One is a judge: it reads the answer against the tool output and names any
sentence the output does not support. That is the check that catches the failure this
harness was built for.

A check that could not run is reported as SKIP, never as a pass. Running out of the
account's daily token budget is a skip; anything else Bedrock refuses is a failure.

## Deployed

    viewer ──> CloudFront ──┬── /api/*  ──> Lambda function URL  (OAC-signed)
                            └── /*      ──> S3 private bucket    (OAC-signed)

```powershell
python scripts/_bundle.py
```

```powershell
python scripts/deploy.py
```

One distribution, two origins, one domain — so no CORS in production, and neither
origin answers anything that did not come through CloudFront (both return 403 when
called directly).

Three things this cost finding out, all of them in the code as comments:

- **The SPA fallback swallows API errors.** Custom error responses are
  distribution-wide, not per-behaviour, so mapping 403 to `/index.html` turns an
  entitlement refusal into a working HTML page with a 200. The fallback is 404-only,
  and the bucket policy grants `s3:ListBucket` so S3 answers 404 rather than 403 for
  a missing key.
- **OAC does not hash a POST body.** CloudFront signs the request with whatever
  `x-amz-content-sha256` the viewer sent, so the browser computes its own body hash.
  Without it the function URL rejects every POST — and GET keeps working, so the
  deployment looks healthy until the first question.
- **Python Lambda cannot stream.** The Lambda Web Adapter runs the app as a real web
  server with the function URL in `RESPONSE_STREAM` mode. A conventional ASGI adapter
  would buffer the whole SSE stream and deliver it once the answer was already
  finished.

Remove it all with `python scripts/teardown.py --confirm` (dry run by default).

## Running it locally

Two processes.

```powershell
python -m uvicorn app.api.main:app --port 8000
```

```powershell
npm --prefix web run dev
```

It streams. A question takes several seconds and two or three tool calls, and the tool
loop is the interesting part — so each tool call, its result size, and both guardrail
verdicts appear as they happen, above the answer.

The principal picker is the demo affordance that makes isolation visible: switch from
`analyst-megacap` to `analyst-aapl` and the Microsoft tab disappears, because the tab
list comes from the entitlement table rather than from the client.

**One deliberate shortcut, confined to one function.** The principal arrives in an
`X-Principal` header, where a validated Cognito JWT belongs, so anyone can claim to be
`admin`. Everything downstream is already correct: the entitlement check runs
server-side on every request, the client's tenant choice is re-authorized before any
work starts, and the tenant still never reaches a tool schema. Replacing the header
with a verified claim changes `principal_of()` and nothing else.

## Tests

All offline — stub clients, no AWS calls, no spend. Safe on every push.

```powershell
python -m pytest tests -q
```

They pin the things that would hurt most if they silently stopped holding: no tool
exposes a tenant parameter, injection cannot change the tenant, an unentitled pairing
never spawns a process, and the SQL guard rejects anything that is not a bounded SELECT
over `facts`.

## Layout

```
app/backend/      bedrock client, retrieval, warehouse, entitlements, orchestrator
app/mcp_server/   the MCP server and its three tools
app/api/          FastAPI: session + streaming ask
filing_watch/     agents that act: policy, LangGraph graph, executor, ResponsesAgent
pipelines/        Lakeflow pipeline: raw volume -> bronze -> silver -> gold
jobs/             serverless job tasks: ingest, index sync, run agents, execute
apps/approvals/   Databricks App where a person approves tier-2 actions
web/              React client (Vite, TypeScript)
scripts/          provision, teardown, ops, corpus fetch, ingest, financials load
tests/            offline test suite
docs/             the working plan
wiki/             decisions, with the reasoning and what reversed
infra/            Terraform, kept for reference — provisioning is boto3 now
```

## Where the reasoning lives

[wiki/index.md](wiki/index.md) — every decision with its tradeoff, the open questions,
and the facts already verified so they are not re-litigated. Several decisions reversed
once the account was probed; the reversals are recorded rather than edited away.
