"""Job task 1: download each company's SEC companyfacts into the raw volume.

Runs daily on serverless job compute. Writes one file per company per day under
`<volume>/companyfacts/<YYYY-MM-DD>/<TICKER>.json`; the pipeline's Auto Loader picks up
only files it has not seen, so a re-run on the same day overwrites nothing it already read.

The EDGAR contact (SEC rejects anonymous clients) comes from the secret scope, never from
this repository.

    args: --root <workspace folder holding filing_watch/>  --volume </Volumes/...>
"""

import argparse
import datetime as dt
import json
import os
import sys


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", required=True)
    ap.add_argument("--volume", required=True)
    ap.add_argument("--scope", default="filing-watch")
    args = ap.parse_args()
    sys.path.insert(0, args.root)

    from databricks.sdk.runtime import dbutils

    from filing_watch import xbrl

    contact = dbutils.secrets.get(args.scope, "edgar_contact")
    day = dt.date.today().isoformat()
    out = os.path.join(args.volume, "companyfacts", day)
    os.makedirs(out, exist_ok=True)

    for ticker, (cik, _) in xbrl.COMPANIES.items():
        payload = xbrl.fetch(cik, contact)
        path = os.path.join(out, f"{ticker}.json")
        with open(path, "w", encoding="utf-8") as f:
            json.dump(payload, f)
        print(f"{ticker}: {os.path.getsize(path):,} bytes -> {path}")
    return 0


if __name__ == "__main__":
    # Serverless job tasks run under IPython, which reports SystemExit(0) as a failure.
    rc = main()
    if rc:
        raise SystemExit(rc)
