"""Databricks SQL access for the structured half of the assistant.

The model writes SQL here, which is the dangerous part of any text-to-SQL feature. Three
constraints, enforced in code rather than asked for in a prompt:

1. **The model never names a table.** Its query may reference exactly one relation,
   `facts`, which we define as a CTE that is already filtered to the session's tenant.
   It is the same principle as the retrieval tool: the capability to reach another
   company's data is absent from the interface, not discouraged by instructions.

2. **Read-only, single statement.** Anything that is not a lone SELECT is rejected before
   it reaches the warehouse. This is belt-and-braces — the token should also belong to a
   principal with read-only grants in Unity Catalog — but code is the layer we control.

3. **Always bounded.** A LIMIT is injected when the model did not write one, so a
   mistaken join cannot drag a million rows back through the tool result.

Unity Catalog is the layer that makes claim 2 real in production: a token whose principal
has SELECT and nothing else. This module assumes that and does not rely on it.
"""

import logging
import os
import re

from databricks import sql
from dotenv import load_dotenv

load_dotenv()

# The connector logs every HTTP round trip at INFO. In an MCP server that writes
# its protocol to stdout and its diagnostics to stderr, that buries the tool trace
# in several hundred lines of thrift chatter.
logging.getLogger("databricks").setLevel(logging.WARNING)

HOST = os.environ.get("DATABRICKS_HOST", "").replace("https://", "").rstrip("/")
TOKEN = os.environ.get("DATABRICKS_TOKEN", "")
HTTP_PATH = os.environ.get("DATABRICKS_HTTP_PATH", "")

CATALOG = os.environ.get("DATABRICKS_CATALOG", "workspace")
SCHEMA = os.environ.get("DATABRICKS_SCHEMA", "sec")
TABLE = f"{CATALOG}.{SCHEMA}.financials"

MAX_ROWS = 200

# Rejected outright. Spark SQL has no business doing any of this from a chat tool.
FORBIDDEN = re.compile(
    r"\b(INSERT|UPDATE|DELETE|MERGE|DROP|CREATE|ALTER|TRUNCATE|GRANT|REVOKE|COPY|"
    r"REFRESH|CACHE|SET|USE|ANALYZE|OPTIMIZE|VACUUM|RESTORE|MSCK)\b",
    re.IGNORECASE,
)

# The only relation the model is allowed to name.
ALLOWED_RELATION = "facts"


class UnsafeQuery(Exception):
    """The model's SQL failed a constraint. Returned to it as a correctable error."""


def configured() -> bool:
    return bool(HOST and TOKEN and HTTP_PATH)


def _strip_comments(sql_text: str) -> str:
    # Comments are the classic way to smuggle a second statement past a naive check.
    sql_text = re.sub(r"/\*.*?\*/", " ", sql_text, flags=re.S)
    sql_text = re.sub(r"--[^\n]*", " ", sql_text)
    return sql_text.strip()


def validate(sql_text: str) -> str:
    """Return the cleaned query, or raise UnsafeQuery explaining what is wrong."""
    cleaned = _strip_comments(sql_text).rstrip(";").strip()

    if not cleaned:
        raise UnsafeQuery("empty query")

    if ";" in cleaned:
        raise UnsafeQuery("only a single statement is allowed")

    if not re.match(r"^\s*SELECT\b", cleaned, re.IGNORECASE):
        raise UnsafeQuery("the query must start with SELECT")

    if FORBIDDEN.search(cleaned):
        raise UnsafeQuery("only read-only SELECT queries are allowed")

    # Every relation the query reads must be the tenant-scoped CTE. Catching the
    # table name directly is the case that matters: it would bypass the filter.
    for ref in re.findall(r"\b(?:FROM|JOIN)\s+([A-Za-z_][\w.]*)", cleaned, re.IGNORECASE):
        if ref.lower() != ALLOWED_RELATION:
            raise UnsafeQuery(
                f"unknown relation {ref!r}; query the `facts` relation only "
                "(it is already scoped to this company)"
            )

    return cleaned


def scoped(sql_text: str, tenant_id: str) -> str:
    """Wrap a validated query so `facts` resolves to this tenant's rows only."""
    query = validate(sql_text)

    if not re.search(r"\bLIMIT\s+\d+\s*$", query, re.IGNORECASE):
        query = f"{query} LIMIT {MAX_ROWS}"

    # The tenant goes in as a parameter, never as interpolated text.
    return f"WITH facts AS (SELECT * FROM {TABLE} WHERE ticker = ?)\n{query}"


def run(sql_text: str, tenant_id: str) -> tuple[list[str], list[tuple]]:
    """Execute a model-written query, scoped to one tenant. Returns (columns, rows)."""
    if not tenant_id:
        raise ValueError("tenant_id is required — refusing to run an unscoped query")
    if not configured():
        raise RuntimeError(
            "Databricks is not configured; set DATABRICKS_HOST, DATABRICKS_TOKEN "
            "and DATABRICKS_HTTP_PATH in .env"
        )

    statement = scoped(sql_text, tenant_id)

    with sql.connect(
        server_hostname=HOST, http_path=HTTP_PATH, access_token=TOKEN
    ) as conn:
        with conn.cursor() as cur:
            cur.execute(statement, [tenant_id])
            columns = [d[0] for d in cur.description]
            rows = cur.fetchmany(MAX_ROWS)

    return columns, [tuple(r) for r in rows]


def as_table(columns: list[str], rows: list[tuple]) -> str:
    """Render results for a tool result — compact, and honest about truncation."""
    if not rows:
        return "No rows matched."

    widths = [
        max(len(str(c)), *(len(str(r[i])) for r in rows)) for i, c in enumerate(columns)
    ]
    out = [" | ".join(str(c).ljust(w) for c, w in zip(columns, widths))]
    out.append("-+-".join("-" * w for w in widths))
    for r in rows:
        out.append(" | ".join(str(v).ljust(w) for v, w in zip(r, widths)))

    if len(rows) >= MAX_ROWS:
        out.append(f"({MAX_ROWS}-row limit reached; the result may be incomplete)")
    return "\n".join(out)
