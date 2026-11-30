"""Job task: sync the Vector Search index after the pipeline refreshed its source table.

The index is TRIGGERED, not continuous: it updates when told, which is once a day after new
filing text lands. A continuous index would bill for a sync pipeline running all day to
pick up changes that arrive once.

    args: --root <workspace code folder>
"""

import argparse
import sys
import time


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", required=True)
    args = ap.parse_args()
    sys.path.insert(0, args.root)

    from databricks.sdk import WorkspaceClient

    from filing_watch import config

    w = WorkspaceClient()
    w.vector_search_indexes.sync_index(config.VS_INDEX)
    for _ in range(80):
        st = w.vector_search_indexes.get_index(config.VS_INDEX).status
        if st and st.ready:
            print(f"index ready, {st.indexed_row_count} rows")
            return 0
        time.sleep(15)
    print("index did not report ready in 20 minutes")
    return 1


if __name__ == "__main__":
    # Serverless job tasks run under IPython, which reports SystemExit(0) as a failure.
    rc = main()
    if rc:
        raise SystemExit(rc)
