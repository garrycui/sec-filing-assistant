"""Turn raw 10-K filings into Knowledge Base documents, split on document structure.

    python scripts/ingest.py --dry-run          # write to corpus/processed/, inspect
    python scripts/ingest.py --bucket aichat-docs-123456789012

Why split by Item before uploading, instead of handing whole filings to the Knowledge
Base chunker: a fixed-size chunker has no idea where Item 1A (Risk Factors) ends and
Item 7 (MD&A) begins, so it happily produces chunks straddling both. Those chunks
retrieve for queries about either section and answer neither well. One document per
Item means the chunker physically cannot cross a section boundary.

Each document gets a sibling `<name>.metadata.json` — the format Bedrock Knowledge Bases
reads for metadata filtering. `tenant_id` is what makes per-company isolation testable.
"""

import argparse
import json
import re
import sys
from dataclasses import dataclass
from pathlib import Path

import boto3
from bs4 import BeautifulSoup

RAW_DIR = Path("corpus/raw")
OUT_DIR = Path("corpus/processed")

# Roughly 512 tokens of English prose. The Knowledge Base chunker does the real
# splitting; this only caps pathological Items (Risk Factors runs 30+ pages) so a
# single document never dominates a retrieval result set.
MAX_CHARS = 8000
OVERLAP_CHARS = 400

# 10-K item headings. Matched at line start, case-insensitive, tolerating the
# non-breaking spaces and stray punctuation that EDGAR HTML is full of.
ITEM_RE = re.compile(
    r"^\s*item\s+(?P<num>\d{1,2}[A-C]?)\s*[.\-:–—]?\s*(?P<title>[^\n]{0,120})",
    re.IGNORECASE,
)

# Items worth retrieving over. Exhibits and signature pages are noise.
KEEP_ITEMS = {
    "1": "business",
    "1A": "risk_factors",
    # Item 1B (unresolved staff comments) is almost always "None." — excluded so
    # the model is never offered a filter that matches nothing.
    "2": "properties",
    "3": "legal_proceedings",
    "5": "market_for_equity",
    "7": "mda",
    "7A": "market_risk",
    "8": "financial_statements",
    "9A": "controls_and_procedures",
}


@dataclass
class Document:
    tenant_id: str
    fiscal_year: str
    item: str
    section: str
    part: int
    text: str

    @property
    def key(self) -> str:
        # Short on purpose: the section name lives in the metadata, and repeating it
        # here pushed the local dry-run output past Windows' 260-character path limit.
        return f"filings/{self.tenant_id}/{self.fiscal_year}/{self.item}-{self.part:02d}.txt"

    def metadata(self) -> dict:
        # Bedrock Knowledge Bases expects exactly this envelope. Flat scalars only —
        # nested objects are rejected at ingestion time.
        return {
            "metadataAttributes": {
                "tenant_id": self.tenant_id,
                "fiscal_year": int(self.fiscal_year),
                "item": self.item,
                "section": self.section,
                "doc_type": "10-K",
            }
        }


def html_to_text(path: Path) -> str:
    soup = BeautifulSoup(path.read_bytes(), "html.parser")

    for tag in soup(["script", "style"]):
        tag.decompose()

    text = soup.get_text("\n")
    # EDGAR filings are riddled with non-breaking spaces and 40-blank-line gaps.
    text = text.replace("\xa0", " ")
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def split_items(text: str) -> list[tuple[str, str, str]]:
    """Return (item_number, heading_title, body) per Item heading found."""
    hits = []
    for line in text.splitlines(keepends=True):
        m = ITEM_RE.match(line)
        if m:
            hits.append((m.group("num").upper(), m.group("title").strip(), line))

    if not hits:
        return []

    # Locate each heading in the original text so bodies can be sliced out.
    # A 10-K repeats its Item headings in the table of contents, so take the
    # LAST occurrence of each — the TOC sits at the front.
    positions: dict[str, tuple[int, str]] = {}
    for num, title, line in hits:
        idx = text.rfind(line)
        if idx >= 0:
            positions[num] = (idx + len(line), title)

    ordered = sorted(positions.items(), key=lambda kv: kv[1][0])

    out = []
    for i, (num, (start, title)) in enumerate(ordered):
        end = ordered[i + 1][1][0] if i + 1 < len(ordered) else len(text)
        body = text[start:end].strip()
        out.append((num, title, body))
    return out


def chunk(text: str) -> list[str]:
    if len(text) <= MAX_CHARS:
        return [text]

    parts, start = [], 0
    while start < len(text):
        end = start + MAX_CHARS
        if end < len(text):
            # Prefer a paragraph break so a chunk never ends mid-sentence.
            brk = text.rfind("\n\n", start + MAX_CHARS // 2, end)
            if brk > 0:
                end = brk
        parts.append(text[start:end].strip())
        if end >= len(text):
            break
        start = end - OVERLAP_CHARS
    return [p for p in parts if p]


def build(path: Path, tenant_id: str) -> list[Document]:
    fiscal_year = path.stem.split("-")[0]
    text = html_to_text(path)
    items = split_items(text)

    if not items:
        print(f"  !! no Item headings matched in {path} — check the regex", file=sys.stderr)
        return []

    docs = []
    for num, _title, body in items:
        section = KEEP_ITEMS.get(num)
        if not section or len(body) < 500:
            continue
        for i, piece in enumerate(chunk(body), start=1):
            docs.append(Document(tenant_id, fiscal_year, num, section, i, piece))
    return docs


def write_local(docs: list[Document]) -> None:
    for d in docs:
        dest = OUT_DIR / d.key
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(d.text, encoding="utf-8")
        dest.with_name(dest.name + ".metadata.json").write_text(
            json.dumps(d.metadata(), indent=2), encoding="utf-8"
        )


def upload(docs: list[Document], bucket: str) -> None:
    s3 = boto3.client("s3")
    for d in docs:
        s3.put_object(
            Bucket=bucket,
            Key=d.key,
            Body=d.text.encode("utf-8"),
            ContentType="text/plain; charset=utf-8",
        )
        s3.put_object(
            Bucket=bucket,
            Key=d.key + ".metadata.json",
            Body=json.dumps(d.metadata()).encode("utf-8"),
            ContentType="application/json",
        )


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--bucket", help="target S3 bucket; omit with --dry-run")
    ap.add_argument("--dry-run", action="store_true", help="write to corpus/processed/ only")
    args = ap.parse_args()

    if not args.dry_run and not args.bucket:
        ap.error("--bucket is required unless --dry-run")

    filings = sorted(RAW_DIR.glob("*/*-10k.htm"))
    if not filings:
        sys.exit("No filings found. Run scripts/fetch_corpus.py first.")

    total = 0
    for path in filings:
        tenant_id = path.parent.name
        docs = build(path, tenant_id)
        print(f"{path}  ->  {len(docs)} documents")

        for d in docs:
            print(f"    {d.key}  ({len(d.text)} chars)")

        if args.dry_run:
            write_local(docs)
        else:
            upload(docs, args.bucket)
        total += len(docs)

    print(f"\n{total} documents {'written to ' + str(OUT_DIR) if args.dry_run else 'uploaded'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
