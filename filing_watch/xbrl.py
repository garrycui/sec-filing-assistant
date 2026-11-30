"""Flatten SEC XBRL companyfacts into one row per fact, keyed by the period it measures.

Shared by `scripts/load_financials.py` (the original one-shot loader) and the Filing Watch
Lakeflow pipeline, which runs the same logic on serverless compute. It lives here, free of
any Databricks client import, so the pipeline can import it without the SQL connector.

The data trap this exists to avoid is documented in `scripts/load_financials.py`: `fy`/`fp`
describe the filing a fact appeared in, not the period it measures.
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass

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
    import requests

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


