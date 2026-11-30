"""Job task 4 (and the whole executor job): apply accepted proposals.

Authenticates as filing-executor with the token from the secret scope: the job's own
identity is not used for data access, so what this task can change is exactly what that
principal was granted. Reads approval decisions from Lakebase.

    args: --root <workspace code folder> [--mode live|shadow|eval]
"""

import argparse
import json
import sys


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", required=True)
    ap.add_argument("--mode", default=None)
    ap.add_argument("--scope", default="filing-watch")
    args = ap.parse_args()
    sys.path.insert(0, args.root)

    from databricks.sdk import WorkspaceClient
    from databricks.sdk.runtime import dbutils

    from filing_watch import executor
    from filing_watch.data import LiveSource, Warehouse

    host = WorkspaceClient().config.host
    token = dbutils.secrets.get(args.scope, "executor_token")
    wh = Warehouse(token, host=host, warehouse_id=_warehouse())
    approvals = executor.LakebaseApprovals(wh.w)
    # Eval rows belong to the eval, which runs its own executor against its fixtures.
    modes = [args.mode] if args.mode else ["live", "shadow"]
    out = [o for m in modes
           for o in executor.run(executor.DeltaStore(wh), LiveSource(wh), approvals, mode=m)]
    for o in out:
        print(json.dumps({k: o.get(k) for k in ("request_id", "mode", "action_type", "outcome", "reason")}))
    print(f"{len(out)} request(s) evaluated")
    return 0


def _warehouse() -> str:
    from databricks.sdk import WorkspaceClient

    for wh in WorkspaceClient().warehouses.list():
        return wh.id
    raise RuntimeError("no SQL warehouse")


if __name__ == "__main__":
    # Serverless job tasks run under IPython, which reports SystemExit(0) as a failure.
    rc = main()
    if rc:
        raise SystemExit(rc)
