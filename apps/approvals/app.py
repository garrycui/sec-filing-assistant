"""Filing Watch approvals: where a human approves or rejects tier-2 actions.

Runs as a Databricks App. Reads pending requests through the SQL warehouse as the app's
service principal (SELECT only), writes the decision to Lakebase, then triggers the
executor job. The decision row records the signed-in person from the
X-Forwarded-Email header, which the Databricks Apps proxy sets after workspace login;
no agent identity can reach this page as a person.

Decisions are insert-only: the app's Postgres role has INSERT and SELECT on the
approvals table and no UPDATE, so a decision, once made, is the audit record.
"""

import json
import os
import uuid

import psycopg
import streamlit as st
from databricks.sdk import WorkspaceClient

FQ = os.environ.get("FW_FQ", "workspace.filing_watch")
w = WorkspaceClient()

st.set_page_config(page_title="Filing Watch approvals", layout="wide")


def sql(statement: str) -> list[dict]:
    r = w.statement_execution.execute_statement(
        statement=statement, warehouse_id=os.environ["DATABRICKS_WAREHOUSE_ID"], wait_timeout="50s")
    if not r.manifest or not r.manifest.schema:
        return []
    cols = [c.name for c in r.manifest.schema.columns]
    return [dict(zip(cols, row)) for row in (r.result.data_array or [])] if r.result else []


def pg():
    cred = w.database.generate_database_credential(
        request_id=str(uuid.uuid4()), instance_names=[os.environ.get("FW_LAKEBASE", "filing-watch-db")])
    return psycopg.connect(host=os.environ["PGHOST"], dbname=os.environ.get("PGDATABASE", "databricks_postgres"),
                           user=os.environ.get("PGUSER") or w.config.client_id,
                           password=cred.token, sslmode="require", autocommit=True)


user = st.context.headers.get("X-Forwarded-Email", "")
st.title("Filing Watch: approvals")
st.caption(f"Signed in as {user or 'unknown'}. Tier-2 actions wait here for a person.")

pending = sql(f"""
    SELECT r.request_id, r.mode, r.ticker, r.filing_id, r.action_type, r.params,
           to_json(r.evidence_ids) AS evidence_ids, a.reason, r.requested_at
    FROM {FQ}.action_requests r JOIN {FQ}.actions a ON a.request_id = r.request_id
    WHERE a.outcome = 'pending_approval' ORDER BY r.requested_at""")

if not pending:
    st.success("Nothing waiting for approval.")

for p in pending:
    ids = json.loads(p["evidence_ids"] or "[]")
    with st.container(border=True):
        st.subheader(f"{p['action_type']}  {p['ticker']}  ({p['filing_id']}, {p['mode']})")
        st.write(f"params: `{p['params']}`")
        if ids:
            quoted = ",".join("'" + i.replace("'", "") + "'" for i in ids)
            st.dataframe(sql(f"SELECT change_id, tag, value, prior_value, round(pct_change, 4) AS pct_change, "
                             f"magnitude, adverse FROM {FQ}.gold_quarterly_changes WHERE change_id IN ({quoted})"),
                         use_container_width=True)
        comment = st.text_input("comment", key=f"c_{p['request_id']}")
        approve, reject = st.columns(2)
        decision = None
        if approve.button("Approve", key=f"a_{p['request_id']}", type="primary", disabled="@" not in user):
            decision = "approved"
        if reject.button("Reject", key=f"r_{p['request_id']}", disabled="@" not in user):
            decision = "rejected"
        if decision:
            with pg() as conn, conn.cursor() as cur:
                cur.execute("INSERT INTO approvals (request_id, decision, decided_by, comment) "
                            "VALUES (%s, %s, %s, %s) ON CONFLICT (request_id) DO NOTHING",
                            (p["request_id"], decision, user, comment or None))
            w.jobs.run_now(job_id=int(os.environ["EXECUTOR_JOB_ID"]))
            st.info(f"{decision}; the executor job has been started.")

st.divider()
st.subheader("Recent outcomes")
st.dataframe(sql(f"""SELECT a.decided_at, a.mode, a.ticker, a.action_type, a.tier, a.outcome,
                            a.approved_by, a.reason
                     FROM {FQ}.actions a ORDER BY a.decided_at DESC LIMIT 50"""), use_container_width=True)
st.subheader("Watchlist")
st.dataframe(sql(f"SELECT * FROM {FQ}.watchlist ORDER BY ticker"), use_container_width=True)
