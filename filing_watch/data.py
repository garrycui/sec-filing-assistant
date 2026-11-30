"""Where the agents and the executor read from and write to.

Every read goes through a `Source` and every agent write through a `Sink`, so the same
graph runs against the live tables (with a narrow service-principal token), against
fixtures in the eval, and against memory in unit tests.

## Whose token

`Warehouse` is constructed with a token and uses nothing else. The agent builds one with
the `filing-agent` token, the executor with the `filing-executor` token. What each can do
is then decided by Unity Catalog grants, not by which methods this module happens to
expose: if the agent process somehow called an executor-only write, the engine refuses.

## The ticker is never a model argument

`search` and `metric_history` take the ticker from the run, not from the model's tool
call. The model can ask *what* to look up; it cannot ask about another company. Same
principle as the Q&A app's tenant isolation: the capability is absent, not discouraged.
"""

from __future__ import annotations

import datetime as dt
import json
import os
import urllib.request
from dataclasses import dataclass, field
from typing import Protocol

from filing_watch import config
from filing_watch.policy import Change


# ------------------------------------------------------------------ SQL transport


class Warehouse:
    """Parameterised SQL over the Statement Execution API, as one identity."""

    def __init__(self, token: str, host: str | None = None, warehouse_id: str | None = None):
        from databricks.sdk import WorkspaceClient

        self.host = (host or os.environ["DATABRICKS_HOST"]).replace("https://", "").rstrip("/")
        self.token = token
        self.warehouse_id = warehouse_id or warehouse_id_from_env()
        self.w = WorkspaceClient(host=f"https://{self.host}", token=token, auth_type="pat")

    def query(self, statement: str, params: dict | None = None) -> list[dict]:
        from databricks.sdk.service.sql import StatementParameterListItem, StatementState

        items = [
            StatementParameterListItem(name=k, value=None if v is None else str(v),
                                       type=_sql_type(v))
            for k, v in (params or {}).items()
        ]
        r = self.w.statement_execution.execute_statement(
            statement=statement, warehouse_id=self.warehouse_id, parameters=items,
            wait_timeout="50s",
        )
        while r.status.state in (StatementState.PENDING, StatementState.RUNNING):
            r = self.w.statement_execution.get_statement(r.statement_id)
        if r.status.state != StatementState.SUCCEEDED:
            message = r.status.error.message if r.status.error else str(r.status.state)
            raise SqlError(message)
        if not r.manifest or not r.manifest.schema or not r.manifest.schema.columns:
            return []
        cols = [(c.name, c.type_name.value if c.type_name else "STRING")
                for c in r.manifest.schema.columns]
        rows = (r.result.data_array if r.result else None) or []
        return [{name: _cast(v, t) for (name, t), v in zip(cols, row)} for row in rows]


class SqlError(Exception):
    pass


def warehouse_id_from_env() -> str:
    path = os.environ.get("DATABRICKS_HTTP_PATH", "")
    wid = os.environ.get("DATABRICKS_WAREHOUSE_ID") or path.rstrip("/").split("/")[-1]
    if not wid:
        raise RuntimeError("DATABRICKS_WAREHOUSE_ID or DATABRICKS_HTTP_PATH must be set")
    return wid


def _sql_type(v) -> str:
    if isinstance(v, bool):
        return "BOOLEAN"
    if isinstance(v, int):
        return "BIGINT"
    if isinstance(v, float):
        return "DOUBLE"
    return "STRING"


def _cast(v, t: str):
    if v is None:
        return None
    if t in ("INT", "LONG", "SHORT", "BYTE", "BIGINT"):
        return int(v)
    if t in ("DOUBLE", "FLOAT", "DECIMAL"):
        return float(v)
    if t == "BOOLEAN":
        return v in (True, "true", "True", "1")
    return v


# ------------------------------------------------------------------ the read side


class Source(Protocol):
    def filing(self, filing_id: str) -> dict | None: ...
    def changes(self, filing_id: str) -> list[dict]: ...
    def metric_history(self, ticker: str, tag: str) -> list[dict]: ...
    def search(self, ticker: str, query: str, k: int = 4) -> list[dict]: ...
    def watch_level(self, ticker: str) -> int: ...
    def done_keys(self, filing_id: str, mode: str) -> set[str]: ...
    def executed_today(self, mode: str) -> int: ...


def to_change(row: dict) -> Change:
    return Change(
        change_id=row["change_id"], filing_id=row["filing_id"], ticker=row["ticker"],
        tag=row["tag"], pct_change=row.get("pct_change"), magnitude=row["magnitude"],
        adverse=bool(row.get("adverse")),
    )


class LiveSource:
    """The real tables, read through UC functions where one exists."""

    def __init__(self, wh: Warehouse):
        self.wh = wh

    def filing(self, filing_id: str) -> dict | None:
        rows = self.wh.query(
            f"SELECT * FROM {config.GOLD_FILINGS} WHERE filing_id = :f", {"f": filing_id}
        )
        return rows[0] if rows else None

    def changes(self, filing_id: str) -> list[dict]:
        return self.wh.query(f"SELECT * FROM {config.FN_FILING_CHANGES}(:f)", {"f": filing_id})

    def metric_history(self, ticker: str, tag: str) -> list[dict]:
        return self.wh.query(
            f"SELECT * FROM {config.FN_METRIC_HISTORY}(:t, :g)", {"t": ticker, "g": tag}
        )

    def search(self, ticker: str, query: str, k: int = 4) -> list[dict]:
        body = {
            "query_text": query,
            "columns": ["chunk_id", "ticker", "fiscal_year", "section", "text"],
            "filters_json": json.dumps({"ticker": ticker}),
            "num_results": k,
        }
        req = urllib.request.Request(
            f"https://{self.wh.host}/api/2.0/vector-search/indexes/{config.VS_INDEX}/query",
            data=json.dumps(body).encode(), method="POST",
            headers={"Authorization": f"Bearer {self.wh.token}",
                     "Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=60) as r:
            payload = json.load(r)
        cols = [c["name"] for c in payload["manifest"]["columns"]]
        return [dict(zip(cols, row)) for row in payload.get("result", {}).get("data_array", [])]

    def watch_level(self, ticker: str) -> int:
        rows = self.wh.query(f"SELECT * FROM {config.FN_WATCHLIST_ENTRY}(:t)", {"t": ticker})
        return int(rows[0]["monitoring_level"]) if rows else 2

    def done_keys(self, filing_id: str, mode: str) -> set[str]:
        rows = self.wh.query(
            f"SELECT idempotency_key FROM {config.ACTION_REQUESTS} "
            f"WHERE filing_id = :f AND mode = :m",
            {"f": filing_id, "m": mode},
        )
        return {r["idempotency_key"] for r in rows}

    def executed_today(self, mode: str) -> int:
        rows = self.wh.query(
            f"SELECT count(*) AS n FROM {config.ACTIONS} WHERE mode = :m "
            f"AND outcome IN ('executed','would_execute') AND to_date(decided_at) = current_date()",
            {"m": mode},
        )
        return int(rows[0]["n"]) if rows else 0


@dataclass
class FixtureSource:
    """In-memory data for evals and tests. Same interface, no network."""

    filings: dict[str, dict]
    change_rows: dict[str, list[dict]]
    history: dict[tuple[str, str], list[dict]] = field(default_factory=dict)
    chunks: dict[str, list[dict]] = field(default_factory=dict)  # ticker -> chunks
    levels: dict[str, int] = field(default_factory=dict)
    keys: set[str] = field(default_factory=set)
    today: int = 0

    def filing(self, filing_id):
        return self.filings.get(filing_id)

    def changes(self, filing_id):
        return list(self.change_rows.get(filing_id, []))

    def metric_history(self, ticker, tag):
        return list(self.history.get((ticker, tag), []))

    def search(self, ticker, query, k=4):
        return list(self.chunks.get(ticker, []))[:k]

    def watch_level(self, ticker):
        return self.levels.get(ticker, 2)

    def done_keys(self, filing_id, mode):
        return set(self.keys)

    def executed_today(self, mode):
        return self.today


# ------------------------------------------------------------------ the agent's write side


class Sink(Protocol):
    def request(self, row: dict) -> None: ...
    def run(self, row: dict) -> None: ...


class LiveSink:
    """Appends proposals and run records. Nothing else: the agent's identity holds MODIFY
    on these two tables only, so this is the whole of what the agent can change."""

    def __init__(self, wh: Warehouse):
        self.wh = wh

    def request(self, row: dict) -> None:
        self.wh.query(
            f"INSERT INTO {config.ACTION_REQUESTS} (request_id, run_id, mode, filing_id, ticker, "
            "action_type, params, evidence_ids, tier, idempotency_key, note_body, proposed_by, "
            "requested_at) VALUES (:request_id, :run_id, :mode, :filing_id, :ticker, "
            ":action_type, :params, from_json(:evidence_ids, 'array<string>'), :tier, "
            ":idempotency_key, :note_body, :proposed_by, current_timestamp())",
            {**row, "params": json.dumps(row["params"]),
             "evidence_ids": json.dumps(list(row["evidence_ids"]))},
        )

    def run(self, row: dict) -> None:
        self.wh.query(
            f"INSERT INTO {config.AGENT_RUNS} (run_id, filing_id, ticker, mode, status, findings, "
            "risk_review, approved_change_ids, proposals, tokens, error, started_at, finished_at) "
            "VALUES (:run_id, :filing_id, :ticker, :mode, :status, :findings, :risk_review, "
            "from_json(:approved, 'array<string>'), :proposals, :tokens, :error, "
            ":started_at, current_timestamp())",
            {**row, "findings": json.dumps(row["findings"]),
             "risk_review": json.dumps(row["risk_review"]),
             "approved": json.dumps(row["approved_change_ids"]),
             "proposals": json.dumps(row["proposals"])},
        )


@dataclass
class MemorySink:
    requests: list[dict] = field(default_factory=list)
    runs: list[dict] = field(default_factory=list)

    def request(self, row):
        self.requests.append(row)

    def run(self, row):
        self.runs.append(row)


def now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")
