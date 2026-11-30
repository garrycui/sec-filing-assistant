"""Job task 3: send each company's newest unprocessed filing to the served agent.

Calls the Agent Framework endpoint rather than importing the graph, so the job exercises
exactly what is deployed, and every run lands in the endpoint's inference table and
MLflow traces. The job runs as its owner; the endpoint acts as filing-agent.

    args: --root <workspace code folder> --endpoint <name> --mode shadow|live
"""

import argparse
import json
import sys
import urllib.request


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", required=True)
    ap.add_argument("--endpoint", required=True)
    ap.add_argument("--mode", default="shadow")
    args = ap.parse_args()
    sys.path.insert(0, args.root)

    from databricks.sdk import WorkspaceClient

    from filing_watch import config

    w = WorkspaceClient()
    host = w.config.host.rstrip("/")
    headers = {"Content-Type": "application/json", **w.config.authenticate()}

    rows = w.statement_execution.execute_statement(
        warehouse_id=_warehouse(w), wait_timeout="50s",
        statement=f"""
        WITH newest AS (
          SELECT *, row_number() OVER (PARTITION BY ticker ORDER BY period_end DESC) AS rn
          FROM {config.GOLD_FILINGS})
        SELECT n.filing_id FROM newest n
        LEFT ANTI JOIN {config.AGENT_RUNS} r ON r.filing_id = n.filing_id AND r.mode = '{args.mode}'
        WHERE n.rn = 1""").result
    filings = [r[0] for r in (rows.data_array or [])] if rows else []
    print(f"{len(filings)} filing(s) to process in {args.mode} mode: {filings}")

    for filing in filings:
        body = {"input": [{"role": "user", "content": filing}], "custom_inputs": {"mode": args.mode}}
        req = urllib.request.Request(f"{host}/serving-endpoints/{args.endpoint}/invocations",
                                     data=json.dumps(body).encode(), headers=headers, method="POST")
        with urllib.request.urlopen(req, timeout=600) as r:
            out = json.load(r)
        print(json.dumps(out.get("custom_outputs", {}))[:600])
    return 0


def _warehouse(w) -> str:
    for wh in w.warehouses.list():
        return wh.id
    raise RuntimeError("no SQL warehouse")


if __name__ == "__main__":
    # Serverless job tasks run under IPython, which reports SystemExit(0) as a failure.
    rc = main()
    if rc:
        raise SystemExit(rc)
