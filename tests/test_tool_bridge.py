"""The MCP → Bedrock toolConfig bridge.

This translation is hand-written now that the SDK tool runner is unavailable, so the
isolation property has to be re-asserted on this side of it: whatever the MCP server
advertises is what the model gets, and nothing is added along the way.
"""

import asyncio
import json
import os

import pytest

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


def test_a_rate_limited_call_is_retried(monkeypatch):
    """A 429 used to surface as a failed call, which the eval scored as a bad answer.

    The shared Foundation Model endpoints limit QPS per workspace, so this is the
    ordinary response to asking two questions at once, not an error.
    """
    import urllib.error
    import io

    from app.backend import databricks_llm

    monkeypatch.setattr(databricks_llm, "HOST", "example.cloud.databricks.com")
    monkeypatch.setattr(databricks_llm, "TOKEN", "token")
    monkeypatch.setattr(databricks_llm.time, "sleep", lambda _: None)

    calls = {"n": 0}
    ok = {
        "choices": [{"message": {"content": "hello"}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 1, "completion_tokens": 2},
    }

    def fake_urlopen(request, timeout=None):
        calls["n"] += 1
        if calls["n"] < 3:
            raise urllib.error.HTTPError(
                "url", 429, "Too Many Requests", {}, io.BytesIO(b"REQUEST_LIMIT_EXCEEDED")
            )

        class Response:
            def read(self):
                return json.dumps(ok).encode()

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        return Response()

    monkeypatch.setattr(databricks_llm.urllib.request, "urlopen", fake_urlopen)

    out = databricks_llm.Client().converse(messages=[{"role": "user", "content": [{"text": "hi"}]}])

    assert calls["n"] == 3
    assert out["output"]["message"]["content"] == [{"text": "hello"}]


def test_a_rejected_call_is_not_retried(monkeypatch):
    """Only rate limits and server errors are worth repeating.

    A 400 is a request this code built wrong; retrying it just spends the same
    four sleeps before reporting the same thing.
    """
    import urllib.error
    import io

    from app.backend import databricks_llm

    monkeypatch.setattr(databricks_llm, "HOST", "example.cloud.databricks.com")
    monkeypatch.setattr(databricks_llm, "TOKEN", "token")
    monkeypatch.setattr(databricks_llm.time, "sleep", lambda _: None)

    calls = {"n": 0}

    def fake_urlopen(request, timeout=None):
        calls["n"] += 1
        raise urllib.error.HTTPError("url", 400, "Bad Request", {}, io.BytesIO(b"bad tool schema"))

    monkeypatch.setattr(databricks_llm.urllib.request, "urlopen", fake_urlopen)

    with pytest.raises(databricks_llm.DatabricksError, match="400"):
        databricks_llm.Client().converse(messages=[{"role": "user", "content": [{"text": "hi"}]}])

    assert calls["n"] == 1
