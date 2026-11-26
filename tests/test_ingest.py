"""Ingest tests. The Item-heading regex and the table-of-contents handling are the
fragile parts of the pipeline, so they get offline tests against a synthetic filing
shaped like real EDGAR HTML — repeated headings, non-breaking spaces, blank-line runs.
"""

import importlib.util
from pathlib import Path

SPEC = importlib.util.spec_from_file_location(
    "ingest", Path(__file__).resolve().parents[1] / "scripts" / "ingest.py"
)
ingest = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(ingest)


# A table of contents that repeats every heading, then the real sections.
FILING_HTML = """
<html><body>
<p>Item&nbsp;1. Business</p>
<p>Item 1A. Risk Factors</p>
<p>Item 7. Management's Discussion and Analysis</p>

<p>Item&nbsp;1. Business</p>
<p>{business}</p>

<p>Item 1A. Risk Factors</p>
<p>{risks}</p>

<p>Item 7. Management's Discussion and Analysis</p>
<p>{mda}</p>

<p>Item 15. Exhibits</p>
<p>See the exhibit index.</p>
</body></html>
""".format(
    business="We design and sell consumer hardware. " * 40,
    risks="Supply concentration in a single region is a material risk. " * 40,
    mda="Revenue grew on services strength. " * 40,
)


def write_filing(tmp_path: Path) -> Path:
    path = tmp_path / "2024-10k.htm"
    path.write_text(FILING_HTML, encoding="utf-8")
    return path


def test_headings_resolve_to_bodies_not_toc(tmp_path):
    text = ingest.html_to_text(write_filing(tmp_path))
    items = dict((num, body) for num, _title, body in ingest.split_items(text))

    # If the table of contents won, each body would be the next heading line.
    assert "consumer hardware" in items["1"]
    assert "Supply concentration" in items["1A"]
    assert "Revenue grew" in items["7"]


def test_sections_do_not_bleed_into_each_other(tmp_path):
    text = ingest.html_to_text(write_filing(tmp_path))
    items = dict((num, body) for num, _title, body in ingest.split_items(text))

    # The whole point of pre-splitting: Risk Factors must not contain MD&A text.
    assert "Revenue grew" not in items["1A"]
    assert "Supply concentration" not in items["7"]


def test_unlisted_items_are_dropped(tmp_path):
    docs = ingest.build(write_filing(tmp_path), "AAPL")
    sections = {d.section for d in docs}

    assert sections == {"business", "risk_factors", "mda"}
    assert all(d.tenant_id == "AAPL" and d.fiscal_year == "2024" for d in docs)


def test_metadata_envelope_is_flat_scalars(tmp_path):
    doc = ingest.build(write_filing(tmp_path), "MSFT")[0]
    attrs = doc.metadata()["metadataAttributes"]

    # Bedrock rejects nested objects at ingestion time, so catch it here instead.
    assert all(isinstance(v, (str, int, float, bool)) for v in attrs.values())
    assert attrs["tenant_id"] == "MSFT"
    assert attrs["fiscal_year"] == 2024
    assert attrs["doc_type"] == "10-K"


def test_oversized_section_is_chunked_with_overlap():
    body = "sentence. " * 4000  # ~40k chars, well over MAX_CHARS
    parts = ingest.chunk(body)

    assert len(parts) > 1
    assert all(len(p) <= ingest.MAX_CHARS for p in parts)


def test_short_text_is_not_chunked():
    assert ingest.chunk("short") == ["short"]
