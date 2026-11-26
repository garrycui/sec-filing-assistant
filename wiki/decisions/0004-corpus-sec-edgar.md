# 0004 — Corpus: SEC EDGAR filings + XBRL facts

**Date:** 2026-11-23 · **Status:** accepted

## Context
Needed a corpus that is real, public, free, scriptable, needs no account, and that has
**both** a narrative half and a numeric half — so the two-data-path architecture is
justified by the data rather than invented for the demo.

## Decision
SEC EDGAR, for both halves, across three companies (AAPL, MSFT, NVDA):

- **Unstructured** — 10-K annual reports. EDGAR serves these as HTML;
  `scripts/fetch_corpus.py` saves the HTML and optionally renders it to PDF so the
  Textract path is genuinely exercised. 10-K tables are messy and span pages, which is
  exactly the hard case worth testing.
- **Structured** — the quarterly *Financial Statement Data Sets*: `sub.txt` (one row per
  XBRL submission) and `num.txt` (one row per reported figure), tab-delimited inside a ZIP.
  These load straight into Delta tables.

## Why this over the alternatives
- **NIST / OWASP PDFs** — guaranteed real PDFs and on-topic for guardrails, but no numeric
  companion, so the structured path would have been decoration.
- **arXiv** — plentiful PDFs, but questions over them are not the kind an enterprise buyer asks.
- Three companies give a genuine **multi-tenant isolation** test: `tenant_id` metadata on
  every chunk, the filter enforced server-side, and a test asserting that a query scoped to
  AAPL can never surface an NVDA chunk.

## Consequences
- SEC requires a contact string in the `User-Agent` on automated requests and rate-limits
  clients. Set `SEC_CONTACT` in `.env`; the fetch script throttles itself.
- The SEC states it cannot guarantee the data sets' accuracy — they come from filer
  submissions and extraction can introduce errors. Golden-set answers are verified against
  the filing itself, not against the data set.
- The `num.txt` layout changed in Dec 2024: primary financial statements only, plus a new
  `segments` field. Pin to a known quarter and record which one in the loader.
