"""End-to-end MCP transport test: spawn the real server as a child process and drive
it over stdio, the same way the orchestrator and any other MCP client would.

Slower than the in-process tests (it starts a Python interpreter) but still free — no
model call, no AWS call. This is what catches transport-level and packaging breakage
that in-process tests cannot see: a bad `PYTHONPATH`, an import that only fails in the
child, a renamed MCP field.
"""

import asyncio
import os

import pytest
from mcp import ClientSession
from mcp.client.stdio import stdio_client

os.environ.setdefault("KNOWLEDGE_BASE_ID", "kb-test")

from app.backend.entitlements import NotEntitled, Session  # noqa: E402
from app.backend.orchestrator import server_params  # noqa: E402


async def _with_server(principal: str, tenant_id: str, fn):
    session = Session(principal=principal, tenant_id=tenant_id)
    async with stdio_client(server_params(session)) as (read, write):
        async with ClientSession(read, write) as mcp:
            await mcp.initialize()
            return await fn(mcp)


def run(principal, tenant_id, fn):
    return asyncio.run(_with_server(principal, tenant_id, fn))


def test_server_starts_and_advertises_its_tools():
    async def check(mcp):
        return {t.name: list((t.input_schema or {}).get("properties", {})) for t in (await mcp.list_tools()).tools}

    schemas = run("analyst-aapl", "AAPL", check)

    assert set(schemas) == {"retrieve_filings", "get_company", "query_financials"}
    # The isolation property, asserted across the real transport this time.
    assert schemas["retrieve_filings"] == ["query", "fiscal_year", "section"]
    assert schemas["get_company"] == []


def test_tool_call_round_trips():
    async def call(mcp):
        return (await mcp.call_tool("get_company", {})).content[0].text

    out = run("analyst-aapl", "AAPL", call)

    assert "Apple Inc." in out
    assert "cik: 320193" in out


def test_query_financials_takes_sql_and_declines_without_a_warehouse():
    """With no warehouse, the tool must decline — not fall back on narrative text.

    The child calls load_dotenv(), which does not override variables already present
    in its environment, so blanking them here wins. Explicit, because otherwise this
    test passes or fails depending on whether whoever runs it has filled in .env.
    """

    async def call(mcp):
        return (
            await mcp.call_tool("query_financials", {"sql": "SELECT 1 FROM facts"})
        ).content[0].text

    params = server_params(Session(principal="analyst-aapl", tenant_id="AAPL"))
    params.env.update(
        {"DATABRICKS_HOST": "", "DATABRICKS_TOKEN": "", "DATABRICKS_HTTP_PATH": ""}
    )

    async def drive():
        async with stdio_client(params) as (read, write):
            async with ClientSession(read, write) as mcp:
                await mcp.initialize()
                return await call(mcp)

    out = asyncio.run(drive())

    assert "not configured" in out and "Do not estimate" in out


def test_unentitled_pairing_never_spawns_a_server():
    # Session construction is the gate, so an unauthorized request costs no
    # process, no tokens, nothing.
    with pytest.raises(NotEntitled):
        run("analyst-aapl", "NVDA", lambda mcp: None)


def test_tenant_reaches_the_child_only_through_the_environment():
    params = server_params(Session(principal="analyst-megacap", tenant_id="MSFT"))

    assert params.env["AICHAT_TENANT_ID"] == "MSFT"
    assert params.env["AICHAT_PRINCIPAL"] == "analyst-megacap"
    # The child gets AWS config and the KB id, and nothing else from the parent.
    leaked = [k for k in params.env if not k.startswith(("AWS_", "KNOWLEDGE_BASE_", "AICHAT_", "PYTHONPATH"))]
    assert leaked == []
