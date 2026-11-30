"""Load SEC XBRL company facts into the Delta table the query_financials tool queries.

    python scripts/load_financials.py --dry-run      # flatten locally, print a sample
    python scripts/load_financials.py                # create the table and load all tickers

Source is SEC's companyfacts API — one JSON document per company holding every XBRL
fact the company has ever reported. That is a far better source than the quarterly
Financial Statement Data Sets for this purpose: one request per company instead of
unzipping ~50MB archives, and it is already keyed by concept.

## The trap in this data

`fy` and `fp` in companyfacts describe **the filing the fact appeared in**, not the
period the fact measures. Apple's FY2016 revenue appears inside the FY2018 10-K as a
comparative, carrying `fy: 2018, fp: "FY"`. Copying those fields into a column named
`fiscal_year` would make the table quietly wrong in exactly the way a model cannot
detect — it would answer "2018 revenue: $215.6B" with a straight face.

So the fiscal period is derived from the fact's own `start`/`end` dates together with
the company's fiscal year end:

- fiscal_year — the fiscal year the period's end date falls in.
- fiscal_period — "FY" for a duration of roughly a year, "Q1".."Q4" for roughly a
  quarter. Instants (balance sheet items, which have no start date) are labelled by
  where the date sits in the fiscal year, so a year-end balance is "FY".
- Durations that are neither (six- and nine-month cumulative figures) are dropped.
  They are a minority and they make every aggregate ambiguous.

Rows are deduplicated on (tag, unit, start, end), keeping the most recently filed
value — that is the restated figure where one exists.

Only the `us-gaap` taxonomy is loaded. `dei` is filing metadata and `ffd` is
fund-specific; neither is what a financial question is about.
"""

import argparse
import os
import sys
from dataclasses import astuple

from dotenv import load_dotenv

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.backend import warehouse  # noqa: E402

load_dotenv()

from filing_watch.xbrl import (  # noqa: E402
    COMPANIES,
    Fact,
    fetch,
    flatten,
)

# Rows per INSERT statement. One statement per row is unusable here: every INSERT
# into a Delta table is a transaction that writes its own file, so 30k of them take
# hours and leave the table in thousands of fragments. A multi-row VALUES clause is
# one transaction, one file. 200 x 11 columns = 2,200 bound parameters per statement,
# comfortably inside the limit.
#
# The production answer is neither: stage the rows as Parquet in a Unity Catalog
# volume and COPY INTO. That is worth doing when the load grows past a few tens of
# thousands of rows; at this size it is machinery for its own sake.
INSERT_BATCH = 200


DDL = f"""
CREATE TABLE IF NOT EXISTS {warehouse.TABLE} (
  ticker        STRING  NOT NULL,
  cik           BIGINT,
  fiscal_year   INT,
  fiscal_period STRING,
  tag           STRING,
  label         STRING,
  value         DOUBLE,
  unit          STRING,
  start_date    DATE,
  end_date      DATE,
  form          STRING
)
USING DELTA
"""


# Loading data writes, and the running app's token deliberately cannot (see
# scripts/unity_catalog.py — it holds SELECT and nothing else). Ingestion is an
# operator action, so it uses the operator credential and says so when it is absent
# rather than failing later inside a CREATE TABLE.
ADMIN_TOKEN = os.environ.get("DATABRICKS_ADMIN_TOKEN") or warehouse.TOKEN


def load(facts_by_ticker: dict[str, list[Fact]]) -> None:
    from databricks import sql

    if not ADMIN_TOKEN:
        raise RuntimeError(
            "No write credential. Set DATABRICKS_ADMIN_TOKEN in .env — "
            "DATABRICKS_TOKEN is the app's read-only identity and cannot create "
            "or insert."
        )

    with sql.connect(
        server_hostname=warehouse.HOST,
        http_path=warehouse.HTTP_PATH,
        access_token=ADMIN_TOKEN,
    ) as conn:
        with conn.cursor() as cur:
            cur.execute(f"CREATE CATALOG IF NOT EXISTS {warehouse.CATALOG}")
            cur.execute(
                f"CREATE SCHEMA IF NOT EXISTS {warehouse.CATALOG}.{warehouse.SCHEMA}"
            )
            cur.execute(DDL)

            row_sql = "(" + ", ".join(["?"] * 11) + ")"

            for ticker, facts in facts_by_ticker.items():
                # Idempotent per ticker: a re-run replaces that company's rows and
                # leaves the others alone.
                cur.execute(
                    f"DELETE FROM {warehouse.TABLE} WHERE ticker = ?", [ticker]
                )

                rows = [astuple(f) for f in facts]
                for i in range(0, len(rows), INSERT_BATCH):
                    batch = rows[i : i + INSERT_BATCH]
                    values = ", ".join([row_sql] * len(batch))
                    params = [v for row in batch for v in row]
                    cur.execute(
                        f"INSERT INTO {warehouse.TABLE} VALUES {values}", params
                    )
                    print(
                        f"  {ticker}: {min(i + INSERT_BATCH, len(rows))}/{len(rows)}",
                        flush=True,
                    )

            cur.execute(
                f"SELECT ticker, count(*), min(fiscal_year), max(fiscal_year) "
                f"FROM {warehouse.TABLE} GROUP BY ticker ORDER BY ticker"
            )
            print("\nin the table now:")
            for row in cur.fetchall():
                print(f"  {row[0]}: {row[1]} rows, fiscal years {row[2]}–{row[3]}")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--tickers", nargs="*", default=list(COMPANIES))
    ap.add_argument(
        "--dry-run",
        action="store_true",
        help="Fetch and flatten, print what would be loaded, touch no warehouse.",
    )
    args = ap.parse_args()

    contact = os.environ.get("SEC_CONTACT", "")
    if not contact:
        print("SEC_CONTACT must be set — EDGAR rejects requests without a contact.")
        return 2

    if not args.dry_run and not warehouse.configured():
        print(
            "Databricks is not configured. Set DATABRICKS_HOST, DATABRICKS_TOKEN and "
            "DATABRICKS_HTTP_PATH in .env, or pass --dry-run."
        )
        return 2

    facts_by_ticker: dict[str, list[Fact]] = {}
    for ticker in args.tickers:
        if ticker not in COMPANIES:
            print(f"unknown ticker {ticker}; known: {', '.join(COMPANIES)}")
            return 2
        cik, _ = COMPANIES[ticker]
        print(f"fetching {ticker} (CIK {cik})...", flush=True)
        facts = flatten(ticker, fetch(cik, contact))
        facts_by_ticker[ticker] = facts
        print(f"  {len(facts)} facts after dedup")

    if args.dry_run:
        for ticker, facts in facts_by_ticker.items():
            annual = [
                f
                for f in facts
                if f.fiscal_period == "FY" and f.tag in ("Revenues", "NetIncomeLoss", "Assets")
            ]
            annual.sort(key=lambda f: (f.tag, f.fiscal_year))
            print(f"\n{ticker} — sample annual figures:")
            for f in annual[-12:]:
                print(
                    f"  {f.fiscal_year} {f.fiscal_period:3} {f.tag:16} "
                    f"{f.value:>20,.0f} {f.unit}  (period ends {f.end_date}, {f.form})"
                )
        print("\n--dry-run: nothing written.")
        return 0

    load(facts_by_ticker)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
