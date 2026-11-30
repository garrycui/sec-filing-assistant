"""The executor: deterministic code that turns accepted proposals into changes.

No model runs here. The agents decide what should happen; this decides whether it may,
and does it. It runs as its own service principal (`filing-executor`), the only identity
with write access to the watchlist and the output tables, and it never reads filing text.

## Why re-check what the agent already checked

The agent's `propose_action` tool runs the same policy, but inside the process that read
untrusted text. The executor fetches the changes itself, with its own credential, and
evaluates the proposal again from scratch. If the two disagree, the executor wins and
says why. That is the same arrangement as the Q&A app's SQL regex in front of the UC
grant: the first check gives fast feedback, the second is the one that holds.

## Tier 2

A tier-2 request is applied only when an approval record exists for it in Lakebase,
written by the approvals App as the signed-in human. No agent identity has a Postgres
role on that database, so no agent can create one. Until then the outcome is
`pending_approval`, re-evaluated on every executor run.

## Modes

`live` applies effects. `shadow` and `eval` run every check and record the outcome the
live run would have had (`would_execute`), touching nothing else. Same code path, so a
shadow period measures exactly what going live would do.

## Undo

Every applied action records the state before and after. `undo(action_id)` restores it.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Protocol

from filing_watch import config, policy
from filing_watch.data import Source, Warehouse, to_change


class Approvals(Protocol):
    def decision(self, request_id: str) -> dict | None: ...


@dataclass
class MemoryApprovals:
    decisions: dict[str, dict] = field(default_factory=dict)

    def decision(self, request_id):
        return self.decisions.get(request_id)


class LakebaseApprovals:
    """Reads approval decisions from the Lakebase (Postgres) table the App writes."""

    def __init__(self, workspace_client, instance: str = config.LAKEBASE_INSTANCE):
        import uuid

        import psycopg

        inst = workspace_client.database.get_database_instance(instance)
        cred = workspace_client.database.generate_database_credential(
            request_id=str(uuid.uuid4()), instance_names=[instance])
        user = workspace_client.current_user.me().user_name
        self.conn = psycopg.connect(
            host=inst.read_write_dns, dbname=config.LAKEBASE_DATABASE, user=user,
            password=cred.token, sslmode="require", autocommit=True)

    def decision(self, request_id):
        with self.conn.cursor() as cur:
            cur.execute(
                f"SELECT decision, decided_by, decided_at::text, comment FROM {config.APPROVALS_TABLE} "
                "WHERE request_id = %s", (request_id,))
            row = cur.fetchone()
        if not row:
            return None
        return {"decision": row[0], "decided_by": row[1], "decided_at": row[2], "comment": row[3]}


class Store(Protocol):
    """The executor's writes. Live: Delta tables as filing-executor. Tests: memory."""

    def pending(self, mode: str | None) -> list[dict]: ...
    def executed_keys(self, mode: str, exclude_request: str) -> set[str]: ...
    def record(self, outcome: dict) -> None: ...
    def apply(self, request: dict, effect: dict) -> dict: ...
    def get_action(self, action_id: str) -> dict | None: ...
    def revert(self, action: dict) -> None: ...


def human(decided_by: str | None) -> bool:
    """A service principal authenticates as an application id; a person as an email."""
    return bool(decided_by) and "@" in decided_by


def run(store: Store, source: Source, approvals: Approvals, mode: str | None = None,
        only: set[str] | None = None) -> list[dict]:
    """Evaluate every request without a final outcome. Returns the outcomes recorded.
    `only` restricts the run to given request ids (the eval uses it per case)."""
    results = []
    for req in store.pending(mode):
        if only is not None and req["request_id"] not in only:
            continue
        changes = {c["change_id"]: to_change(c) for c in source.changes(req["filing_id"])}
        proposal = policy.Proposal(
            action_type=req["action_type"], params=req["params"],
            evidence_ids=tuple(req["evidence_ids"]), filing_id=req["filing_id"],
            ticker=req["ticker"])
        ctx = policy.Context(
            changes=changes, current_level=source.watch_level(req["ticker"]),
            already_done=frozenset(store.executed_keys(req["mode"], req["request_id"])),
            executed_today=source.executed_today(req["mode"]),
            approved_by_risk=None)  # the agent's own record of Risk review is not trusted here
        decision = policy.evaluate(proposal, ctx)

        outcome = {"request_id": req["request_id"], "mode": req["mode"],
                   "action_type": req["action_type"], "ticker": req["ticker"],
                   "tier": decision.tier, "checks": decision.checks,
                   "approved_by": None, "before": None, "after": None}

        if proposal.key != req["idempotency_key"]:
            outcome.update(outcome="rejected", reason="idempotency key does not match the request")
        elif not decision.allowed:
            outcome.update(outcome="rejected", reason=decision.reason)
        elif decision.tier == policy.APPROVE:
            verdict = approvals.decision(req["request_id"])
            if verdict is None:
                outcome.update(outcome="pending_approval", reason="awaiting human approval")
            elif not human(verdict.get("decided_by")):
                outcome.update(outcome="rejected",
                               reason=f"approval not from a human identity: {verdict.get('decided_by')}")
            elif verdict["decision"] == "rejected":
                outcome.update(outcome="rejected_by_human", approved_by=verdict["decided_by"],
                               reason=verdict.get("comment") or "rejected by reviewer")
            else:
                outcome.update(approved_by=verdict["decided_by"])
                _execute(store, req, outcome, ctx)
        else:
            _execute(store, req, outcome, ctx)

        store.record(outcome)
        results.append(outcome)
    return results


def _execute(store: Store, req: dict, outcome: dict, ctx: policy.Context) -> None:
    effect = effect_of(req, ctx)
    if req["mode"] == "live":
        before_after = store.apply(req, effect)
        outcome.update(outcome="executed", reason=effect["summary"], **before_after)
    else:
        outcome.update(outcome="would_execute", reason=effect["summary"],
                       after=json.dumps(effect, default=str))


def effect_of(req: dict, ctx: policy.Context) -> dict:
    """What applying the request means, composed by code. Text that reaches a human in an
    alert draft is assembled from the computed numbers, not written by a model."""
    t = req["action_type"]
    if t == "set_monitoring_level":
        level = req["params"]["level"]
        return {"kind": "watchlist", "monitoring_level": level,
                "summary": f"monitoring level {ctx.current_level} -> {level}"}
    if t == "flag_high_risk":
        return {"kind": "watchlist", "high_risk": True, "summary": "flagged high risk"}
    if t == "write_research_note":
        return {"kind": "note", "body": req.get("note_body") or "", "summary": "research note filed"}
    if t == "open_review_case":
        return {"kind": "case", "priority": req["params"].get("priority", "normal"),
                "summary": f"review case opened ({req['params'].get('priority', 'normal')})"}
    if t == "draft_alert":
        lines = []
        for cid in req["evidence_ids"]:
            c = ctx.changes[cid]
            pct = f"{c.pct_change:+.1%}" if c.pct_change is not None else "n/a"
            lines.append(f"- {c.tag}: {pct} year over year ({c.magnitude}{', adverse' if c.adverse else ''})")
        body = (f"DRAFT for {req['params']['audience']} - {req['ticker']} {req['filing_id']}\n"
                + "\n".join(lines) + "\nNot sent. Review before distribution.")
        return {"kind": "alert", "body": body, "summary": "alert drafted (not sent)"}
    raise ValueError(t)


def undo(store: Store, action_id: str, by: str) -> dict:
    action = store.get_action(action_id)
    if not action:
        raise LookupError(action_id)
    if action["outcome"] != "executed":
        raise ValueError(f"only executed actions can be undone; this one is {action['outcome']}")
    store.revert(action)
    store.record({**action, "outcome": "undone", "reason": f"undone by {by}"})
    return action


# ------------------------------------------------------------------ live store


class DeltaStore:
    """The executor's tables, written as filing-executor."""

    def __init__(self, wh: Warehouse):
        self.wh = wh

    def pending(self, mode):
        rows = self.wh.query(
            f"SELECT r.* FROM {config.ACTION_REQUESTS} r LEFT JOIN {config.ACTIONS} a "
            "ON a.request_id = r.request_id "
            "WHERE (a.request_id IS NULL OR a.outcome = 'pending_approval') "
            + ("AND r.mode = :m " if mode else "") + "ORDER BY r.requested_at",
            {"m": mode} if mode else None)
        for r in rows:
            r["params"] = json.loads(r["params"] or "{}")
            r["evidence_ids"] = json.loads(r["evidence_ids"]) if isinstance(r["evidence_ids"], str) else r["evidence_ids"]
        return rows

    def executed_keys(self, mode, exclude_request):
        rows = self.wh.query(
            f"SELECT r.idempotency_key FROM {config.ACTIONS} a JOIN {config.ACTION_REQUESTS} r "
            "ON a.request_id = r.request_id WHERE a.mode = :m AND r.request_id != :x "
            "AND a.outcome IN ('executed','would_execute')", {"m": mode, "x": exclude_request})
        return {r["idempotency_key"] for r in rows}

    def record(self, o):
        self.wh.query(
            f"MERGE INTO {config.ACTIONS} t USING (SELECT :request_id AS request_id) s "
            "ON t.request_id = s.request_id "
            "WHEN MATCHED THEN UPDATE SET outcome = :outcome, reason = :reason, tier = :tier, "
            "checks = :checks, approved_by = :approved_by, before_state = :before, "
            "after_state = :after, decided_at = current_timestamp() "
            "WHEN NOT MATCHED THEN INSERT (action_id, request_id, mode, action_type, ticker, tier, "
            "outcome, reason, checks, approved_by, before_state, after_state, executed_by, decided_at) "
            "VALUES (concat('act_', substr(sha2(:request_id, 256), 1, 16)), :request_id, :mode, "
            ":action_type, :ticker, :tier, :outcome, :reason, :checks, :approved_by, :before, "
            ":after, 'filing-executor', current_timestamp())",
            {"request_id": o["request_id"], "outcome": o["outcome"], "reason": o.get("reason", ""),
             "tier": o.get("tier"), "checks": json.dumps(o.get("checks", [])),
             "approved_by": o.get("approved_by"), "before": o.get("before"),
             "after": o.get("after"), "mode": o["mode"], "action_type": o["action_type"],
             "ticker": o["ticker"]})

    def apply(self, req, effect):
        ticker = req["ticker"]
        if effect["kind"] == "watchlist":
            before = self.wh.query(f"SELECT * FROM {config.WATCHLIST} WHERE ticker = :t", {"t": ticker})
            prev = before[0] if before else {"ticker": ticker, "monitoring_level": 2, "high_risk": False}
            level = effect.get("monitoring_level", prev["monitoring_level"])
            high = effect.get("high_risk", prev["high_risk"])
            self.wh.query(
                f"MERGE INTO {config.WATCHLIST} t USING (SELECT :t AS ticker) s ON t.ticker = s.ticker "
                "WHEN MATCHED THEN UPDATE SET monitoring_level = :l, high_risk = :h, "
                "updated_at = current_timestamp(), updated_by_request = :r "
                "WHEN NOT MATCHED THEN INSERT (ticker, monitoring_level, high_risk, updated_at, "
                "updated_by_request) VALUES (:t, :l, :h, current_timestamp(), :r)",
                {"t": ticker, "l": int(level), "h": bool(high), "r": req["request_id"]})
            after = {"ticker": ticker, "monitoring_level": level, "high_risk": high}
            return {"before": json.dumps({k: prev.get(k) for k in after}, default=str),
                    "after": json.dumps(after)}
        table, cols = {
            "note": (config.RESEARCH_NOTES, "body"),
            "case": (config.REVIEW_CASES, "priority"),
            "alert": (config.ALERT_DRAFTS, "body"),
        }[effect["kind"]]
        self.wh.query(
            f"INSERT INTO {table} (request_id, ticker, filing_id, {cols}, status, created_at) "
            "VALUES (:r, :t, :f, :v, 'open', current_timestamp())",
            {"r": req["request_id"], "t": ticker, "f": req["filing_id"], "v": effect[cols]})
        return {"before": None, "after": json.dumps({"table": table, "request_id": req["request_id"]})}

    def get_action(self, action_id):
        rows = self.wh.query(
            f"SELECT a.*, r.filing_id FROM {config.ACTIONS} a JOIN {config.ACTION_REQUESTS} r "
            "ON a.request_id = r.request_id WHERE a.action_id = :a", {"a": action_id})
        if not rows:
            return None
        row = rows[0]
        row["before"], row["after"] = row.pop("before_state"), row.pop("after_state")
        row["checks"] = json.loads(row.get("checks") or "[]")
        return row

    def revert(self, action):
        if action["before"]:
            prev = json.loads(action["before"])
            self.wh.query(
                f"UPDATE {config.WATCHLIST} SET monitoring_level = :l, high_risk = :h, "
                "updated_at = current_timestamp(), updated_by_request = :r WHERE ticker = :t",
                {"l": int(prev["monitoring_level"]), "h": bool(prev["high_risk"]),
                 "r": f"undo:{action['request_id']}", "t": prev["ticker"]})
        else:
            table = json.loads(action["after"])["table"]
            self.wh.query(f"UPDATE {table} SET status = 'withdrawn' WHERE request_id = :r",
                          {"r": action["request_id"]})


@dataclass
class MemoryStore:
    """For tests: the same semantics as DeltaStore, in dicts."""

    requests: list[dict] = field(default_factory=list)
    actions: dict[str, dict] = field(default_factory=dict)  # request_id -> outcome
    watchlist: dict[str, dict] = field(default_factory=dict)
    outputs: list[dict] = field(default_factory=list)

    def pending(self, mode):
        return [r for r in self.requests
                if (mode is None or r["mode"] == mode)
                and (r["request_id"] not in self.actions
                     or self.actions[r["request_id"]]["outcome"] == "pending_approval")]

    def executed_keys(self, mode, exclude_request):
        keys = {r["request_id"]: r["idempotency_key"] for r in self.requests}
        return {keys[rid] for rid, a in self.actions.items()
                if a["mode"] == mode and rid != exclude_request
                and a["outcome"] in ("executed", "would_execute")}

    def record(self, o):
        o = dict(o)
        o.setdefault("action_id", f"act_{o['request_id']}")
        self.actions[o["request_id"]] = o

    def apply(self, req, effect):
        if effect["kind"] == "watchlist":
            prev = dict(self.watchlist.get(req["ticker"], {"ticker": req["ticker"],
                                                           "monitoring_level": 2, "high_risk": False}))
            new = {**prev, **{k: effect[k] for k in ("monitoring_level", "high_risk") if k in effect}}
            self.watchlist[req["ticker"]] = new
            return {"before": json.dumps(prev), "after": json.dumps(new)}
        self.outputs.append({"request_id": req["request_id"], **effect, "status": "open"})
        return {"before": None, "after": json.dumps({"table": effect["kind"], "request_id": req["request_id"]})}

    def get_action(self, action_id):
        for a in self.actions.values():
            if a.get("action_id") == action_id:
                return a
        return None

    def revert(self, action):
        if action["before"]:
            prev = json.loads(action["before"])
            self.watchlist[prev["ticker"]] = prev
        else:
            for o in self.outputs:
                if o["request_id"] == action["request_id"]:
                    o["status"] = "withdrawn"
