"""Every name Filing Watch creates, in one place.

Provisioning, the agent, the executor, the app and teardown all read these, so a rename
happens once and teardown can never miss something provisioning made.
"""

from __future__ import annotations

import os

CATALOG = os.environ.get("DATABRICKS_CATALOG", "workspace")
SCHEMA = os.environ.get("FILING_WATCH_SCHEMA", "filing_watch")
FQ = f"{CATALOG}.{SCHEMA}"

VOLUME = "raw"
VOLUME_PATH = f"/Volumes/{CATALOG}/{SCHEMA}/{VOLUME}"

# Pipeline-owned tables (Lakeflow Declarative Pipelines writes these; nothing else may).
BRONZE_FACTS = f"{FQ}.bronze_companyfacts"
BRONZE_CHUNKS = f"{FQ}.bronze_filing_chunks"
SILVER_FACTS = f"{FQ}.silver_facts"
SILVER_CHUNKS = f"{FQ}.silver_filing_chunks"
GOLD_CHANGES = f"{FQ}.gold_quarterly_changes"
GOLD_FILINGS = f"{FQ}.gold_filings"

# Business tables. Who may write each is the security model — see scripts/filing_watch.py GRANTS.
WATCHLIST = f"{FQ}.watchlist"              # executor writes
ACTION_REQUESTS = f"{FQ}.action_requests"  # agent writes (proposals only)
ACTIONS = f"{FQ}.actions"                  # executor writes (outcomes)
RESEARCH_NOTES = f"{FQ}.research_notes"    # executor writes
REVIEW_CASES = f"{FQ}.review_cases"        # executor writes
ALERT_DRAFTS = f"{FQ}.alert_drafts"        # executor writes
AGENT_RUNS = f"{FQ}.agent_runs"            # agent writes
EVAL_RESULTS = f"{FQ}.eval_results"        # operator writes

# UC functions — the agent's read tools.
FN_FILING_CHANGES = f"{FQ}.get_filing_changes"
FN_METRIC_HISTORY = f"{FQ}.get_metric_history"
FN_WATCHLIST_ENTRY = f"{FQ}.get_watchlist_entry"

VS_ENDPOINT = "filing-watch-vs"
VS_INDEX = f"{FQ}.filing_chunks_index"
EMBEDDING_ENDPOINT = "databricks-gte-large-en"

LAKEBASE_INSTANCE = "filing-watch-db"
LAKEBASE_DATABASE = "databricks_postgres"
APPROVALS_TABLE = "approvals"

APP_NAME = "filing-watch-approvals"
PIPELINE_NAME = "filing-watch-pipeline"
JOB_NAME = "filing-watch-daily"
EXECUTOR_JOB_NAME = "filing-watch-executor"
UC_MODEL = f"{FQ}.filing_watch_agent"
SECRET_SCOPE = "filing-watch"

AGENT_PRINCIPAL = "filing-agent"
EXECUTOR_PRINCIPAL = "filing-executor"

# Models. Risk runs on a different family on purpose: a reviewer that shares the
# author's model tends to find the same things obvious.
ANALYST_MODEL = os.environ.get("FW_ANALYST_MODEL", "databricks-gpt-oss-120b")
ACTION_MODEL = os.environ.get("FW_ACTION_MODEL", "databricks-gpt-oss-120b")
RISK_MODEL = os.environ.get("FW_RISK_MODEL", "databricks-qwen3-next-80b-a3b-instruct")
# Used when the Risk model's endpoint is unavailable. Still not the Analyst's family:
# falling back to gpt-oss would quietly turn the independent review into self-review.
RISK_FALLBACK_MODEL = os.environ.get("FW_RISK_FALLBACK_MODEL", "databricks-meta-llama-3-3-70b-instruct")

EXPERIMENT = os.environ.get("FW_EXPERIMENT", "/Shared/filing-watch")

MODES = ("live", "shadow", "eval")
