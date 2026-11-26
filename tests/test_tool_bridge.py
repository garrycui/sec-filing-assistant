"""The MCP → Bedrock toolConfig bridge.

This translation is hand-written now that the SDK tool runner is unavailable, so the
isolation property has to be re-asserted on this side of it: whatever the MCP server
advertises is what the model gets, and nothing is added along the way.
"""

import asyncio
import os

os.environ.setdefault("AICHAT_PRINCIPAL", "analyst-aapl")
os.environ.setdefault("AICHAT_TENANT_ID", "AAPL")
os.environ.setdefault("KNOWLEDGE_BASE_ID", "kb-test")

from app.backend.orchestrator import to_bedrock_tools  # noqa: E402
from app.mcp_server import server as srv  # noqa: E402


def bridged():
    return to_bedrock_tools(asyncio.run(srv.server.list_tools()))


def test_shape_matches_bedrock_toolconfig():
    cfg = bridged()

    assert cfg["toolChoice"] == {"auto": {}}
    for entry in cfg["tools"]:
        spec = entry["toolSpec"]
        assert set(spec) == {"name", "description", "inputSchema"}
        # Bedrock wants the JSON Schema nested under a "json" key, not inline.
        assert set(spec["inputSchema"]) == {"json"}


def test_bridge_adds_no_tenant_parameter():
    """The property the whole design rests on, checked after translation."""
    for entry in bridged()["tools"]:
        props = entry["toolSpec"]["inputSchema"]["json"].get("properties", {})
        for field in props:
            assert "tenant" not in field.lower()
            assert "principal" not in field.lower()


def test_every_tool_survives_the_bridge():
    names = {e["toolSpec"]["name"] for e in bridged()["tools"]}
    assert names == {"retrieve_filings", "get_company", "query_financials"}


def test_descriptions_are_carried_through():
    # Bedrock rejects an empty description, and an undescribed tool gets misused.
    for entry in bridged()["tools"]:
        assert entry["toolSpec"]["description"].strip()


def test_tool_with_no_parameters_still_gets_a_schema():
    # get_company takes nothing; Bedrock still needs a valid object schema.
    spec = next(e["toolSpec"] for e in bridged()["tools"] if e["toolSpec"]["name"] == "get_company")
    assert spec["inputSchema"]["json"]["type"] == "object"
