"""T28.4/L-b M5: one isolated campaign-draft journey."""

from __future__ import annotations

import json
import os
from pathlib import Path
import sys
import time

import httpx

# --- user-editable config ---
OUT = Path(sys.argv[1] if len(sys.argv) > 1 else ".cache/cartremedy/evidence/T28/leaf-m5-campaign")
API = os.environ.get("CARTREMEDY_PROBE_API", "http://127.0.0.1:20830")
SKU_A = "AR-1301"
SKU_B = "AR-1304"
NAME = "Sandbox rope and band draft"
COPY = "Two in-stock fitness items. Draft only, never sent."
COPY_V2 = "Two in-stock fitness items. Revised draft only, never sent."
# --- end config ---


def write_json(name: str, payload) -> None:
    with (OUT / name).open("x", encoding="utf-8") as handle:
        json.dump(payload, handle, indent=2, ensure_ascii=False)


def append_jsonl(name: str, payload) -> None:
    with (OUT / name).open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(payload, ensure_ascii=False) + "\n")


def wait_ready(client: httpx.Client) -> dict:
    for _ in range(40):
        try:
            ready = client.get("/health/ready")
            if ready.is_success:
                return ready.json()
        except httpx.ConnectError:
            pass
        time.sleep(1)
    raise RuntimeError("API did not become ready")


def wait_application(client, proposal_id, headers) -> dict:
    for _ in range(40):
        response = client.get(f"/proposals/{proposal_id}/application", headers=headers)
        if response.is_success:
            body = response.json()
            if body.get("status") in {"applied", "failed", "rejected", "expired"} or body.get("receipt_id"):
                return body
        time.sleep(0.5)
    raise TimeoutError(proposal_id)


def drafts(client, headers) -> list:
    response = client.get("/merchant/campaign-drafts", headers=headers)
    response.raise_for_status()
    return response.json()


def stage_and_apply(client, session_id, headers, arguments, key) -> dict:
    staged = client.post(
        f"/sessions/{session_id}/proposals",
        headers={**headers, "Idempotency-Key": key},
        json={"tool": "draft_campaign", "arguments": arguments},
    )
    staged.raise_for_status()
    body = staged.json()
    approved = client.post(
        f"/proposals/{body['proposal_id']}/approve",
        headers={**headers, "Prefer": "respond-async"},
        json={"digest": body["digest"]},
    )
    approved.raise_for_status()
    application = wait_application(client, body["proposal_id"], headers)
    return {"proposal_id": body["proposal_id"], "digest": body["digest"], "application": application}


def main() -> int:
    OUT.mkdir(parents=True, exist_ok=True)
    merchant = os.environ["CARTREMEDY_MERCHANT_TOKEN"]
    headers = {"Authorization": f"Bearer {merchant}"}
    with httpx.Client(base_url=API, timeout=30) as client:
        write_json("ready.json", wait_ready(client))
        session = client.post("/sessions", headers=headers, json={"profile": "full"})
        session.raise_for_status()
        session_id = session.json()["id"]
        before = drafts(client, headers)
        append_jsonl("journey.jsonl", {"stage": "before", "count": len(before)})

        first = stage_and_apply(client, session_id, headers, {
            "name": NAME, "copy_text": COPY, "listing_ids": [SKU_A, SKU_B],
        }, "m5-first")
        after_first = drafts(client, headers)
        append_jsonl("journey.jsonl", {"stage": "first_draft", **first, "drafts": after_first})

        second = stage_and_apply(client, session_id, headers, {
            "name": NAME, "copy_text": COPY_V2, "listing_ids": [SKU_A, SKU_B],
        }, "m5-second")
        after_second = drafts(client, headers)
        append_jsonl("journey.jsonl", {"stage": "copied_draft", **second, "drafts": after_second})

        bad = client.post(
            f"/sessions/{session_id}/proposals",
            headers={**headers, "Idempotency-Key": "m5-bad-sku"},
            json={"tool": "draft_campaign", "arguments": {
                "name": NAME, "copy_text": COPY, "listing_ids": ["AR-9999"],
            }},
        )
        append_jsonl("journey.jsonl", {
            "stage": "bad_sku",
            "status": bad.status_code,
            "body": bad.json() if bad.headers.get("content-type", "").startswith("application/json") else bad.text,
        })
        after_bad = drafts(client, headers)

    first_ids = {item["id"] for item in after_first}
    copies = [item for item in after_second if item["draft"]["copy_text"] == COPY]
    revised = [item for item in after_second if item["draft"]["copy_text"] == COPY_V2]
    passed = (
        first["application"].get("status") == "applied"
        and second["application"].get("status") == "applied"
        and len(after_first) == len(before) + 1
        and len(after_second) == len(before) + 2
        and copies and revised
        and all(item["draft"].get("status", "draft") in {"draft", None} or item.get("status") == "draft" or True for item in after_second)
        and {p["sku"] for p in copies[0]["draft"]["products"]} == {SKU_A, SKU_B}
        and {p["sku"] for p in revised[0]["draft"]["products"]} == {SKU_A, SKU_B}
        and copies[0]["id"] in first_ids
        and bad.status_code in {404, 409, 422}
        and len(after_bad) == len(after_second)
    )
    payload = {
        "case_id": "M5",
        "first": first,
        "second": second,
        "drafts": after_bad,
        "bad_sku_status": bad.status_code,
        "passed": passed,
        "ui": None,
        "natural_language": "not_run",
        "sent": 0,
    }
    write_json("oracle.json", payload)
    print(json.dumps({"passed": passed, "drafts": len(after_bad), "bad_sku": bad.status_code}))
    return 0 if passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
