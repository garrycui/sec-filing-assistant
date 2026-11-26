"""Retrieval against the filings Knowledge Base, with tenant isolation enforced here.

    python app/backend/retrieve.py AAPL "What are the main supply chain risks?"

The security property worth stating out loud: `tenant_id` is a required positional
parameter, and the filter is built from it on every call. There is no code path that
reaches `Retrieve` without a tenant filter attached, so a model that "forgets" the
tenant, or is talked out of it by a prompt injection, still cannot reach another
company's chunks. Prompt text is not an access control.

Phase 3 wraps this as an MCP tool. The tool schema will expose `query`, `fiscal_year`
and `section` to the model — never `tenant_id`, which comes from the authenticated
session instead.
"""

import os
import sys
from dataclasses import dataclass
from typing import Any

from app.backend.bedrock import agent_runtime

KB_ID = os.environ.get("KNOWLEDGE_BASE_ID", "")

DEFAULT_TOP_K = 8


@dataclass
class Chunk:
    text: str
    score: float
    source_uri: str
    tenant_id: str
    fiscal_year: int | None
    section: str | None

    def cite(self) -> str:
        year = self.fiscal_year or "?"
        return f"{self.tenant_id} FY{year} {self.section or 'unknown'}"


def _filter(tenant_id: str, fiscal_year: int | None, section: str | None) -> dict[str, Any]:
    conditions: list[dict[str, Any]] = [
        {"equals": {"key": "tenant_id", "value": tenant_id}}
    ]

    if fiscal_year is not None:
        conditions.append({"equals": {"key": "fiscal_year", "value": fiscal_year}})
    if section is not None:
        conditions.append({"equals": {"key": "section", "value": section}})

    # andAll needs two or more conditions; a single condition goes in bare.
    return conditions[0] if len(conditions) == 1 else {"andAll": conditions}


def retrieve(
    query: str,
    tenant_id: str,
    *,
    fiscal_year: int | None = None,
    section: str | None = None,
    top_k: int = DEFAULT_TOP_K,
    client: Any = None,
) -> list[Chunk]:
    if not tenant_id:
        raise ValueError("tenant_id is required — refusing to run an unscoped retrieval")
    if not KB_ID:
        raise RuntimeError("KNOWLEDGE_BASE_ID is not set; see terraform output in 02-knowledge-base")

    client = client or agent_runtime()

    resp = client.retrieve(
        knowledgeBaseId=KB_ID,
        retrievalQuery={"text": query},
        retrievalConfiguration={
            "vectorSearchConfiguration": {
                "numberOfResults": top_k,
                # S3 Vectors is a pure vector store, so HYBRID (which needs a
                # keyword index) is not available here. Phase 6 measures what
                # that costs us on exact-term queries like ticker symbols.
                "overrideSearchType": "SEMANTIC",
                "filter": _filter(tenant_id, fiscal_year, section),
            }
        },
    )

    out = []
    for r in resp.get("retrievalResults", []):
        meta = r.get("metadata", {}) or {}
        got_tenant = str(meta.get("tenant_id", ""))

        # The filter is server-side, so this should be unreachable. Assert it
        # anyway: a silent isolation failure is the worst outcome in the system,
        # and this is the line that turns it into a loud one.
        if got_tenant != tenant_id:
            raise RuntimeError(
                f"tenant isolation breach: asked for {tenant_id}, store returned {got_tenant!r}"
            )

        fy = meta.get("fiscal_year")
        out.append(
            Chunk(
                text=r.get("content", {}).get("text", ""),
                score=float(r.get("score", 0.0)),
                source_uri=r.get("location", {}).get("s3Location", {}).get("uri", ""),
                tenant_id=got_tenant,
                fiscal_year=int(fy) if fy is not None else None,
                section=meta.get("section"),
            )
        )
    return out


def main() -> int:
    if len(sys.argv) < 3:
        print(__doc__)
        return 2

    tenant_id, query = sys.argv[1], " ".join(sys.argv[2:])
    chunks = retrieve(query, tenant_id)

    print(f"{len(chunks)} chunks for {tenant_id!r}\n")
    for c in chunks:
        print(f"--- {c.cite()}  score={c.score:.4f}")
        print(f"    {c.source_uri}")
        print(f"    {c.text[:300].replace(chr(10), ' ')}...\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
