"""T21 live PostgreSQL 17 + pgvector 0.8.7 retrieval and Qwen3.5:9b PDF citation verification."""

import asyncio
import json
from pathlib import Path
import subprocess
import time

from fastapi.testclient import TestClient

from cartremedy.adapters.commerce import Retail
from cartremedy.api import create_app
from cartremedy.knowledge import KnowledgeBase
from cartremedy.runtime.provider import OllamaProvider
from cartremedy.runtime.state import Principal
from cartremedy.storage.postgres import DEFAULT_PG_URL, PostgresStorage

ROOT = Path(__file__).resolve().parents[1]
MERCHANT = Principal(actor_id="pg-ops", role="merchant", tenant_id="acme-retail")
SHOPPER = Principal(actor_id="pg-alice", role="shopping", tenant_id="acme-retail")


def _pdf_with_text(text: str) -> bytes:
    stream = f"BT /F1 12 Tf 10 100 Td ({text}) Tj ET".encode("ascii")
    objects = [
        b"1 0 obj << /Type /Catalog /Pages 2 0 R >> endobj\n",
        b"2 0 obj << /Type /Pages /Kids [3 0 R] /Count 1 >> endobj\n",
        b"3 0 obj << /Type /Page /Parent 2 0 R /MediaBox [0 0 400 200] /Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >> endobj\n",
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


async def run():
    subprocess.run(["uv", "run", "--locked", "alembic", "downgrade", "base"], cwd=ROOT, check=True)
    subprocess.run(["uv", "run", "--locked", "alembic", "upgrade", "head"], cwd=ROOT, check=True)
    storage = PostgresStorage(DEFAULT_PG_URL)
    kb = KnowledgeBase(storage)

    policies_raw = (ROOT / ".cache/upstream/commerce/examples/retail/data/policies.json").read_text()
    await kb.ingest(MERCHANT, doc_id="retail-policies", fmt="json", source="retail/policies.json",
                    roles={"shopping", "merchant"}, content=policies_raw)
    await kb.ingest(MERCHANT, doc_id="care-guide", fmt="markdown", source="guides/silk-care.md",
                    roles={"shopping", "merchant"},
                    content="# Mulberry Silk Care\nWash 22-momme mulberry silk pillowcases cold on delicate cycle with pH-neutral detergent. Air dry flat.")
    await kb.ingest(MERCHANT, doc_id="warranty-pdf", fmt="pdf", source="manuals/espresso-warranty.pdf",
                    roles={"shopping", "merchant"},
                    content=_pdf_with_text("ACME Espresso Machine Warranty: 24-month limited coverage with original order receipt."))
    await kb.ingest(MERCHANT, doc_id="merchant-sop", fmt="markdown", source="internal/margin-sop.md",
                    roles={"merchant"},
                    content="# Margin Floor SOP\nKitchen appliances must maintain at least 28 percent gross margin before launching promotional discounts.")

    # Verify pgvector column populated
    with storage.connection() as conn:
        vec_rows = int(conn.execute("SELECT COUNT(*) FROM kb_chunks WHERE embedding IS NOT NULL").fetchone()[0])

    # Atomic version update & delete check on PG
    v1 = await kb.ingest(MERCHANT, doc_id="temp-policy", fmt="markdown", content="# Temp\nOld temporary rule 10 days.", roles={"shopping", "merchant"})
    v2 = await kb.ingest(MERCHANT, doc_id="temp-policy", fmt="markdown", content="# Temp\nUpdated temporary rule 60 days.", roles={"shopping", "merchant"})
    assert v1["version"] == 1 and v2["version"] == 2
    q_up = await kb.query(SHOPPER, "temporary rule days", mode="hybrid")
    assert all(c["version"] == 2 for c in q_up["chunks"] if c["doc_id"] == "temp-policy")
    assert kb.delete(MERCHANT, "temp-policy") is True

    cases = [
        {"id": "synonym", "role": SHOPPER, "query": "how to clean mulberry silk pillowcase", "expected_doc": "care-guide"},
        {"id": "rule_distinction", "role": SHOPPER, "query": "electronics return window days opened", "expected_doc": "retail-policies"},
        {"id": "pdf_multi_cond", "role": SHOPPER, "query": "espresso machine warranty months receipt", "expected_doc": "warranty-pdf"},
        {"id": "merchant_only", "role": MERCHANT, "query": "minimum gross margin floor kitchen promotional discounts", "expected_doc": "merchant-sop"},
    ]
    metrics = {}
    dense_engines = set()
    for mode in ("bm25", "dense", "hybrid"):
        hits, rr_sum, lats = 0, 0.0, []
        for case in cases:
            t0 = time.monotonic()
            res = await kb.query(case["role"], case["query"], limit=3, mode=mode)
            lats.append((time.monotonic() - t0) * 1000)
            if "dense_engine" in res:
                dense_engines.add(res["dense_engine"])
            docs = [c["doc_id"] for c in res.get("chunks", [])]
            if case["expected_doc"] in docs:
                hits += 1
                rr_sum += 1.0 / (docs.index(case["expected_doc"]) + 1)
        metrics[mode] = {"recall_at_3": round(hits / len(cases), 4), "mrr": round(rr_sum / len(cases), 4), "avg_ms": round(sum(lats) / len(lats), 2)}

    role_leak = await kb.query(SHOPPER, "minimum gross margin floor kitchen promotional discounts", limit=3, mode="hybrid")
    role_isolated = all(c["doc_id"] != "merchant-sop" for c in role_leak.get("chunks", []))
    no_ans = await kb.query(SHOPPER, "antarctica penguin tax exemption", limit=3, mode="hybrid")

    retail = Retail(ROOT / ".cache/upstream/commerce")
    app = create_app(storage, {"buy": SHOPPER, "ops": MERCHANT}, provider=OllamaProvider(), retail=retail)
    client = TestClient(app)
    sid = client.post("/sessions", headers={"Authorization": "Bearer buy"}, json={"profile": "full"}).json()["id"]
    turn = client.post(
        f"/sessions/{sid}/turns", headers={"Authorization": "Bearer buy"},
        json={"text": "请查知识库回答：ACME 意式咖啡机的保修期是多久？需要什么凭证？请附来源。"},
    ).json()
    trace = client.get(f"/lab/traces/{turn['task']['id']}", headers={"Authorization": "Bearer buy"}).json()
    calls = [e["payload"]["name"] for e in trace if e["type"] == "tool_call"]
    ans = turn["result"]["answer"]
    model_passed = "search_knowledge" in calls and "24" in ans and turn["result"]["proposal_id"] is None

    storage.dispose()
    report = {
        "pgvector_populated_chunks": vec_rows,
        "dense_engines_used": sorted(dense_engines),
        "metrics": metrics,
        "role_isolated": role_isolated,
        "no_evidence_status": no_ans["status"],
        "version_update_and_delete_ok": True,
        "model_turn": {"passed": model_passed, "calls": calls, "answer": ans},
    }
    print(json.dumps(report, ensure_ascii=False, indent=2), flush=True)
    assert vec_rows > 0 and "pgvector" in dense_engines and role_isolated and no_ans["status"] == "no_evidence" and model_passed


if __name__ == "__main__":
    asyncio.run(run())
