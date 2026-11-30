"""Run the graph for one filing against the live tables, as the filing-agent identity.

Used by the served agent (filing_watch/agent.py), the eval and the CLI. The token comes
from FW_AGENT_TOKEN locally or DATABRICKS_TOKEN inside the serving container, where the
endpoint's environment holds only the agent's secret. The operator's admin token is
never read here.
"""

from __future__ import annotations

import os
import traceback

from filing_watch import config, graph, llm
from filing_watch.data import LiveSink, LiveSource, Warehouse, now


def agent_token() -> str:
    token = os.environ.get("FW_AGENT_TOKEN") or os.environ.get("DATABRICKS_TOKEN", "")
    if not token:
        raise RuntimeError("FW_AGENT_TOKEN (local) or DATABRICKS_TOKEN (serving) must be set")
    return token


def run_filing(filing_id: str, mode: str = "shadow", source=None, sink=None) -> dict:
    token = agent_token()
    wh = Warehouse(token) if source is None or sink is None else None
    source = source or LiveSource(wh)
    sink = sink or LiveSink(wh)
    app = graph.build(source, sink, llm.client(token))
    state = graph.initial_state(filing_id, mode)
    try:
        final = app.invoke(state)
    except Exception as e:
        # A failed run is still a record. Without it, "the agent did nothing" and "the
        # agent crashed" look identical in agent_runs.
        sink.run({"run_id": state["run_id"], "filing_id": filing_id, "ticker": "", "mode": mode,
                  "status": "error", "findings": [], "risk_review": {}, "approved_change_ids": [],
                  "proposals": [], "tokens": 0, "error": f"{type(e).__name__}: {str(e)[:500]}",
                  "started_at": state["started_at"]})
        traceback.print_exc()
        return {"run_id": state["run_id"], "filing_id": filing_id, "mode": mode,
                "status": "error", "error": str(e)[:500]}
    return {
        "run_id": final["run_id"], "filing_id": filing_id, "mode": mode,
        "status": final["status"], "tokens": final.get("tokens", 0),
        "findings": final.get("findings", []), "approved": final.get("approved", []),
        "proposals": final.get("proposals", []), "finished_at": now(),
    }


def summary(result: dict) -> str:
    lines = [f"{result['filing_id']} [{result['mode']}]: {result['status']}"]
    for f in result.get("findings", []):
        flag = "approved" if f["change_id"] in result.get("approved", []) else (
            "dropped: " + "; ".join(f["problems"]) if f.get("problems") else "not approved")
        lines.append(f"- finding {f['change_id']}: {f['summary'][:160]} ({flag})")
    for p in result.get("proposals", []):
        state = (f"accepted, tier {p['tier']}" if p["accepted"] else f"rejected: {p['reason']}")
        lines.append(f"- {p['action_type']} {p['params'] or ''} -> {state}")
    if result.get("error"):
        lines.append(f"error: {result['error']}")
    return "\n".join(lines)


if __name__ == "__main__":  # python -m filing_watch.runner NVDA-2027-Q2 shadow
    import json
    import sys

    from dotenv import load_dotenv

    load_dotenv()
    out = run_filing(sys.argv[1], sys.argv[2] if len(sys.argv) > 2 else "shadow")
    print(summary(out))
    print(json.dumps({k: out.get(k) for k in ("run_id", "status", "tokens")}))
    _ = config  # noqa
