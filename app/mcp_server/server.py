"""MCP server exposing the assistant's tools.

Run standalone (any MCP client can drive it, Claude Code included):

    AICHAT_PRINCIPAL=analyst-aapl AICHAT_TENANT_ID=AAPL python -m app.mcp_server.server

Or let app/backend/orchestrator.py spawn it over stdio.

## The security design

`tenant_id` is **not a tool parameter**. It is read once, at startup, from the process
environment, which the orchestrator fills from the authenticated session. Consequences:

- The tool schemas the model sees contain no tenant field, so the model has no way to
  express a cross-tenant request — not by choice, not by mistake, not under injection.
  There is nothing to jailbreak, because the capability is absent from the interface.
- One server process per session. That is the normal MCP deployment shape (stdio, child
  process) and maps cleanly onto one Lambda invocation per session.
- The entitlement check runs here too, not only in the orchestrator. The server is
  reachable by other MCP clients, so it cannot assume a trustworthy caller.

This is the difference between "the prompt tells the model not to" and "the model
cannot". Only the second one survives an adversary.
"""

import os
import sys

from mcp.server.mcpserver import MCPServer

from app.backend import entitlements, retrieve, warehouse

# Resolved once, at import. Never re-read, never overridable by a tool argument.
PRINCIPAL = os.environ.get("AICHAT_PRINCIPAL", "")
TENANT_ID = os.environ.get("AICHAT_TENANT_ID", "")

# Static company facts. DynamoDB in Phase 7; the shape is what matters now.
_COMPANIES = {
    "AAPL": {"name": "Apple Inc.", "cik": 320193, "fiscal_year_end": "late September"},
    "MSFT": {"name": "Microsoft Corporation", "cik": 789019, "fiscal_year_end": "30 June"},
    "NVDA": {"name": "NVIDIA Corporation", "cik": 1045810, "fiscal_year_end": "late January"},
}

# Must stay in step with KEEP_ITEMS in scripts/ingest.py, or the model will be
# offered filters that match nothing. tests/test_mcp_server.py asserts that.
SECTIONS = [
    "business",
    "risk_factors",
    "properties",
    "legal_proceedings",
    "market_for_equity",
    "mda",
    "market_risk",
    "financial_statements",
    "controls_and_procedures",
]

server = MCPServer(
    name="sec-filings",
    instructions=(
        "Tools for answering questions about one company's SEC filings. "
        "Which company is fixed by the session and cannot be changed by a tool call."
    ),
)


@server.tool(
    description=(
        "Search the current company's 10-K filings and return the most relevant "
        "passages with citations. Use this for anything narrative: business "
        "description, risk factors, management discussion, legal proceedings. "
        "Do not use it for precise financial figures — use query_financials."
    ),
)
def retrieve_filings(
    query: str,
    fiscal_year: int | None = None,
    section: str | None = None,
) -> str:
    """Search filings.

    Args:
        query: What to look for, in natural language.
        fiscal_year: Restrict to one fiscal year, e.g. 2024. Omit to search all.
        section: Restrict to one 10-K section. One of: business, risk_factors,
            properties, legal_proceedings, market_for_equity, mda, market_risk,
            financial_statements, controls_and_procedures.
    """
    entitlements.authorize(PRINCIPAL, TENANT_ID)

    if section is not None and section not in SECTIONS:
        # Give the model a correctable error rather than an empty result set it
        # would otherwise interpret as "the filing does not discuss this".
        return f"Unknown section {section!r}. Valid sections: {', '.join(SECTIONS)}"

    chunks = retrieve.retrieve(
        query,
        TENANT_ID,
        fiscal_year=fiscal_year,
        section=section,
    )

    if not chunks:
        return "No matching passages found. Try a broader query or drop the filters."

    parts = []
    for i, c in enumerate(chunks, start=1):
        parts.append(f"[{i}] {c.cite()}  (relevance {c.score:.3f})\n{c.text}")
    return "\n\n".join(parts)


@server.tool(
    description=(
        "Basic facts about the company this session covers: legal name, SEC CIK, "
        "and when its fiscal year ends. Call this when a question depends on the "
        "fiscal calendar, since fiscal and calendar years rarely line up."
    ),
)
def get_company() -> str:
    """Return identifying facts about the session's company."""
    entitlements.authorize(PRINCIPAL, TENANT_ID)

    facts = _COMPANIES.get(TENANT_ID)
    if not facts:
        return f"No company record for {TENANT_ID}."

    return (
        f"ticker: {TENANT_ID}\n"
        f"name: {facts['name']}\n"
        f"cik: {facts['cik']}\n"
        f"fiscal_year_end: {facts['fiscal_year_end']}"
    )


@server.tool(
    description=(
        "Run a read-only SQL query over this company's reported XBRL financial facts. "
        "Use this instead of retrieve_filings whenever the answer is a number.\n\n"
        "Query the relation `facts` and nothing else — it is already restricted to "
        "this company. Columns:\n"
        "  ticker (string), cik (bigint), fiscal_year (int),\n"
        "  fiscal_period (string: FY, Q1..Q4),\n"
        "  tag (string, the XBRL concept, e.g. 'Revenues', 'NetIncomeLoss', 'Assets'),\n"
        "  label (string, human-readable name), value (double),\n"
        "  unit (string, e.g. 'USD'), start_date (date), end_date (date),\n"
        "  form (string, e.g. '10-K')\n\n"
        "Example: SELECT fiscal_year, value FROM facts "
        "WHERE tag = 'Revenues' AND fiscal_period = 'FY' ORDER BY fiscal_year\n\n"
        "Companies change which XBRL concept they tag a figure with from year to "
        "year, so an exact tag match can show gaps that are not gaps in the "
        "business. When a series looks incomplete, widen it — "
        "`tag LIKE '%Revenue%'` — and read the label and end_date to see which "
        "concept was used in which year."
    ),
)
def query_financials(sql: str) -> str:
    """Query reported financial figures with SQL.

    Args:
        sql: A single read-only SELECT against the `facts` relation.
    """
    entitlements.authorize(PRINCIPAL, TENANT_ID)

    if not warehouse.configured():
        # Say so plainly rather than raising: the model should decline, not fall
        # back on narrative text for a number.
        return (
            "The financial warehouse is not configured, so exact figures are "
            "unavailable. Do not estimate the number from narrative text — say it "
            "cannot be retrieved."
        )

    try:
        columns, rows = warehouse.run(sql, TENANT_ID)
    except warehouse.UnsafeQuery as e:
        # A correctable error: tell the model exactly what rule it broke.
        return f"Query rejected: {e}"
    except Exception as e:
        return f"Query failed: {type(e).__name__}: {e}"

    return warehouse.as_table(columns, rows)


def main() -> int:
    if not PRINCIPAL or not TENANT_ID:
        print(
            "AICHAT_PRINCIPAL and AICHAT_TENANT_ID must both be set in the environment.",
            file=sys.stderr,
        )
        return 2

    try:
        entitlements.authorize(PRINCIPAL, TENANT_ID)
    except entitlements.NotEntitled as e:
        # Refuse to start rather than serve tools that will all fail. A client
        # should learn this at connect time.
        print(f"refusing to start: {e}", file=sys.stderr)
        return 1

    server.run(transport="stdio")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
