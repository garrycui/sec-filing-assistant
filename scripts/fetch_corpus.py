"""Fetch the RAG corpus: recent 10-K filings for three companies from SEC EDGAR.

    python scripts/fetch_corpus.py              # newest 10-K each
    python scripts/fetch_corpus.py --years 3    # three most recent each
    python scripts/fetch_corpus.py --pdf        # also render to PDF (needs weasyprint)

Writes corpus/raw/<ticker>/<fiscal-year>-10k.htm, and with --pdf the same path as .pdf.
The ticker doubles as tenant_id downstream, so retrieval isolation can be tested.

SEC requires a contact string in the User-Agent on automated requests and rate-limits
clients; set SEC_CONTACT in .env.
"""

import argparse
import os
import sys
import time
from pathlib import Path

import requests
from dotenv import load_dotenv

load_dotenv()

# tenant_id -> CIK
COMPANIES = {
    "AAPL": 320193,
    "MSFT": 789019,
    "NVDA": 1045810,
}

OUT_DIR = Path("corpus/raw")
THROTTLE_S = 0.2  # SEC allows up to 10 requests/second; stay well under it.


def session() -> requests.Session:
    contact = os.environ.get("SEC_CONTACT", "").strip()
    if not contact:
        sys.exit("SEC_CONTACT is not set. Put your email in .env — SEC rejects "
                 "automated requests without a contact in the User-Agent.")

    s = requests.Session()
    s.headers.update({
        "User-Agent": f"aws-ai-chatbot-lab/0.1 ({contact})",
        "Accept-Encoding": "gzip, deflate",
    })
    return s


def recent_10ks(s: requests.Session, cik: int, limit: int) -> list[dict]:
    """Return the `limit` most recent 10-K filings, newest first."""
    url = f"https://data.sec.gov/submissions/CIK{cik:010d}.json"
    r = s.get(url, timeout=30)
    r.raise_for_status()
    recent = r.json()["filings"]["recent"]

    out = []
    for form, accession, primary_doc, report_date in zip(
        recent["form"],
        recent["accessionNumber"],
        recent["primaryDocument"],
        recent["reportDate"],
    ):
        # "10-K/A" is an amendment, not the filing — exact match only.
        if form != "10-K":
            continue
        out.append({
            "accession": accession.replace("-", ""),
            "primary_doc": primary_doc,
            "fiscal_year": report_date[:4],
        })
        if len(out) >= limit:
            break
    return out


def download(s: requests.Session, cik: int, filing: dict, dest: Path) -> None:
    url = (f"https://www.sec.gov/Archives/edgar/data/{cik}/"
           f"{filing['accession']}/{filing['primary_doc']}")
    r = s.get(url, timeout=60)
    r.raise_for_status()
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(r.content)
    print(f"  {dest}  ({len(r.content) // 1024} KB)")


def to_pdf(html_path: Path) -> None:
    from weasyprint import HTML  # optional dependency

    pdf_path = html_path.with_suffix(".pdf")
    # base_url lets relative image/stylesheet refs inside the filing resolve.
    HTML(filename=str(html_path), base_url=str(html_path.parent)).write_pdf(str(pdf_path))
    print(f"  {pdf_path}")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--years", type=int, default=1, help="filings per company")
    ap.add_argument("--pdf", action="store_true", help="also render each filing to PDF")
    args = ap.parse_args()

    s = session()

    for ticker, cik in COMPANIES.items():
        print(f"{ticker} (CIK {cik})")
        for filing in recent_10ks(s, cik, args.years):
            dest = OUT_DIR / ticker / f"{filing['fiscal_year']}-10k.htm"
            if dest.exists():
                print(f"  {dest}  (cached)")
            else:
                download(s, cik, filing, dest)
                time.sleep(THROTTLE_S)

            if args.pdf and not dest.with_suffix(".pdf").exists():
                to_pdf(dest)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
