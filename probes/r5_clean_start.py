"""Verify a fresh migrated PG startup with an approved Retail effect, SSE, KB and Lab."""

import json
import os
from pathlib import Path
import sys

import httpx


def main():
    output, port = Path(sys.argv[1]), int(sys.argv[2])
    url = f"http://127.0.0.1:{port}"
    auth = {"Authorization": f"Bearer {os.environ['CARTREMEDY_MERCHANT_TOKEN']}"}
    with httpx.Client(base_url=url, headers=auth, trust_env=False, timeout=150) as client:
        health = client.get("/health").raise_for_status().json()
        session = client.post("/sessions", json={"profile": "full"}).raise_for_status().json()
        listing = "/merchant/listings?sku=AR-1002"
        before = client.get(listing).raise_for_status().json()["listing"]["stock"]
        turn = client.post(f"/sessions/{session['id']}/turns", json={
            "text": "Restock SKU AR-1002 by 4 units. Stage the proposal for my approval.",
        }).raise_for_status().json()
        task = turn["task"]["id"]
        trace = client.get(f"/lab/traces/{task}").raise_for_status().json()
        proposal = next(e["payload"] for e in trace if e["type"] == "tool_result" and "proposal" in e["payload"])
        assert proposal["proposal"]["arguments"] == {"items": [{"action": "restock", "listing_id": "AR-1002", "quantity": 4}]}
        waiting = client.get(listing).raise_for_status().json()["listing"]["stock"]
        path = f"/proposals/{proposal['proposal_id']}/approve"
        approval = client.post(path, json={"digest": proposal["digest"]}).raise_for_status().json()
        replayed_approval = client.post(path, json={"digest": proposal["digest"]}).raise_for_status().json()
        after = client.get(listing).raise_for_status().json()["listing"]["stock"]
        assert waiting == before and after == before + 4 and approval["receipt_id"] == replayed_approval["receipt_id"]
        events = client.get(f"/sessions/{session['id']}/events", headers={"Accept": "text/event-stream"}).raise_for_status()
        assert "event: proposal_applied" in events.text
        kb = client.post("/kb/documents", json={
            "doc_id": "local-clean-check", "content": "The Hartwell local inventory turnaround is forty hours.",
        }).raise_for_status().json()
        query = client.post("/kb/query", json={"query": "Hartwell turnaround", "mode": "bm25"}).raise_for_status().json()
        assert "local-clean-check" in json.dumps(query)
        lab = client.get("/lab/experiments").raise_for_status().json()
        assert "experiments" in lab and "cases" in lab
        output.write_text(json.dumps({
            "health": health, "inventory": {"sku": "AR-1002", "before": before, "waiting": waiting, "after": after},
            "receipt": approval["receipt_id"], "duplicate_approval_same_receipt": True, "sse": "proposal_applied",
            "kb_ingest": kb, "kb_query": query, "lab_formal_tables_readable": True,
        }, ensure_ascii=False, indent=2) + "\n")


if __name__ == "__main__":
    main()
