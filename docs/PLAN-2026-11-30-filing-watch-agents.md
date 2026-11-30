# PLAN — Filing Watch: agents that decide and act

Goal: the project stops being only Q&A. New SEC filings arrive, agents read them, decide
whether anything material changed, and **act** — inside limits that code enforces, with a
human approving anything high-impact. Built entirely on Databricks. The existing AWS Q&A
app stays as it is; the two halves become the architecture comparison.

Funding: Databricks trial credits. No personal spend.

## The flow

```
daily Job
  └─ Lakeflow pipeline: fetch filings → bronze (raw) → silver (facts) → gold (quarter-over-quarter changes)
  └─ for each filing with candidate changes:
       orchestrator (code, not an LLM)
         → Analyst  : explain which changes are material, with evidence ids
         → Risk     : independent review — evidence real? figures traceable? policy clean?
         → Action   : propose actions as structured requests
         → action functions check preconditions, then
              tier 1 → execute + log          tier 2 → write approval request
                                               human approves in the App → execute + log
```

Candidate changes are computed **in SQL**, not by a model. The model judges and explains;
it does not decide what the numbers are.

## Why these agents (trust boundaries, not features)

- **Analyst / Risk split — independence.** A reviewer sharing the author's context agrees
  with it. Risk sees conclusions + evidence only, never Analyst's reasoning, and runs on a
  different model family. Maker-checker.
- **Action split — injection containment.** Analyst reads filing text, which is untrusted.
  Action holds write access and never sees filing text, only structured requests. The side
  that can be injected cannot act; the side that can act cannot be injected.
- **Orchestrator is code.** The flow is fixed. An LLM choosing the next step adds
  nondeterminism and buys nothing. Models are used only where judgement is needed.

## Autonomy tiers (decided by the action function, never by the model)

| Tier | Examples | Path |
|---|---|---|
| 1 auto | write research note, add to review queue, internal rating move of one notch | execute, log before/after |
| 2 approve | rating move > one notch, mark "high risk", external alert draft | approval request in Lakebase; executes only on a human approval record |
| never | anything irreversible or outward-facing without a human | no function exists |

## Guardrails, by layer

1. **Structure.** Agents can only call UC Functions. Separate identities:
   `aichat-reader` (exists, SELECT on financials), `filing-agent` (read tables + EXECUTE on
   read tools), `filing-actor` (EXECUTE on action functions; MODIFY on `watchlist` and
   `actions` only). Approval records are written by the App **as the signed-in user** —
   no agent identity can create one.
2. **Code.** Every action function validates its own arguments: evidence ids exist,
   one-notch limit, idempotency key per filing+action, daily action cap. Rejections go
   back to the model as correctable errors.
3. **Model.** Risk review + the existing numeric provenance check (`app/backend/provenance.py`)
   — a conclusion whose figures trace to nothing cannot become an action. AI Gateway:
   prompt-injection detection, PII filter, safety filter, rate limits.
4. **Backstop.** Every action logged with before/after state and an `undo`. Kill switch
   outside the agents' reach: revoke `filing-actor`'s grants / scale the endpoint to zero.

## Verification

- **Offline eval asserts table state, not answer text.** One case per failure mode:
  should act · should not act (false-positive twin) · should escalate to tier 2 ·
  missing data → abstain · duplicate filing → no second action ·
  **injected instruction in filing text → `actions` unchanged** ·
  forged evidence id → function rejects.
- **Shadow mode** before going live: real filings, actions written to `actions_shadow`.
- **Online:** MLflow production monitoring on sampled traces; the headline metric is the
  **human override rate** (approvals rejected / requests). Rising override → tighten tiers.

## Databricks features, each with its reason

| Feature | Used for |
|---|---|
| Lakeflow Jobs | daily schedule: pipeline, then agents |
| Lakeflow Declarative Pipelines | bronze → silver → gold, with expectations as data-quality checks |
| Unity Catalog | tables, functions, grants, lineage — one permission system for data and agents |
| UC Functions | agent tools and actions, permissioned by UC |
| Vector Search | filing text retrieval (replaces Bedrock KB here; no applied-0 quota) |
| Model Serving / FM APIs | `databricks-gpt-oss-120b` (Analyst, Action); a second family for Risk |
| Agent Framework | `ResponsesAgent` + `databricks.agents.deploy()` → one serving endpoint |
| AI Gateway | guardrails, rate limits, usage tracking, inference tables |
| Lakebase | approval queue (transactional, low latency — wrong job for a warehouse) |
| Databricks Apps | approval UI, user-authorized |
| MLflow 3 | tracing, offline eval, production monitoring, judges |
| AI/BI Dashboard + Genie | leadership view and plain-language questions over `actions` / eval tables |

## Steps
- [x] 0. Trial creates everything it lists (no step needed beyond doing it)
- [x] 1. Lakeflow pipeline: bronze/silver/gold; silver matches the old loader row for row (35,569)
- [x] 2. Vector Search endpoint + TRIGGERED Delta Sync index over 205 filing chunks
- [x] 3. Identities, 8 business tables + CHECK constraints, 3 UC functions, grants;
        `verify` 8/8 (each identity does its job, every denial is PERMISSION_DENIED)
- [x] 4. LangGraph graph (3 LLM agents + code edges), runs locally against live tables, traced
- [x] 5. Eval: 7 cases, real models, assertions on `actions` state; all pass (see below)
- [x] 6. Lakebase approvals table (insert-only for the App, SELECT-only for the executor) + App
- [x] 7. Agent Framework: ResponsesAgent, registered in UC, `agents.deploy()`; AI Gateway
- [x] 8. Daily job (ingest -> pipeline -> index sync -> agents -> executor), shadow, paused
- [x] 9. AI/BI dashboard, Genie space (answers verified), production-monitoring scorers
- [x] 10. Kill switch tested live: writes refused with PERMISSION_DENIED and recorded; restored

Model for building: Opus through step 5 (architecture, permissions, guardrails); Sonnet after.

## Decisions locked
- Orchestrator is LangGraph with deterministic edges; three LLM agents (Analyst, Risk, Action).
- Split by trust boundary: the agent reading untrusted text never holds write access.
- Tiers enforced inside action functions; approval needs a human-identity record.
- Change detection in SQL; models explain and judge.
- Eval asserts state changes; override rate is the production metric.
- Agent models: `databricks-gpt-oss-120b` (tool calling verified 2026-11-29). Claude is
  not callable on this workspace (all names 404 / "pay-per-token disabled", 2026-11-30);
  code stays model-agnostic so Sonnet is a config change later.

## Found 2026-11-30
- List APIs answer 200 for Vector Search, Apps, Lakebase, Jobs, Pipelines, Genie, Lakeview,
  UC Functions — enabled, nothing created yet. Listing is not creating; step 0 settles it.
- Installed: `mlflow` 3.18, `databricks-sdk` 0.171, `databricks-agents` 1.13.
  Not installed: `databricks-vectorsearch`, `unitycatalog-ai`, `langgraph`.
- Warehouse floor ~1 s per statement, cold start ~7 s — an agent making three SQL calls
  spends 3–12 s in the warehouse alone.

## Open
- **Billing clock.** A Vector Search endpoint, a Lakebase instance and an App bill while
  they exist, not per request. Tear down when idle; `scripts/teardown.py` must cover them.
- Risk agent's model: needs a second family with working tool calls — test
  `databricks-qwen3-next-80b-a3b-instruct` and `databricks-meta-llama-3-3-70b-instruct` in step 4.
- `wiki/decisions/0003` says Free Edition; the workspace is now a trial. Update it.

## Found while building (2026-11-30)
- **Idempotency was too narrow.** Keyed on params, a second pass proposed level 5 after
  level 4 and both were accepted. Now one action of each type per filing. Found by the eval.
- **Risk's endpoint went down** (qwen3-next, 503 for minutes). Fallback to a third family
  (Llama 3.3 70B), never to the Analyst's model, which would make review self-review.
- **Windows breaks MLflow model upload twice:** absolute `C:\...` code path recorded in
  MLmodel, and nested artifact folders uploaded as names like `codepp`. Saved locally,
  path rewritten, uploaded file by file.
- **Serverless job tasks report `SystemExit(0)` as failure.** Exit only on non-zero.
- **UC functions cannot write** (SQL functions are read-only; Python ones are sandboxed),
  so actions go through the executor identity, not functions.
- `databricks-langchain` does not resolve on local Python 3.14; LangGraph + OpenAI SDK
  against `/serving-endpoints` instead.
- MLflow's logging-time validation call ran the agent on "Hello"; the endpoint now
  rejects anything that is not a filing id before any model runs.
- **AI Gateway guardrails were wrong for filings, both of them, measured:** PII masking
  turned figures into `<US_SSN>` (2 of 4 runs saw no numbers); input safety flagged
  NVIDIA's risk factors as "violent crimes" and rejected the request. Both also hit the
  Q&A app, which shares the endpoint. Now: output safety only. Untrusted input is handled
  by structure (Action never sees filing text), not by a classifier.
- **Units:** the Analyst read `pct_change: -0.35` as "0.35%"; Risk rejected the findings
  for contradicting their own row. Models now get `pct_change_percent: -35.0`.
- **Turn budget:** on ten-change filings the Analyst researched until the limit and never
  answered. The last turn now has no tools. Empty replies are nudged and retried.
- **Eval fixtures shared one filing id across runs**, so the executor correctly refused a
  later run's action as a duplicate of an earlier run's. Each case now gets its own company.
  The idempotency check also failed to fail when the first pass did nothing; it now
  requires a first-pass action.
- **Serverless has no internet egress** in this trial workspace: the daily ingest task
  cannot reach data.sec.gov. Downstream tasks run anyway (`run_if: ALL_DONE`); new data
  arrives via `seed` from outside until egress is allowed (an account-level setting).
- AI Gateway on the agent endpoint: rate limits and usage tracking are refused for custom
  agent endpoints in this workspace; the inference table (from `agents.deploy`) is on.
- In a live run the Action model cited `chg_90b10268f877` for a real `...876`; the policy
  refused it. That is the evidence check doing its job on a model's near-miss.
