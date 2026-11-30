# 0011 — Filing Watch: agents that act, split by trust boundary, bounded by code

**Date:** 2026-11-30 · **Status:** accepted · **Code:** `filing_watch/`, `scripts/filing_watch.py`
· **Plan:** `docs/PLAN-2026-11-30-filing-watch-agents.md`

## Context

The Q&A app answers questions; nothing it decides changes anything. The next step was an
agent system that reads new filings, decides, and acts, built entirely on Databricks.
The hard part is not making agents act. It is making the worst thing they can do small,
checkable and reversible, because the agent that reads a filing reads text anyone can write.

## Decision

**Three LLM agents and a deterministic orchestrator (LangGraph).** Analyst (reads numbers and
filing text, writes findings), Risk (a different model family, reviews findings against the
cited rows and passages), Action (proposes actions through one tool). Every edge in the
graph is a plain function of state; models are called at exactly three points.

**Split by trust boundary.** Analyst is the only node that sees filing text. Action, the only
node with a tool that changes anything, sees ids, tags, numbers and enums assembled by code,
never filing text or Analyst prose.

**Severity comes from SQL, not a model.** `gold_quarterly_changes.magnitude` and `.adverse` are
computed in the pipeline. `filing_watch/policy.py` decides what an action may do by looking
up the magnitudes of the change ids it cites. A fully compromised agent still cannot flag a
company high-risk on a 3% move.

**Proposals and execution are different identities.** `filing-agent` can append to
`action_requests` and `agent_runs` and read what it needs; it cannot touch the watchlist or
record an outcome. `filing-executor` (code only, no model) re-evaluates every proposal with
data it fetched itself, applies tier 1, and applies tier 2 only when Lakebase holds a human
approval. Neither can do the other's job: `scripts/filing_watch.py verify` proves it.

**Tier 2 needs a person.** Approval rows are written by the Databricks App, as the signed-in
user, insert-only. The executor's Postgres role is SELECT-only; no agent identity has one.
An approval whose `decided_by` is not an email is refused.

**Shadow before live.** `mode` is on every row. Shadow runs every check and records
`would_execute`; only `live` changes the watchlist. The daily job defaults to shadow and its
schedule is created paused.

## What it uses, and why each

Lakeflow pipeline (bronze/silver/gold with expectations) · UC functions as read tools ·
Vector Search (filing text; replaces the Bedrock KB here, which the account's quota blocks)
· Agent Framework (`ResponsesAgent` + `agents.deploy`) · AI Gateway (guardrails on the model
that reads untrusted text; usage tracking, inference table and rate limit on the agent) ·
Lakebase (approval queue: transactional, row-level, the wrong job for a warehouse) ·
Databricks App (approvals UI) · Jobs (daily chain) · MLflow (traces, eval, production
monitoring) · AI/BI dashboard and Genie (the leadership view).

## Rejected

- **An LLM supervisor.** The flow is fixed; a model choosing the next step adds variance.
- **UC functions for actions.** UC SQL functions cannot write, and UC Python functions run
  sandboxed without network. Writes go through the executor, permissioned by grants.
- **One agent with all tools.** The reader of untrusted text would hold write access.
- **databricks-langchain.** Unresolvable on the local Python 3.14 toolchain. LangGraph needs
  no LangChain chat model; the OpenAI SDK against `/serving-endpoints` is Databricks'
  documented OpenAI-compatible path, and keeps the served dependencies to four packages.
- **Asset Bundles.** The production answer, but the CLI is not installed and the project
  provisions with SDK scripts. Noted as the upgrade.

## Guardrails that did not survive real data

AI Gateway's PII mask and input safety filter were turned on and then off, on evidence.
The PII filter read financial figures as SSNs and bank numbers and masked them; the safety
filter classed risk-factor text about war and cyberattacks as violent crime. A classifier
tuned for chat is the wrong control for public financial documents, and it was degrading
the evidence the whole design depends on. Output safety stays. Prompt injection is
contained by structure: the node that reads filing text cannot act.

## Honest limits

- The tier rules live in code inside the executor; grants bound which tables can change, not
  which values. A bug in `policy.py` is a bug in the guardrail, which is why it is pure and
  has its own tests.
- The agent's own Risk record is not trusted by the executor, so Risk review is a model-layer
  check only. The structural guarantee is the magnitude rule.
- Databricks now recommends Apps over Model Serving for new agent deployments. This uses
  Model Serving because it is where the Agent Framework's inference tables, review app and
  monitoring attach today.
