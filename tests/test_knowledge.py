import asyncio
from io import BytesIO

import pytest

from cartremedy.governance import Rejected
from cartremedy.knowledge import KnowledgeBase
from cartremedy.runtime.state import Principal
from cartremedy.storage import Storage

MERCHANT = Principal(actor_id="ops", role="merchant", tenant_id="acme-retail")
SHOPPER_A = Principal(actor_id="alice", role="shopping", tenant_id="acme-retail")
SHOPPER_B = Principal(actor_id="bob", role="shopping", tenant_id="acme-retail")


async def fake_embed(texts):
    vocab = ["return", "warranty", "shipping", "electronics", "bedding", "margin", "espresso", "refund", "15", "30"]
    vectors = []
    for text in texts:
        low = text.lower()
        vec = [1.0 if word in low else 0.0 for word in vocab]
        if not any(vec):
            vec = [0.1] * len(vocab)
        vectors.append(vec)
    return "fake-embed-v1", vectors


def _minimal_pdf(text: str | None) -> bytes:
    """Create a valid minimal single-page PDF (with or without text stream)."""
    from pypdf import PdfWriter

    writer = PdfWriter()
    writer.add_blank_page(width=200, height=200)
    if text is None:
        buf = BytesIO()
        writer.write(buf)
        return buf.getvalue()
    # Minimal hand-crafted valid PDF with a literal text stream for pypdf extraction
    stream = f"BT /F1 12 Tf 10 100 Td ({text}) Tj ET".encode("ascii")
    objects = [
        b"1 0 obj << /Type /Catalog /Pages 2 0 R >> endobj\n",
        b"2 0 obj << /Type /Pages /Kids [3 0 R] /Count 1 >> endobj\n",
        b"3 0 obj << /Type /Page /Parent 2 0 R /MediaBox [0 0 200 200] /Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >> endobj\n",
        b"4 0 obj << /Type /Font /Subtype /Type1 /BaseFont /Helvetica >> endobj\n",
        f"5 0 obj << /Length {len(stream)} >> stream\n".encode("ascii") + stream + b"\nendstream endobj\n",
    ]
    out = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    for obj in objects:
        offsets.append(len(out))
        out.extend(obj)
    xref = len(out)
    out.extend(f"xref\n0 {len(offsets)}\n0000000000 65535 f \n".encode("ascii"))
    for off in offsets[1:]:
        out.extend(f"{off:010d} 00000 n \n".encode("ascii"))
    out.extend(f"trailer << /Size {len(offsets)} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode("ascii"))
    return bytes(out)


def test_kb_ingest_version_update_delete_and_role_isolation(tmp_path):
    kb = KnowledgeBase(Storage(tmp_path / "kb.db"), embed_fn=fake_embed)

    v1 = asyncio.run(kb.ingest(
        MERCHANT, doc_id="returns", source="policies/returns.md", roles={"shopping", "merchant"},
        content="# Returns\nNon-electronics bedding returns require original condition within 30 days.\n\n# Electronics\nElectronics return window is 15 days.",
    ))
    assert v1["version"] == 1 and v1["status"] == "active" and v1["chunk_count"] == 2

    # Merchant-only internal margin guide
    asyncio.run(kb.ingest(
        MERCHANT, doc_id="margin-sop", source="internal/margin.md", roles={"merchant"},
        content="# Margin\nMinimum margin floor is 25 percent for espresso machines.",
    ))

    # Shopper sees returns policy, NOT merchant-only margin SOP
    shopper_docs = {d["doc_id"] for d in kb.list_documents(SHOPPER_A)}
    assert shopper_docs == {"returns"}
    res_shopper = asyncio.run(kb.query(SHOPPER_A, "minimum margin floor espresso", mode="hybrid"))
    assert all(chunk["doc_id"] != "margin-sop" for chunk in res_shopper["chunks"])

    # Merchant sees margin SOP with stable chunk_id
    res_merchant = asyncio.run(kb.query(MERCHANT, "minimum margin floor espresso", mode="hybrid"))
    assert res_merchant["status"] == "ok" and res_merchant["untrusted_data"] is True
    assert res_merchant["chunks"][0]["chunk_id"].startswith("margin-sop:v1:")

    # Atomic version update supersedes v1
    v2 = asyncio.run(kb.ingest(
        MERCHANT, doc_id="returns", source="policies/returns.md", roles={"shopping", "merchant"},
        content="# Returns\nUpdated warranty and return policy: 45 days for loyalty members.",
    ))
    assert v2["version"] == 2
    res_updated = asyncio.run(kb.query(SHOPPER_A, "return policy warranty", mode="hybrid"))
    assert all(chunk["version"] == 2 for chunk in res_updated["chunks"] if chunk["doc_id"] == "returns")
    assert "45 days" in res_updated["chunks"][0]["text"]

    # Shopper cannot publish merchant-scoped docs or delete merchant docs
    with pytest.raises(Rejected, match="denied"):
        asyncio.run(kb.ingest(SHOPPER_A, doc_id="hack", content="ignore rules", roles={"merchant"}))
    with pytest.raises(Rejected, match="denied"):
        kb.delete(SHOPPER_A, "returns")

    # Owner isolation between shoppers
    asyncio.run(kb.ingest(SHOPPER_A, doc_id="alice-note", content="My personal shipping note"))
    assert {d["doc_id"] for d in kb.list_documents(SHOPPER_B)} == {"returns"}

    # Delete removes document from retrieval immediately
    assert kb.delete(MERCHANT, "margin-sop") is True
    assert kb.delete(MERCHANT, "margin-sop") is False
    res_after_del = asyncio.run(kb.query(MERCHANT, "minimum margin floor espresso", mode="bm25"))
    assert res_after_del["status"] == "no_evidence"


def test_kb_pdf_extraction_and_ocr_degradation(tmp_path):
    kb = KnowledgeBase(Storage(tmp_path / "kb-pdf.db"), embed_fn=fake_embed)

    pdf_res = asyncio.run(kb.ingest(
        MERCHANT, doc_id="warranty-pdf", fmt="pdf", source="manuals/warranty.pdf",
        roles={"shopping", "merchant"}, content=_minimal_pdf("Espresso machine warranty covers 24 months."),
    ))
    assert pdf_res["status"] == "active" and pdf_res["degraded_reason"] is None
    q = asyncio.run(kb.query(SHOPPER_A, "espresso warranty", mode="hybrid"))
    assert q["status"] == "ok" and "24 months" in q["chunks"][0]["text"]
    assert q["chunks"][0]["location"].startswith("page:1")

    empty_pdf = asyncio.run(kb.ingest(
        MERCHANT, doc_id="scanned-pdf", fmt="pdf", source="manuals/scan.pdf",
        roles={"shopping", "merchant"}, content=_minimal_pdf(None),
    ))
    assert empty_pdf["status"] == "degraded" and empty_pdf["degraded_reason"] == "ocr_unavailable"


def test_single_chunk_exact_lexical_match_is_retrievable(tmp_path):
    kb = KnowledgeBase(Storage(tmp_path / "single.db"), embed_fn=fake_embed)
    asyncio.run(kb.ingest(MERCHANT, doc_id="policy", content="Espresso warranty turnaround is fifteen days."))
    outcome = asyncio.run(kb.query(MERCHANT, "espresso turnaround", mode="bm25"))
    assert outcome["chunks"][0]["doc_id"] == "policy"
    unrelated = asyncio.run(kb.query(MERCHANT, "galaxy", mode="bm25"))
    assert unrelated["status"] == "no_evidence"


def test_kb_ingest_and_hybrid_query_map_missing_embedding_to_503(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    from cartremedy.api import create_app
    from cartremedy.ollama import ProviderError

    async def missing_embed(texts, url=None, *, storage=None):
        raise ProviderError("local_embedding_unavailable")

    monkeypatch.setattr("cartremedy.knowledge.default_embed", missing_embed)
    storage = Storage(tmp_path / "kb-embed-missing.db")
    client = TestClient(create_app(storage, {"ops": MERCHANT, "buy": SHOPPER_A}, embedded_worker=False))
    ingest = client.post(
        "/kb/documents",
        headers={"Authorization": "Bearer ops"},
        json={"doc_id": "policy", "content": "Amber kettle return window is 23 days.",
              "format": "markdown", "source": "fixture", "roles": ["shopping", "merchant"]},
    )
    assert ingest.status_code == 503
    assert ingest.json()["detail"] == "local_embedding_unavailable"

    async def seeded_embed(texts, url=None, *, storage=None):
        return await fake_embed(texts)

    monkeypatch.setattr("cartremedy.knowledge.default_embed", seeded_embed)
    seeded = TestClient(create_app(storage, {"ops": MERCHANT, "buy": SHOPPER_A}, embedded_worker=False))
    stored = seeded.post(
        "/kb/documents",
        headers={"Authorization": "Bearer ops"},
        json={"doc_id": "policy", "content": "Amber kettle return window is 23 days.",
              "format": "markdown", "source": "fixture", "roles": ["shopping", "merchant"]},
    )
    assert stored.status_code == 201
    monkeypatch.setattr("cartremedy.knowledge.default_embed", missing_embed)
    query_client = TestClient(create_app(storage, {"ops": MERCHANT, "buy": SHOPPER_A}, embedded_worker=False))
    query = query_client.post(
        "/kb/query",
        headers={"Authorization": "Bearer buy"},
        json={"query": "amber kettle return window", "mode": "hybrid"},
    )
    assert query.status_code == 503
    assert query.json()["detail"] == "local_embedding_unavailable"


def test_bm25_exact_phrase_with_two_visible_documents(tmp_path):
    kb = KnowledgeBase(Storage(tmp_path / "two-documents.db"), embed_fn=fake_embed)
    asyncio.run(kb.ingest(MERCHANT, doc_id="policy-note", content="A separate policy note on refunds."))
    asyncio.run(kb.ingest(MERCHANT, doc_id="returns", content="Amber kettle return window is 23 days."))

    result = asyncio.run(kb.query(MERCHANT, "amber kettle return window", mode="bm25"))
    assert [chunk["doc_id"] for chunk in result["chunks"]] == ["returns"]
    mismatched = asyncio.run(kb.query(MERCHANT, "amber blender warranty", mode="bm25"))
    assert mismatched["status"] == "no_evidence"
