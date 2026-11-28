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
import datetime as dt
import json
import os
import sys
from dataclasses import astuple, dataclass

import requests
from dotenv import load_dotenv

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.backend import warehouse  # noqa: E402

load_dotenv()

# ticker -> (cik, fiscal year end month). Must match _COMPANIES in the MCP server.
COMPANIES = {
    "AAPL": (320193, 9),
    "MSFT": (789019, 6),
    "NVDA": (1045810, 1),
}

TAXONOMY = "us-gaap"
FACTS_URL = "https://data.sec.gov/api/xbrl/companyfacts/CIK{cik:010d}.json"

# Day-count windows for classifying a reported duration.
ANNUAL = (300, 400)
QUARTER = (60, 120)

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


@dataclass(frozen=True)
class Fact:
    ticker: str
    cik: int
    fiscal_year: int
    fiscal_period: str
    tag: str
    label: str
    value: float
    unit: str
    start_date: dt.date | None
    end_date: dt.date
    form: str


def fiscal_year_of(d: dt.date, fy_end_month: int) -> int:
    """The fiscal year a date belongs to, for a company whose year ends in that month."""
    return d.year if d.month <= fy_end_month else d.year + 1


def fiscal_quarter_of(d: dt.date, fy_end_month: int) -> int:
    months_in = (d.month - fy_end_month - 1) % 12 + 1
    return (months_in + 2) // 3


def classify(start: dt.date | None, end: dt.date, fy_end_month: int) -> str | None:
    """Return the fiscal period label, or None if this fact should be dropped."""
    quarter = fiscal_quarter_of(end, fy_end_month)

    if start is None:
        # An instant — a balance sheet item. The year-end balance is the annual one.
        return "FY" if quarter == 4 else f"Q{quarter}"

    days = (end - start).days
    if ANNUAL[0] <= days <= ANNUAL[1]:
        return "FY"
    if QUARTER[0] <= days <= QUARTER[1]:
        return f"Q{quarter}"
    # Six- and nine-month cumulative figures. Keeping them would make SUM() lie.
    return None


def fetch(cik: int, contact: str) -> dict:
    r = requests.get(
        FACTS_URL.format(cik=cik),
        headers={"User-Agent": f"sec-filing-assistant {contact}"},
        timeout=120,
    )
    r.raise_for_status()
    return r.json()


def flatten(ticker: str, payload: dict) -> list[Fact]:
    cik, fy_end_month = COMPANIES[ticker]
    taxonomy = payload.get("facts", {}).get(TAXONOMY, {})

    # (tag, unit, start, end) -> (filed, Fact). Latest filing wins: a restatement
    # should replace the figure it restates, not sit beside it.
    best: dict[tuple, tuple[str, Fact]] = {}

    for tag, body in taxonomy.items():
        label = body.get("label") or tag
        for unit, entries in body.get("units", {}).items():
            for e in entries:
                if e.get("form") not in ("10-K", "10-Q"):
                    continue
                if e.get("val") is None or not e.get("end"):
                    continue

                end = dt.date.fromisoformat(e["end"])
                start = dt.date.fromisoformat(e["start"]) if e.get("start") else None

                period = classify(start, end, fy_end_month)
                if period is None:
                    continue

                key = (tag, unit, start, end)
                filed = e.get("filed", "")
                if key in best and best[key][0] >= filed:
                    continue

                best[key] = (
                    filed,
                    Fact(
                        ticker=ticker,
                        cik=cik,
                        fiscal_year=fiscal_year_of(end, fy_end_month),
                        fiscal_period=period,
                        tag=tag,
                        label=label,
                        value=float(e["val"]),
                        unit=unit,
                        start_date=start,
                        end_date=end,
                        form=e["form"],
                    ),
                )

    return [fact for _, fact in best.values()]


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
