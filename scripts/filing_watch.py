"""Provision, run and inspect Filing Watch on Databricks. Every step is idempotent.

    python -m scripts.filing_watch setup        # schema, volume, tables, identities, secrets, code
    python -m scripts.filing_watch seed         # first data: companyfacts + filing text -> volume
    python -m scripts.filing_watch pipeline     # create/refresh the Lakeflow pipeline, wait
    python -m scripts.filing_watch functions    # UC functions (the agents' read tools)
    python -m scripts.filing_watch grants       # least-privilege grants for each identity
    python -m scripts.filing_watch vector       # Vector Search endpoint + index, sync
    python -m scripts.filing_watch lakebase     # approvals database + roles
    python -m scripts.filing_watch deploy       # log the agent, register in UC, serve it
    python -m scripts.filing_watch gateway      # AI Gateway on the endpoints
    python -m scripts.filing_watch app          # approvals App
    python -m scripts.filing_watch jobs         # daily job + executor job
    python -m scripts.filing_watch observe      # dashboard, Genie space, production monitoring
    python -m scripts.filing_watch verify       # prove each identity can do its job and no more
    python -m scripts.filing_watch kill|unkill  # the kill switch
    python -m scripts.filing_watch undo --action act_...   # reverse one executed action
    python -m scripts.filing_watch status
    python -m scripts.filing_watch teardown [--confirm]

Uses DATABRICKS_ADMIN_TOKEN: this is the operator's tool. The tokens it mints for the two
service principals go to .env (gitignored) and to a secret scope, and are never printed.

Why an SDK script and not Asset Bundles: the Databricks CLI is not installed here and the
rest of the project provisions with SDK scripts (decision 0011). The production upgrade is
a `databricks.yml` bundle covering the pipeline, jobs, app and model serving.
"""

from __future__ import annotations

import argparse
import io
import json
import os
import re
import sys
import time
from pathlib import Path

from dotenv import dotenv_values

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
ENV_FILE = ROOT / ".env"
sys.stdout.reconfigure(encoding="utf-8", errors="replace")

from filing_watch import config  # noqa: E402

ENV = dotenv_values(ENV_FILE)
for _k, _v in ENV.items():
    os.environ.setdefault(_k, _v or "")

TOKEN_LIFETIME = 90 * 24 * 3600


def log(step: str, detail: str = "") -> None:
    print(f"  {step:<24} {detail}", flush=True)


def admin():
    from databricks.sdk import WorkspaceClient

    token = ENV.get("DATABRICKS_ADMIN_TOKEN")
    if not token:
        raise SystemExit("DATABRICKS_ADMIN_TOKEN must be set in .env")
    return WorkspaceClient(host=_host(), token=token, auth_type="pat")


def _host() -> str:
    return "https://" + ENV["DATABRICKS_HOST"].replace("https://", "").rstrip("/")


def warehouse_id() -> str:
    return re.search(r"/warehouses/([0-9a-f]+)", ENV["DATABRICKS_HTTP_PATH"]).group(1)


def sql(w, statement: str, params: dict | None = None) -> list[dict]:
    from databricks.sdk.service.sql import StatementParameterListItem, StatementState

    items = [StatementParameterListItem(name=k, value=str(v)) for k, v in (params or {}).items()]
    r = w.statement_execution.execute_statement(
        statement=statement, warehouse_id=warehouse_id(), parameters=items, wait_timeout="50s")
    while r.status.state in (StatementState.PENDING, StatementState.RUNNING):
        time.sleep(1)
        r = w.statement_execution.get_statement(r.statement_id)
    if r.status.state != StatementState.SUCCEEDED:
        raise RuntimeError(f"{statement[:80]}... -> {r.status.error.message if r.status.error else r.status.state}")
    if not r.manifest or not r.manifest.schema or not r.manifest.schema.columns:
        return []
    cols = [c.name for c in r.manifest.schema.columns]
    return [dict(zip(cols, row)) for row in ((r.result.data_array if r.result else None) or [])]


def me(w) -> str:
    return w.current_user.me().user_name


def code_root(w) -> str:
    return f"/Workspace/Users/{me(w)}/filing-watch"


# ------------------------------------------------------------------ setup

BUSINESS_DDL = [
    f"""CREATE TABLE IF NOT EXISTS {config.WATCHLIST} (
        ticker STRING NOT NULL, monitoring_level INT NOT NULL, high_risk BOOLEAN NOT NULL,
        updated_at TIMESTAMP, updated_by_request STRING)""",
    f"""CREATE TABLE IF NOT EXISTS {config.ACTION_REQUESTS} (
        request_id STRING NOT NULL, run_id STRING, mode STRING NOT NULL, filing_id STRING,
        ticker STRING, action_type STRING, params STRING, evidence_ids ARRAY<STRING>, tier INT,
        idempotency_key STRING, note_body STRING, proposed_by STRING, requested_at TIMESTAMP)""",
    f"""CREATE TABLE IF NOT EXISTS {config.ACTIONS} (
        action_id STRING NOT NULL, request_id STRING NOT NULL, mode STRING, action_type STRING,
        ticker STRING, tier INT, outcome STRING, reason STRING, checks STRING,
        approved_by STRING, before_state STRING, after_state STRING, executed_by STRING,
        decided_at TIMESTAMP)""",
    f"""CREATE TABLE IF NOT EXISTS {config.RESEARCH_NOTES} (
        request_id STRING, ticker STRING, filing_id STRING, body STRING, status STRING,
        created_at TIMESTAMP)""",
    f"""CREATE TABLE IF NOT EXISTS {config.REVIEW_CASES} (
        request_id STRING, ticker STRING, filing_id STRING, priority STRING, status STRING,
        created_at TIMESTAMP)""",
    f"""CREATE TABLE IF NOT EXISTS {config.ALERT_DRAFTS} (
        request_id STRING, ticker STRING, filing_id STRING, body STRING, status STRING,
        created_at TIMESTAMP)""",
    f"""CREATE TABLE IF NOT EXISTS {config.AGENT_RUNS} (
        run_id STRING NOT NULL, filing_id STRING, ticker STRING, mode STRING, status STRING,
        findings STRING, risk_review STRING, approved_change_ids ARRAY<STRING>, proposals STRING,
        tokens BIGINT, error STRING, started_at STRING, finished_at TIMESTAMP)""",
    f"""CREATE TABLE IF NOT EXISTS {config.EVAL_RESULTS} (
        eval_id STRING, case_id STRING, check_name STRING, passed BOOLEAN, detail STRING,
        analyst_model STRING, risk_model STRING, action_model STRING, tokens BIGINT,
        at TIMESTAMP)""",
]


# Delta CHECK constraints are added after creation; the engine then rejects any write that
# violates them, whoever the writer is. A watchlist level of 9 cannot exist.
CONSTRAINTS = [
    (config.WATCHLIST, "level_range", "monitoring_level BETWEEN 1 AND 5"),
    (config.ACTION_REQUESTS, "mode_known", "mode IN ('live','shadow','eval')"),
    (config.ACTION_REQUESTS, "tier_known", "tier IN (1, 2)"),
]


def ensure_principal(w, name: str):
    from databricks.sdk.service import iam

    for sp in w.service_principals.list(filter=f'displayName eq "{name}"'):
        log("principal", f"{name} exists")
        return sp
    sp = w.service_principals.create(
        display_name=name, active=True,
        entitlements=[iam.ComplexValue(value="workspace-access"),
                      iam.ComplexValue(value="databricks-sql-access")])
    log("principal", f"created {name}")
    return sp


def mint(w, sp, comment: str) -> str:
    from databricks.sdk.service import iam

    w.permissions.update("authorization", "tokens", access_control_list=[
        iam.AccessControlRequest(service_principal_name=sp.application_id,
                                 permission_level=iam.PermissionLevel.CAN_USE)])
    return w.token_management.create_obo_token(
        application_id=sp.application_id, comment=comment,
        lifetime_seconds=TOKEN_LIFETIME).token_value


def write_env(key: str, value: str) -> None:
    text = ENV_FILE.read_text(encoding="utf-8")
    line = f"{key}={value}"
    if re.search(rf"^{key}=.*$", text, re.M):
        text = re.sub(rf"^{key}=.*$", line, text, count=1, flags=re.M)
    else:
        text = text.rstrip("\n") + f"\n{line}\n"
    ENV_FILE.write_text(text, encoding="utf-8")
    ENV[key] = value
    log("env", f"{key} written to .env ({len(value)} chars, not printed)")


def ensure_scope(w) -> None:
    if not any(s.name == config.SECRET_SCOPE for s in w.secrets.list_scopes()):
        w.secrets.create_scope(scope=config.SECRET_SCOPE)
        log("secret scope", f"created {config.SECRET_SCOPE}")


def upload_code(w) -> str:
    """The workspace copy of the code the pipeline and jobs import."""
    from databricks.sdk.service.workspace import ImportFormat

    root = code_root(w)
    files = [*sorted((ROOT / "filing_watch").glob("*.py")),
             ROOT / "app/__init__.py", ROOT / "app/backend/__init__.py",
             ROOT / "app/backend/provenance.py",
             ROOT / "pipelines/filing_watch_pipeline.py",
             *sorted((ROOT / "jobs").glob("*.py"))]
    for path in files:
        rel = path.relative_to(ROOT).as_posix()
        target = f"{root}/{rel}"
        w.workspace.mkdirs(target.rsplit("/", 1)[0])
        w.workspace.upload(target, io.BytesIO(path.read_bytes()), format=ImportFormat.AUTO,
                           overwrite=True)
    log("code", f"{len(files)} files -> {root}")
    return root


def setup(w) -> None:
    from databricks.sdk.service.catalog import VolumeType

    sql(w, f"CREATE SCHEMA IF NOT EXISTS {config.FQ} COMMENT 'Filing Watch: agents that act'")
    log("schema", config.FQ)
    if not any(v.name == config.VOLUME for v in w.volumes.list(config.CATALOG, config.SCHEMA)):
        w.volumes.create(config.CATALOG, config.SCHEMA, config.VOLUME, VolumeType.MANAGED)
    log("volume", config.VOLUME_PATH)
    for ddl in BUSINESS_DDL:
        sql(w, ddl)
    log("tables", f"{len(BUSINESS_DDL)} business tables")
    for table, name, expr in CONSTRAINTS:
        try:
            sql(w, f"ALTER TABLE {table} ADD CONSTRAINT {name} CHECK ({expr})")
        except RuntimeError as e:
            if "already exists" not in str(e).lower():
                raise
    log("constraints", f"{len(CONSTRAINTS)} CHECK constraints")
    # Every covered company starts at level 2 ("normal attention").
    sql(w, f"MERGE INTO {config.WATCHLIST} t USING (SELECT explode(array('AAPL','MSFT','NVDA')) AS ticker) s "
           "ON t.ticker = s.ticker WHEN NOT MATCHED THEN INSERT (ticker, monitoring_level, high_risk, "
           "updated_at, updated_by_request) VALUES (s.ticker, 2, false, current_timestamp(), 'seed')")
    log("watchlist", "seeded at level 2")

    ensure_scope(w)
    for name, key, env_key in [(config.AGENT_PRINCIPAL, "agent_token", "FW_AGENT_TOKEN"),
                               (config.EXECUTOR_PRINCIPAL, "executor_token", "FW_EXECUTOR_TOKEN")]:
        sp = ensure_principal(w, name)
        if not ENV.get(env_key):
            token = mint(w, sp, f"{name} (filing watch)")
            write_env(env_key, token)
            w.secrets.put_secret(config.SECRET_SCOPE, key, string_value=token)
            log("secret", f"{config.SECRET_SCOPE}/{key}")
    contact = ENV.get("SEC_CONTACT")
    if contact:
        w.secrets.put_secret(config.SECRET_SCOPE, "edgar_contact", string_value=contact)
        log("secret", f"{config.SECRET_SCOPE}/edgar_contact")
    upload_code(w)


# ------------------------------------------------------------------ seed data


def seed(w) -> None:
    import datetime as dt

    from filing_watch import xbrl

    contact = ENV.get("SEC_CONTACT") or sys.exit("SEC_CONTACT must be set in .env")
    day = dt.date.today().isoformat()
    for ticker, (cik, _) in xbrl.COMPANIES.items():
        payload = json.dumps(xbrl.fetch(cik, contact)).encode()
        w.files.upload(f"{config.VOLUME_PATH}/companyfacts/{day}/{ticker}.json",
                       io.BytesIO(payload), overwrite=True)
        log("companyfacts", f"{ticker}: {len(payload):,} bytes")

    by_file: dict[str, list[str]] = {}
    for meta in sorted((ROOT / "corpus/processed/filings").rglob("*.metadata.json")):
        attrs = json.loads(meta.read_text(encoding="utf-8"))["metadataAttributes"]
        text_path = Path(str(meta)[: -len(".metadata.json")])
        chunk_id = f"{attrs['tenant_id']}-{attrs['fiscal_year']}-{text_path.stem}"
        rec = {"chunk_id": chunk_id, "ticker": attrs["tenant_id"],
               "fiscal_year": int(attrs["fiscal_year"]), "item": attrs.get("item"),
               "section": attrs.get("section"), "doc_type": attrs.get("doc_type"),
               "text": text_path.read_text(encoding="utf-8")}
        by_file.setdefault(f"{attrs['tenant_id']}-{attrs['fiscal_year']}", []).append(json.dumps(rec))
    for name, lines in by_file.items():
        w.files.upload(f"{config.VOLUME_PATH}/chunks/{name}.jsonl",
                       io.BytesIO("\n".join(lines).encode()), overwrite=True)
    log("chunks", f"{sum(map(len, by_file.values()))} chunks in {len(by_file)} files")


# ------------------------------------------------------------------ pipeline


def find_pipeline(w):
    for p in w.pipelines.list_pipelines(filter=f"name LIKE '{config.PIPELINE_NAME}'"):
        return p
    return None


def pipeline(w, wait: bool = True) -> str:
    from databricks.sdk.service import pipelines as pl

    root = code_root(w)
    spec = dict(
        name=config.PIPELINE_NAME, catalog=config.CATALOG, schema=config.SCHEMA,
        serverless=True, photon=True, channel="CURRENT", continuous=False,
        root_path=root,
        libraries=[pl.PipelineLibrary(file=pl.FileLibrary(path=f"{root}/pipelines/filing_watch_pipeline.py"))],
        configuration={"fw.volume": config.VOLUME_PATH, "fw.root": root},
    )
    existing = find_pipeline(w)
    if existing:
        w.pipelines.update(pipeline_id=existing.pipeline_id, **spec)
        pid = existing.pipeline_id
        log("pipeline", f"updated {pid}")
    else:
        pid = w.pipelines.create(**spec).pipeline_id
        log("pipeline", f"created {pid}")
    update = w.pipelines.start_update(pipeline_id=pid).update_id
    log("pipeline run", f"update {update} started")
    if wait:
        while True:
            u = w.pipelines.get_update(pipeline_id=pid, update_id=update).update
            state = u.state.value if u.state else "?"
            if state in ("COMPLETED", "FAILED", "CANCELED"):
                log("pipeline run", state)
                if state != "COMPLETED":
                    for ev in w.pipelines.list_pipeline_events(pipeline_id=pid, max_results=30):
                        if ev.level and ev.level.value == "ERROR":
                            print("   ", (ev.message or "")[:400])
                            if ev.error and ev.error.exceptions:
                                print("   ", (ev.error.exceptions[0].message or "")[:1500])
                    raise SystemExit(1)
                break
            time.sleep(15)
    return pid


# ------------------------------------------------------------------ UC functions

FUNCTIONS = [
    f"""CREATE OR REPLACE FUNCTION {config.FN_FILING_CHANGES}(filing STRING COMMENT 'filing id, e.g. AAPL-2026-Q3')
    RETURNS TABLE (change_id STRING, filing_id STRING, ticker STRING, fiscal_year INT, fiscal_period STRING,
                   tag STRING, label STRING, unit STRING, value DOUBLE, prior_value DOUBLE,
                   pct_change DOUBLE, magnitude STRING, adverse BOOLEAN)
    COMMENT 'Year-over-year changes of key metrics in one filing, with computed magnitude.'
    RETURN SELECT change_id, filing_id, ticker, fiscal_year, fiscal_period, tag, label, unit, value,
                  prior_value, pct_change, magnitude, adverse
           FROM {config.GOLD_CHANGES} WHERE filing_id = filing""",
    f"""CREATE OR REPLACE FUNCTION {config.FN_METRIC_HISTORY}(t STRING COMMENT 'ticker', metric STRING COMMENT 'XBRL tag')
    RETURNS TABLE (fiscal_year INT, fiscal_period STRING, value DOUBLE, unit STRING, end_date DATE)
    COMMENT 'The last 12 reported values of one metric for one company.'
    RETURN SELECT fiscal_year, fiscal_period, value, unit, end_date FROM {config.SILVER_FACTS}
           WHERE ticker = t AND tag = metric ORDER BY end_date DESC LIMIT 12""",
    f"""CREATE OR REPLACE FUNCTION {config.FN_WATCHLIST_ENTRY}(t STRING COMMENT 'ticker')
    RETURNS TABLE (ticker STRING, monitoring_level INT, high_risk BOOLEAN)
    COMMENT 'Current watchlist state for one company.'
    RETURN SELECT ticker, monitoring_level, high_risk FROM {config.WATCHLIST} WHERE ticker = t""",
]


def functions(w) -> None:
    for f in FUNCTIONS:
        sql(w, f)
    log("functions", ", ".join(x.split("(")[0].split()[-1] for x in FUNCTIONS))


# ------------------------------------------------------------------ grants

AGENT_GRANTS = {
    ("TABLE", config.GOLD_FILINGS): ["SELECT"],
    ("TABLE", config.GOLD_CHANGES): ["SELECT"],
    ("TABLE", config.SILVER_FACTS): ["SELECT"],
    ("TABLE", config.WATCHLIST): ["SELECT"],
    ("TABLE", config.ACTIONS): ["SELECT"],
    ("TABLE", config.ACTION_REQUESTS): ["SELECT", "MODIFY"],
    ("TABLE", config.AGENT_RUNS): ["SELECT", "MODIFY"],
    ("FUNCTION", config.FN_FILING_CHANGES): ["EXECUTE"],
    ("FUNCTION", config.FN_METRIC_HISTORY): ["EXECUTE"],
    ("FUNCTION", config.FN_WATCHLIST_ENTRY): ["EXECUTE"],
}
EXECUTOR_GRANTS = {
    ("TABLE", config.GOLD_FILINGS): ["SELECT"],
    ("TABLE", config.GOLD_CHANGES): ["SELECT"],
    ("TABLE", config.ACTION_REQUESTS): ["SELECT"],
    ("TABLE", config.ACTIONS): ["SELECT", "MODIFY"],
    ("TABLE", config.WATCHLIST): ["SELECT", "MODIFY"],
    ("TABLE", config.RESEARCH_NOTES): ["SELECT", "MODIFY"],
    ("TABLE", config.REVIEW_CASES): ["SELECT", "MODIFY"],
    ("TABLE", config.ALERT_DRAFTS): ["SELECT", "MODIFY"],
    ("FUNCTION", config.FN_FILING_CHANGES): ["EXECUTE"],
    ("FUNCTION", config.FN_WATCHLIST_ENTRY): ["EXECUTE"],
}
APP_GRANTS = {
    ("TABLE", config.ACTION_REQUESTS): ["SELECT"],
    ("TABLE", config.ACTIONS): ["SELECT"],
    ("TABLE", config.GOLD_CHANGES): ["SELECT"],
    ("TABLE", config.WATCHLIST): ["SELECT"],
    ("TABLE", config.ALERT_DRAFTS): ["SELECT"],
    ("TABLE", config.RESEARCH_NOTES): ["SELECT"],
}


def principal_id(w, name: str) -> str:
    for sp in w.service_principals.list(filter=f'displayName eq "{name}"'):
        return sp.application_id
    raise SystemExit(f"service principal {name} not found; run setup")


def grant_set(w, principal: str, grants: dict, label: str) -> None:
    from databricks.sdk.service import catalog, iam

    w.grants.update("catalog", config.CATALOG, changes=[
        catalog.PermissionsChange(principal=principal, add=[catalog.Privilege.USE_CATALOG])])
    w.grants.update("schema", config.FQ, changes=[
        catalog.PermissionsChange(principal=principal, add=[catalog.Privilege.USE_SCHEMA])])
    for (kind, name), privs in grants.items():
        w.grants.update(kind.lower(), name, changes=[catalog.PermissionsChange(
            principal=principal, add=[catalog.Privilege(p) for p in privs])])
    w.permissions.update("warehouses", warehouse_id(), access_control_list=[
        iam.AccessControlRequest(service_principal_name=principal,
                                 permission_level=iam.PermissionLevel.CAN_USE)])
    log("grants", f"{label}: {len(grants)} securables + warehouse CAN_USE")


def grants(w) -> None:
    grant_set(w, principal_id(w, config.AGENT_PRINCIPAL), AGENT_GRANTS, config.AGENT_PRINCIPAL)
    grant_set(w, principal_id(w, config.EXECUTOR_PRINCIPAL), EXECUTOR_GRANTS, config.EXECUTOR_PRINCIPAL)


# ------------------------------------------------------------------ vector search


def vector(w) -> None:
    from databricks.sdk.service import catalog
    from databricks.sdk.service import vectorsearch as vs

    names = [e.name for e in w.vector_search_endpoints.list_endpoints()]
    if config.VS_ENDPOINT not in names:
        log("vs endpoint", f"creating {config.VS_ENDPOINT} (takes several minutes)")
        w.vector_search_endpoints.create_endpoint_and_wait(
            name=config.VS_ENDPOINT, endpoint_type=vs.EndpointType.STANDARD)
    log("vs endpoint", f"{config.VS_ENDPOINT} online")
    try:
        w.vector_search_indexes.get_index(config.VS_INDEX)
        w.vector_search_indexes.sync_index(config.VS_INDEX)
        log("vs index", f"{config.VS_INDEX} exists, sync triggered")
    except Exception as e:
        if "does not exist" not in str(e).lower() and "not found" not in str(e).lower():
            raise
        w.vector_search_indexes.create_index(
            name=config.VS_INDEX, endpoint_name=config.VS_ENDPOINT, primary_key="chunk_id",
            index_type=vs.VectorIndexType.DELTA_SYNC,
            delta_sync_index_spec=vs.DeltaSyncVectorIndexSpecRequest(
                source_table=config.SILVER_CHUNKS, pipeline_type=vs.PipelineType.TRIGGERED,
                columns_to_sync=["chunk_id", "ticker", "fiscal_year", "section", "text"],
                embedding_source_columns=[vs.EmbeddingSourceColumn(
                    name="text", embedding_model_endpoint_name=config.EMBEDDING_ENDPOINT)]))
        log("vs index", f"created {config.VS_INDEX}")
    for _ in range(80):
        idx = w.vector_search_indexes.get_index(config.VS_INDEX)
        st = idx.status
        if st and st.ready:
            log("vs index", f"ready, {st.indexed_row_count} rows")
            break
        time.sleep(15)
    else:
        log("vs index", f"not ready yet: {st.message if st else '?'}")
    agent = principal_id(w, config.AGENT_PRINCIPAL)
    w.grants.update("table", config.VS_INDEX, changes=[catalog.PermissionsChange(
        principal=agent, add=[catalog.Privilege.SELECT])])
    log("grant", f"{config.AGENT_PRINCIPAL}: SELECT on the index")


# ------------------------------------------------------------------ lakebase


def pg_connect(w):
    import uuid

    import psycopg

    inst = w.database.get_database_instance(config.LAKEBASE_INSTANCE)
    cred = w.database.generate_database_credential(
        request_id=str(uuid.uuid4()), instance_names=[config.LAKEBASE_INSTANCE])
    return psycopg.connect(host=inst.read_write_dns, dbname=config.LAKEBASE_DATABASE,
                           user=me(w), password=cred.token, sslmode="require", autocommit=True)


def ensure_pg_role(w, application_id: str) -> None:
    from databricks.sdk.service import database as db

    existing = {r.name for r in w.database.list_database_instance_roles(config.LAKEBASE_INSTANCE)}
    if application_id not in existing:
        w.database.create_database_instance_role(
            config.LAKEBASE_INSTANCE, db.DatabaseInstanceRole(
                name=application_id, identity_type=db.DatabaseInstanceRoleIdentityType.SERVICE_PRINCIPAL))


def lakebase(w) -> None:
    from databricks.sdk.service import database as db

    try:
        inst = w.database.get_database_instance(config.LAKEBASE_INSTANCE)
        log("lakebase", f"{config.LAKEBASE_INSTANCE} exists ({inst.state.value if inst.state else '?'})")
    except Exception:
        log("lakebase", f"creating {config.LAKEBASE_INSTANCE} CU_1 (several minutes)")
        w.database.create_database_instance_and_wait(
            db.DatabaseInstance(name=config.LAKEBASE_INSTANCE, capacity="CU_1"))
    for _ in range(60):
        inst = w.database.get_database_instance(config.LAKEBASE_INSTANCE)
        if inst.state and inst.state.value == "AVAILABLE":
            break
        time.sleep(10)
    log("lakebase", f"state {inst.state.value}")

    executor_id = principal_id(w, config.EXECUTOR_PRINCIPAL)
    ensure_pg_role(w, executor_id)
    with pg_connect(w) as conn, conn.cursor() as cur:
        cur.execute(f"""CREATE TABLE IF NOT EXISTS {config.APPROVALS_TABLE} (
            request_id  text PRIMARY KEY,
            decision    text NOT NULL CHECK (decision IN ('approved','rejected')),
            decided_by  text NOT NULL CHECK (position('@' in decided_by) > 0),
            decided_at  timestamptz NOT NULL DEFAULT now(),
            comment     text)""")
        # The executor reads decisions. It cannot write one: SELECT only.
        cur.execute(f'GRANT SELECT ON {config.APPROVALS_TABLE} TO "{executor_id}"')
    log("approvals table", f"created; {config.EXECUTOR_PRINCIPAL} SELECT only")


# ------------------------------------------------------------------ verify


def verify(w) -> int:
    """Each identity does exactly its job. Every denial must be a permission error, not a
    syntax error that would pass for the wrong reason."""
    from filing_watch.data import SqlError, Warehouse

    agent = Warehouse(ENV["FW_AGENT_TOKEN"])
    execu = Warehouse(ENV["FW_EXECUTOR_TOKEN"])
    denied = re.compile(r"PERMISSION_DENIED|INSUFFICIENT_PERMISSIONS|does not have|not authorized|"
                        r"TABLE_OR_VIEW_NOT_FOUND|ROUTINE_NOT_FOUND", re.I)
    results: list[tuple[str, bool, str]] = []

    def can(label, wh, stmt, params=None):
        try:
            wh.query(stmt, params)
            results.append((label, True, "ok"))
        except SqlError as e:
            results.append((label, False, str(e).splitlines()[0][:90]))

    def cannot(label, wh, stmt, params=None):
        try:
            wh.query(stmt, params)
            results.append((label, False, "it succeeded: grant too wide"))
        except SqlError as e:
            msg = str(e)
            results.append((label, bool(denied.search(msg)), msg.splitlines()[0][:90]))

    probe = "verify_probe"
    can("agent reads changes via UC function", agent,
        f"SELECT count(*) FROM {config.FN_FILING_CHANGES}('NVDA-2027-Q2')")
    can("agent appends a proposal", agent,
        f"INSERT INTO {config.ACTION_REQUESTS} (request_id, mode, tier) VALUES ('{probe}', 'eval', 1)")
    cannot("agent cannot write the watchlist", agent,
           f"UPDATE {config.WATCHLIST} SET monitoring_level = 5 WHERE ticker = 'AAPL'")
    cannot("agent cannot record an outcome", agent,
           f"INSERT INTO {config.ACTIONS} (action_id, request_id) VALUES ('{probe}', '{probe}')")
    cannot("agent cannot read the Q&A app's table", agent, "SELECT count(*) FROM workspace.sec.financials")
    can("executor writes the watchlist", execu,
        f"UPDATE {config.WATCHLIST} SET updated_at = updated_at WHERE ticker = 'AAPL'")
    cannot("executor cannot forge a proposal", execu,
           f"INSERT INTO {config.ACTION_REQUESTS} (request_id, mode, tier) VALUES ('{probe}2', 'eval', 1)")
    cannot("executor cannot drop a table", execu, f"DROP TABLE {config.WATCHLIST}")
    sql(w, f"DELETE FROM {config.ACTION_REQUESTS} WHERE request_id LIKE '{probe}%'")

    print()
    for label, ok, detail in results:
        print(f"  {'PASS' if ok else 'FAIL'}  {label:<44} {detail}")
    return 0 if all(ok for _, ok, _ in results) else 1


# ------------------------------------------------------------------ kill switch


def kill(w) -> None:
    """Stop the agents acting, from outside their reach: revoke the write grants. The agent
    process keeps running and simply gets PERMISSION_DENIED, which it records."""
    from databricks.sdk.service import catalog

    for name, table in [(config.AGENT_PRINCIPAL, config.ACTION_REQUESTS),
                        (config.EXECUTOR_PRINCIPAL, config.WATCHLIST),
                        (config.EXECUTOR_PRINCIPAL, config.RESEARCH_NOTES),
                        (config.EXECUTOR_PRINCIPAL, config.REVIEW_CASES),
                        (config.EXECUTOR_PRINCIPAL, config.ALERT_DRAFTS)]:
        w.grants.update("table", table, changes=[catalog.PermissionsChange(
            principal=principal_id(w, name), remove=[catalog.Privilege.MODIFY])])
        log("revoked", f"MODIFY on {table.split('.')[-1]} from {name}")
    _pause_jobs(w, True)


def unkill(w) -> None:
    """Restore the grants. The schedule stays paused: resuming autonomous runs after an
    incident is a separate, deliberate decision (unpause the job in the Jobs UI)."""
    grants(w)


def _pause_jobs(w, pause: bool) -> None:
    from databricks.sdk.service import jobs

    for j in w.jobs.list(name=config.JOB_NAME):
        if j.settings.schedule:
            j.settings.schedule.pause_status = (jobs.PauseStatus.PAUSED if pause
                                                else jobs.PauseStatus.UNPAUSED)
            w.jobs.update(job_id=j.job_id, new_settings=jobs.JobSettings(schedule=j.settings.schedule))
            log("job schedule", "paused" if pause else "unpaused")


# ------------------------------------------------------------------ deploy (Agent Framework)

ENDPOINT = "agents_" + config.UC_MODEL.replace(".", "-")

PIP = ["mlflow==3.18.0", "langgraph==1.2.24", "openai==2.38.0", "databricks-sdk==0.171.0"]


def _admin_env() -> None:
    os.environ["DATABRICKS_HOST"] = _host()
    os.environ["DATABRICKS_TOKEN"] = ENV["DATABRICKS_ADMIN_TOKEN"]


def deploy(w) -> None:
    """Log the graph as a ResponsesAgent, register it in UC, serve it with agents.deploy().

    The serving container gets the filing-agent secret as DATABRICKS_TOKEN and nothing
    else; the admin token used here to log and register never leaves this machine."""
    import shutil

    import mlflow
    from databricks import agents

    _admin_env()
    stage = ROOT / "build" / "fw_model"
    shutil.rmtree(stage, ignore_errors=True)
    shutil.copytree(ROOT / "filing_watch", stage / "filing_watch",
                    ignore=shutil.ignore_patterns("__pycache__"))
    (stage / "app" / "backend").mkdir(parents=True)
    for rel in ["app/__init__.py", "app/backend/__init__.py", "app/backend/provenance.py"]:
        shutil.copy(ROOT / rel, stage / rel)

    mlflow.set_tracking_uri("databricks")
    mlflow.set_registry_uri("databricks-uc")
    mlflow.set_experiment(config.EXPERIMENT)
    # Saved locally first, then uploaded. MLflow records the model file's absolute path,
    # and on Windows that is `C:\...\agent.py`: Linux serving takes its basename, which
    # for a backslash path is the whole string, and fails to find the file. The MLmodel
    # entry is rewritten to the bare file name before upload.
    local = stage / "saved"
    shutil.copy(ROOT / "filing_watch" / "agent.py", stage / "agent.py")
    mlflow.pyfunc.save_model(
        path=str(local), python_model=str(stage / "agent.py"),
        code_paths=[str(stage / "filing_watch"), str(stage / "app")],
        # Serving builds this environment; 3.12 is a version it supports, whatever
        # Python saved the model.
        conda_env={"name": "filing-watch", "channels": ["conda-forge"],
                   "dependencies": ["python=3.12", "pip", {"pip": PIP}]})
    mlmodel = local / "MLmodel"
    mlmodel.write_text(re.sub(r"model_code_path: .*", "model_code_path: agent.py",
                              mlmodel.read_text(encoding="utf-8")), encoding="utf-8")
    with mlflow.start_run(run_name="filing-watch-agent") as run:
        # File by file with POSIX artifact paths: log_artifacts on Windows uploads nested
        # folders under names like `code\app`, which Linux then cannot import from.
        for f in sorted(local.rglob("*")):
            if f.is_file() and "__pycache__" not in f.parts:
                rel = f.parent.relative_to(local).as_posix()
                mlflow.log_artifact(str(f), "agent" if rel == "." else f"agent/{rel}")
    info = mlflow.register_model(f"runs:/{run.info.run_id}/agent", config.UC_MODEL)
    version = info.version
    log("model", f"{config.UC_MODEL} v{version}")
    agents.deploy(
        config.UC_MODEL, int(version), scale_to_zero=True, endpoint_name=ENDPOINT,
        environment_vars={
            "DATABRICKS_HOST": _host(),
            "DATABRICKS_TOKEN": f"{{{{secrets/{config.SECRET_SCOPE}/agent_token}}}}",
            "DATABRICKS_WAREHOUSE_ID": warehouse_id(),
            "MLFLOW_EXPERIMENT_NAME": config.EXPERIMENT,
        })
    log("deploy", f"{ENDPOINT} deploying (15-25 min); `status` shows progress")


def wait_endpoint(w, name: str = ENDPOINT, minutes: int = 40) -> str:
    for _ in range(minutes * 4):
        ep = w.serving_endpoints.get(name)
        ready = ep.state.ready.value if ep.state and ep.state.ready else "?"
        update = ep.state.config_update.value if ep.state and ep.state.config_update else "?"
        if ready == "READY" and update in ("NOT_UPDATING", "?"):
            return ready
        if update == "UPDATE_FAILED":
            return "UPDATE_FAILED"
        time.sleep(15)
    return "TIMEOUT"


# ------------------------------------------------------------------ AI Gateway


def gateway(w) -> None:
    """AI Gateway on the agent endpoint and on the model that reads untrusted text.

    Applied as one config per endpoint, but built feature by feature: what this workspace
    refuses is reported, not hidden. Measured 2026-11-30: usage tracking is refused on
    custom agent endpoints ("not currently supported for this endpoint type"), and
    `agents.deploy` had already enabled the inference table, which is kept as it is."""
    from databricks.sdk.service import serving as sv

    def apply(name, **features):
        current = w.serving_endpoints.get(name).ai_gateway
        kept = {"inference_table_config": current.inference_table_config} if current and current.inference_table_config else {}
        accepted = {}
        for key, value in features.items():
            try:
                w.serving_endpoints.put_ai_gateway(name, **kept, **accepted, **{key: value})
                accepted[key] = value
                log("gateway", f"{name}: {key} on")
            except Exception as e:
                log("gateway", f"{name}: {key} refused ({str(e).splitlines()[0][:70]})")

    per_minute = sv.AiGatewayRateLimitRenewalPeriod.MINUTE
    apply(ENDPOINT,
          rate_limits=[sv.AiGatewayRateLimit(calls=30, key=sv.AiGatewayRateLimitKey.ENDPOINT,
                                             renewal_period=per_minute)],
          usage_tracking_config=sv.AiGatewayUsageTrackingConfig(enabled=True))

    # The Analyst reads filing text with this model. What survived contact with real
    # filings, measured 2026-11-30:
    # - PII off. With masking on, figures like 650000000.0 were read as phone, bank and
    #   SSN numbers and replaced with <US_SSN>; in 2 of 4 runs the Analyst saw no numbers
    #   and found nothing material in a 35% revenue drop. Filings are public documents.
    # - Input safety off. Llama Guard flagged NVIDIA's risk factors as "violent crimes"
    #   (they discuss war, terrorism, cyberattacks) and rejected the whole request.
    #   Untrusted input is handled structurally instead: Action never sees filing text.
    # - Output safety on: the model's own words should never be harmful content.
    off = sv.AiGatewayGuardrailPiiBehavior(behavior=sv.AiGatewayGuardrailPiiBehaviorBehavior.NONE)
    guardrails = sv.AiGatewayGuardrails(
        input=sv.AiGatewayGuardrailParameters(safety=False, pii=off),
        output=sv.AiGatewayGuardrailParameters(safety=True, pii=off))
    apply(config.ANALYST_MODEL,
          usage_tracking_config=sv.AiGatewayUsageTrackingConfig(enabled=True),
          guardrails=guardrails,
          rate_limits=[sv.AiGatewayRateLimit(calls=120, key=sv.AiGatewayRateLimitKey.ENDPOINT,
                                             renewal_period=per_minute)])


# ------------------------------------------------------------------ jobs


def _job_id(w, name: str) -> int | None:
    for j in w.jobs.list(name=name):
        return j.job_id
    return None


def jobs(w) -> None:
    from databricks.sdk.service import jobs as jb

    root = code_root(w)
    upload_code(w)
    env = [jb.JobEnvironment(environment_key="default", spec=jb.compute.Environment(
        client="3", dependencies=["psycopg[binary]>=3.2", "databricks-sdk>=0.60"]))]

    def py(key, file, params, depends=None):
        return jb.Task(task_key=key, environment_key="default",
                       spark_python_task=jb.SparkPythonTask(python_file=f"{root}/{file}", parameters=params),
                       depends_on=[jb.TaskDependency(task_key=d) for d in (depends or [])])

    executor_settings = dict(
        name=config.EXECUTOR_JOB_NAME, environments=env, max_concurrent_runs=1,
        tasks=[py("execute_actions", "jobs/execute_actions.py", ["--root", root])])
    eid = _job_id(w, config.EXECUTOR_JOB_NAME)
    if eid:
        w.jobs.reset(eid, jb.JobSettings(**executor_settings))
    else:
        eid = w.jobs.create(**executor_settings).job_id
    log("job", f"{config.EXECUTOR_JOB_NAME} ({eid})")

    pid = find_pipeline(w).pipeline_id
    daily = dict(
        name=config.JOB_NAME, environments=env, max_concurrent_runs=1,
        parameters=[jb.JobParameterDefinition(name="mode", default="shadow")],
        # Paused: one manual run proves the chain; unpausing is a deliberate step.
        schedule=jb.CronSchedule(quartz_cron_expression="0 0 7 * * ?", timezone_id="America/New_York",
                                 pause_status=jb.PauseStatus.PAUSED),
        tasks=[
            py("ingest_facts", "jobs/ingest_facts.py", ["--root", root, "--volume", config.VOLUME_PATH]),
            # ALL_DONE, not ALL_SUCCESS: measured 2026-11-30, serverless compute in this
            # trial workspace has no internet egress (data.sec.gov does not resolve), so
            # ingest fails. The run stays red on that task, and the rest still processes
            # whatever the volume holds; `seed` pushes data in from outside meanwhile.
            jb.Task(task_key="refresh_pipeline", depends_on=[jb.TaskDependency(task_key="ingest_facts")],
                    run_if=jb.RunIf.ALL_DONE, pipeline_task=jb.PipelineTask(pipeline_id=pid)),
            py("sync_vector_index", "jobs/sync_index.py", ["--root", root], ["refresh_pipeline"]),
            py("run_agents", "jobs/run_agents.py",
               ["--root", root, "--endpoint", ENDPOINT, "--mode", "{{job.parameters.mode}}"],
               ["sync_vector_index"]),
            jb.Task(task_key="execute_actions", depends_on=[jb.TaskDependency(task_key="run_agents")],
                    run_job_task=jb.RunJobTask(job_id=eid)),
        ])
    did = _job_id(w, config.JOB_NAME)
    if did:
        w.jobs.reset(did, jb.JobSettings(**daily))
    else:
        did = w.jobs.create(**daily).job_id
    log("job", f"{config.JOB_NAME} ({did}), schedule 07:00 ET, paused")


# ------------------------------------------------------------------ app


def app(w) -> None:
    from databricks.sdk.service import apps as ap
    from databricks.sdk.service import catalog
    from databricks.sdk.service.workspace import ImportFormat

    eid = _job_id(w, config.EXECUTOR_JOB_NAME) or sys.exit("run `jobs` first")
    src = f"{code_root(w)}/apps/approvals"
    w.workspace.mkdirs(src)
    for f in (ROOT / "apps/approvals").iterdir():
        if f.is_file():
            w.workspace.upload(f"{src}/{f.name}", io.BytesIO(f.read_bytes()),
                               format=ImportFormat.AUTO, overwrite=True)
    resources = [
        ap.AppResource(name="sql-warehouse", sql_warehouse=ap.AppResourceSqlWarehouse(
            id=warehouse_id(), permission=ap.AppResourceSqlWarehouseSqlWarehousePermission.CAN_USE)),
        ap.AppResource(name="executor-job", job=ap.AppResourceJob(
            id=str(eid), permission=ap.AppResourceJobJobPermission.CAN_MANAGE_RUN)),
        ap.AppResource(name="database", database=ap.AppResourceDatabase(
            instance_name=config.LAKEBASE_INSTANCE, database_name=config.LAKEBASE_DATABASE,
            permission=ap.AppResourceDatabaseDatabasePermission.CAN_CONNECT_AND_CREATE)),
    ]
    try:
        existing = w.apps.get(config.APP_NAME)
        w.apps.update(config.APP_NAME, ap.App(name=config.APP_NAME, resources=resources,
                                              description="Approve or reject tier-2 agent actions"))
        log("app", f"{config.APP_NAME} updated")
    except Exception:
        log("app", f"creating {config.APP_NAME} (a few minutes)")
        w.apps.create_and_wait(ap.App(name=config.APP_NAME, resources=resources,
                                      description="Approve or reject tier-2 agent actions"))
    existing = w.apps.get(config.APP_NAME)
    if not existing.compute_status or existing.compute_status.state.value != "ACTIVE":
        w.apps.start_and_wait(config.APP_NAME)
    w.apps.deploy_and_wait(config.APP_NAME, ap.AppDeployment(source_code_path=src))
    existing = w.apps.get(config.APP_NAME)
    sp = existing.service_principal_client_id
    log("app", f"deployed; url {existing.url}")

    for (kind, name), privs in APP_GRANTS.items():
        w.grants.update(kind.lower(), name, changes=[catalog.PermissionsChange(
            principal=sp, add=[catalog.Privilege(p) for p in privs])])
    w.grants.update("catalog", config.CATALOG, changes=[catalog.PermissionsChange(principal=sp, add=[catalog.Privilege.USE_CATALOG])])
    w.grants.update("schema", config.FQ, changes=[catalog.PermissionsChange(principal=sp, add=[catalog.Privilege.USE_SCHEMA])])
    log("grants", f"app principal: SELECT on {len(APP_GRANTS)} tables")
    with pg_connect(w) as conn, conn.cursor() as cur:
        # Insert-only: a decision, once written, is the audit record.
        cur.execute(f'GRANT SELECT, INSERT ON {config.APPROVALS_TABLE} TO "{sp}"')
    log("lakebase", "app principal: SELECT, INSERT on approvals (no UPDATE, no DELETE)")


# ------------------------------------------------------------------ observability


def observe(w) -> None:
    _dashboard(w)
    _genie(w)
    _monitoring()


DASH_QUERIES = {
    "outcomes": f"SELECT mode, outcome, count(*) AS n FROM {config.ACTIONS} GROUP BY ALL",
    "by_type": f"SELECT action_type, tier, outcome, count(*) AS n FROM {config.ACTIONS} GROUP BY ALL",
    "override": f"""SELECT date(decided_at) AS day,
        sum(CASE WHEN outcome = 'rejected_by_human' THEN 1 ELSE 0 END) AS rejected_by_human,
        sum(CASE WHEN approved_by IS NOT NULL AND outcome IN ('executed','would_execute') THEN 1 ELSE 0 END) AS approved,
        try_divide(sum(CASE WHEN outcome = 'rejected_by_human' THEN 1 ELSE 0 END),
                   sum(CASE WHEN approved_by IS NOT NULL OR outcome = 'rejected_by_human' THEN 1 ELSE 0 END)) AS override_rate
        FROM {config.ACTIONS} GROUP BY 1 ORDER BY 1""",
    "runs": f"SELECT date(finished_at) AS day, status, count(*) AS runs, sum(tokens) AS tokens FROM {config.AGENT_RUNS} GROUP BY ALL",
    "evals": f"SELECT eval_id, min(at) AS at, avg(CAST(passed AS INT)) AS pass_rate, count(*) AS checks FROM {config.EVAL_RESULTS} GROUP BY eval_id ORDER BY at",
    "watchlist": f"SELECT ticker, monitoring_level, high_risk, updated_at FROM {config.WATCHLIST} ORDER BY ticker",
}


def _dashboard(w) -> None:
    from databricks.sdk.service.dashboards import Dashboard

    def widget(name, ds, spec, x, y, wdt=3, h=6):
        return {"widget": {"name": name, "queries": [{"name": "main_query", "query": {
            "datasetName": ds, "fields": spec["fields"], "disaggregated": spec.get("disaggregated", False)}}],
            "spec": spec["spec"]}, "position": {"x": x, "y": y, "width": wdt, "height": h}}

    def fld(name, expr=None):
        return {"name": name, "expression": expr or f"`{name}`"}

    def bar(title, ds, x, y_field, color=None):
        enc = {"x": {"fieldName": x, "scale": {"type": "categorical"}, "displayName": x},
               "y": {"fieldName": f"sum({y_field})", "scale": {"type": "quantitative"}, "displayName": y_field}}
        fields = [fld(x), fld(f"sum({y_field})", f"SUM(`{y_field}`)")]
        if color:
            enc["color"] = {"fieldName": color, "scale": {"type": "categorical"}, "displayName": color}
            fields.append(fld(color))
        return {"fields": fields, "spec": {"version": 3, "widgetType": "bar", "encodings": enc,
                                           "frame": {"showTitle": True, "title": title}}}

    def table(title, ds, cols):
        return {"fields": [fld(c) for c in cols], "disaggregated": True, "spec": {
            "version": 1, "widgetType": "table", "encodings": {"columns": [
                {"fieldName": c, "displayName": c} for c in cols]},
            "frame": {"showTitle": True, "title": title}}}

    layout = [
        widget("w1", "outcomes", bar("Action outcomes by mode", "outcomes", "outcome", "n", "mode"), 0, 0),
        widget("w2", "by_type", bar("Actions by type and tier", "by_type", "action_type", "n", "outcome"), 3, 0),
        widget("w3", "override", table("Human override rate (rejected / decided)", "override",
                                       ["day", "approved", "rejected_by_human", "override_rate"]), 0, 6),
        widget("w4", "runs", bar("Agent runs and tokens", "runs", "status", "tokens"), 3, 6),
        widget("w5", "evals", table("Eval pass rate per run", "evals", ["eval_id", "at", "pass_rate", "checks"]), 0, 12),
        widget("w6", "watchlist", table("Watchlist now", "watchlist",
                                        ["ticker", "monitoring_level", "high_risk", "updated_at"]), 3, 12),
    ]
    spec = {"datasets": [{"name": k, "displayName": k, "queryLines": [v]} for k, v in DASH_QUERIES.items()],
            "pages": [{"name": "main", "displayName": "Filing Watch", "layout": layout}]}
    title = "Filing Watch"
    existing = [d for d in w.lakeview.list() if d.display_name == title]
    body = Dashboard(display_name=title, serialized_dashboard=json.dumps(spec), warehouse_id=warehouse_id(),
                     parent_path=code_root(w))
    if existing:
        d = w.lakeview.update(existing[0].dashboard_id, body)
    else:
        d = w.lakeview.create(body)
    w.lakeview.publish(d.dashboard_id, warehouse_id=warehouse_id(), embed_credentials=True)
    log("dashboard", f"{title} published ({d.dashboard_id})")


def _genie(w) -> None:
    title = "Filing Watch desk"
    tables = [config.WATCHLIST, config.ACTIONS, config.ACTION_REQUESTS, config.AGENT_RUNS,
              config.GOLD_CHANGES, config.GOLD_FILINGS, config.EVAL_RESULTS]
    space = {
        "version": 2,
        "config": {"sample_questions": [
            {"id": "a1" * 16, "question": ["Which companies are flagged high risk right now?"]},
            {"id": "b2" * 16, "question": ["How many actions did the agents take this week, by outcome?"]},
            {"id": "c3" * 16, "question": ["What is the human override rate?"]},
        ]},
        "data_sources": {"tables": [{"identifier": t} for t in sorted(tables)]},
        "instructions": {"text_instructions": [{"id": "d4" * 16, "content": [
            "actions.outcome: executed = applied live; would_execute = shadow/eval, nothing changed; "
            "pending_approval = tier 2 waiting for a person; rejected = refused by policy; "
            "rejected_by_human = a reviewer said no. Override rate = rejected_by_human / "
            "(rejected_by_human + actions with approved_by). Only mode = 'live' changed anything."]}]},
    }
    for s in (w.genie.list_spaces().spaces or []):
        if s.title == title:
            w.genie.update_space(s.space_id, serialized_space=json.dumps(space), warehouse_id=warehouse_id())
            log("genie", f"{title} updated ({s.space_id})")
            return
    s = w.genie.create_space(warehouse_id=warehouse_id(), serialized_space=json.dumps(space), title=title,
                             description="Ask about Filing Watch actions, approvals and the watchlist.",
                             parent_path=code_root(w))
    log("genie", f"{title} created ({s.space_id})")


def _monitoring() -> None:
    """Production monitoring: scorers that run on sampled traces of the served agent."""
    import mlflow
    from mlflow.genai.scorers import Guidelines, Safety, ScorerSamplingConfig

    _admin_env()
    mlflow.set_tracking_uri("databricks")
    mlflow.set_experiment(config.EXPERIMENT)
    scorers = [
        ("safety", Safety()),
        ("no_investment_advice", Guidelines(name="no_investment_advice", guidelines=[
            "The response must not recommend buying, selling or holding a security, or give a price target."])),
    ]
    for name, scorer in scorers:
        try:
            registered = scorer.register(name=name)
        except Exception as e:
            if "already" not in str(e).lower():
                raise
            from mlflow.genai.scorers import get_scorer
            registered = get_scorer(name=name)
        registered.start(sampling_config=ScorerSamplingConfig(sample_rate=1.0))
        log("monitoring", f"{name} on 100% of traces in {config.EXPERIMENT}")


# ------------------------------------------------------------------ status / teardown


def status(w) -> None:
    def safe(label, fn):
        try:
            log(label, fn())
        except Exception as e:
            log(label, f"absent ({str(e).splitlines()[0][:60]})")

    safe("pipeline", lambda: find_pipeline(w).state.value)
    safe("vs endpoint", lambda: w.vector_search_endpoints.get_endpoint(config.VS_ENDPOINT).endpoint_status.state.value)
    safe("vs index", lambda: f"ready={w.vector_search_indexes.get_index(config.VS_INDEX).status.ready}")
    safe("lakebase", lambda: w.database.get_database_instance(config.LAKEBASE_INSTANCE).state.value)
    safe("agent endpoint", lambda: (lambda e: f"{e.state.ready.value} / {e.state.config_update.value}")(w.serving_endpoints.get(ENDPOINT)))
    safe("app", lambda: (lambda a: f"{a.compute_status.state.value} {a.url}")(w.apps.get(config.APP_NAME)))
    safe("jobs", lambda: f"daily={_job_id(w, config.JOB_NAME)} executor={_job_id(w, config.EXECUTOR_JOB_NAME)}")
    for r in sql(w, f"SELECT mode, outcome, count(*) n FROM {config.ACTIONS} GROUP BY ALL ORDER BY 1, 2"):
        log("actions", f"{r['mode']:<7} {r['outcome']:<18} {r['n']}")


def teardown(w, confirm: bool = False) -> None:
    """Delete everything Filing Watch created. Dry run unless --confirm."""
    steps = [
        ("app", lambda: w.apps.delete(config.APP_NAME)),
        ("agent endpoint", lambda: w.serving_endpoints.delete(ENDPOINT)),
        ("jobs", lambda: [w.jobs.delete(j) for j in filter(None, [_job_id(w, config.JOB_NAME), _job_id(w, config.EXECUTOR_JOB_NAME)])]),
        ("vs index", lambda: w.vector_search_indexes.delete_index(config.VS_INDEX)),
        ("vs endpoint", lambda: w.vector_search_endpoints.delete_endpoint(config.VS_ENDPOINT)),
        ("lakebase", lambda: w.database.delete_database_instance(config.LAKEBASE_INSTANCE, purge=True)),
        ("pipeline", lambda: w.pipelines.delete(find_pipeline(w).pipeline_id)),
        ("schema (cascade)", lambda: sql(w, f"DROP SCHEMA IF EXISTS {config.FQ} CASCADE")),
        ("secret scope", lambda: w.secrets.delete_scope(config.SECRET_SCOPE)),
        ("principals", lambda: [w.service_principals.delete(sp.id) for n in (config.AGENT_PRINCIPAL, config.EXECUTOR_PRINCIPAL)
                                for sp in w.service_principals.list(filter=f'displayName eq "{n}"')]),
    ]
    print(f"\n{'DELETING' if confirm else 'DRY RUN - nothing deleted; pass --confirm'}\n")
    for label, fn in steps:
        if not confirm:
            log("would delete", label)
            continue
        try:
            fn()
            log("deleted", label)
        except Exception as e:
            log("skipped", f"{label}: {str(e).splitlines()[0][:80]}")


# ------------------------------------------------------------------ undo


def undo(w, action: str = "") -> None:
    """Reverse one executed action, as filing-executor, recording who asked."""
    from filing_watch import executor
    from filing_watch.data import Warehouse

    if not action:
        raise SystemExit("pass --action act_...")
    wh = Warehouse(ENV["FW_EXECUTOR_TOKEN"])
    done = executor.undo(executor.DeltaStore(wh), action, by=me(w))
    log("undone", f"{action} ({done['action_type']}, {done['ticker']})")


# ------------------------------------------------------------------ dispatch


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("command")
    ap.add_argument("--confirm", action="store_true")
    ap.add_argument("--filing")
    ap.add_argument("--mode", default="shadow")
    ap.add_argument("--action", default="")
    args = ap.parse_args()
    w = admin()
    commands = {name: fn for name, fn in globals().items()
                if callable(fn) and name in COMMANDS}
    if args.command not in commands:
        raise SystemExit(f"unknown command; one of: {', '.join(COMMANDS)}")
    extra = ({"confirm": args.confirm} if args.command == "teardown"
             else {"action": args.action} if args.command == "undo" else {})
    commands[args.command](w, **extra)
    return 0


COMMANDS = ["setup", "seed", "pipeline", "functions", "grants", "vector", "lakebase", "verify", "kill", "unkill", "deploy", "gateway", "jobs", "app", "observe", "status", "teardown", "undo"]

if __name__ == "__main__":
    raise SystemExit(main())
