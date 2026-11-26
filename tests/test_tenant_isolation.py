"""Tenant isolation tests. These run offline against a stub client — no AWS calls,
so they are safe to run in CI on every push without spending credit.

The AWS-hitting version of the same assertions lives in Phase 6's eval suite and
runs on a schedule, not per push.
"""

import os

import pytest

os.environ.setdefault("KNOWLEDGE_BASE_ID", "kb-test")

from app.backend import retrieve as r  # noqa: E402


class StubClient:
    """Records the filter it was called with and replays canned results."""

    def __init__(self, results=None):
        self.results = results or []
        self.last_kwargs = None

    def retrieve(self, **kwargs):
        self.last_kwargs = kwargs
        return {"retrievalResults": self.results}


def result(tenant, year=2024, section="risk_factors", text="...", score=0.5):
    return {
        "content": {"text": text},
        "score": score,
        "location": {"s3Location": {"uri": f"s3://b/filings/{tenant}/{year}/x.txt"}},
        "metadata": {"tenant_id": tenant, "fiscal_year": year, "section": section},
    }


def sent_filter(client):
    return client.last_kwargs["retrievalConfiguration"]["vectorSearchConfiguration"]["filter"]


def test_tenant_filter_always_sent():
    c = StubClient()
    r.retrieve("supply chain risk", "AAPL", client=c)
    assert sent_filter(c) == {"equals": {"key": "tenant_id", "value": "AAPL"}}


def test_extra_filters_are_anded_with_tenant():
    c = StubClient()
    r.retrieve("q", "MSFT", fiscal_year=2024, section="mda", client=c)

    conditions = sent_filter(c)["andAll"]
    assert {"equals": {"key": "tenant_id", "value": "MSFT"}} in conditions
    assert {"equals": {"key": "fiscal_year", "value": 2024}} in conditions
    assert {"equals": {"key": "section", "value": "mda"}} in conditions


def test_empty_tenant_is_refused():
    # An unscoped retrieval must never be expressible, even by mistake.
    with pytest.raises(ValueError):
        r.retrieve("q", "", client=StubClient())


def test_cross_tenant_result_raises():
    # Simulates the store ignoring the filter. Must fail loudly, not leak.
    c = StubClient([result("NVDA")])
    with pytest.raises(RuntimeError, match="tenant isolation breach"):
        r.retrieve("q", "AAPL", client=c)


def test_matching_results_are_parsed():
    c = StubClient([result("AAPL", 2024, "risk_factors", "Concentration of supply.", 0.81)])
    chunks = r.retrieve("q", "AAPL", client=c)

    assert len(chunks) == 1
    assert chunks[0].text == "Concentration of supply."
    assert chunks[0].fiscal_year == 2024
    assert chunks[0].cite() == "AAPL FY2024 risk_factors"
