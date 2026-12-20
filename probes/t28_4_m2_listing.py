"""T28.4/L-b M2: one isolated listing-summary journey."""

from __future__ import annotations

import json
import os
from pathlib import Path
import sys
import time

import httpx

# --- user-editable config ---
OUT = Path(sys.argv[1] if len(sys.argv) > 1 else ".cache/cartremedy/evidence/T28/leaf-m2-listing")
API = os.environ.get("CARTREMEDY_PROBE_API", "http://127.0.0.1:20830")
SKU = "AR-1301"
LEGAL_SUMMARY = "Smooth non-slip surface for daily floor work. Sandbox summary v1."
SECOND_SUMMARY = "Smooth non-slip surface for daily floor work. Sandbox summary v2."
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


def listing(client, headers) -> dict:
    response = client.get("/merchant/listings", headers=headers, params={"sku": SKU})
    response.raise_for_status()
    return response.json()


def catalog_summary(client, shopper) -> str | None:
    response = client.get(f"/retail/catalog/{SKU}", headers={"Authorization": f"Bearer {shopper}"})
    response.raise_for_status()
    return response.json().get("short_description")


def stage(client, session_id, headers, arguments, key) -> httpx.Response:
    return client.post(
        f"/sessions/{session_id}/proposals",
        headers={**headers, "Idempotency-Key": key},
        json={"tool": "update_listing", "arguments": arguments},
    )


def wait_application(client, proposal_id, headers) -> dict:
    for _ in range(40):
        response = client.get(f"/proposals/{proposal_id}/application", headers=headers)
        if response.is_success:
            body = response.json()
            if body.get("status") in {"applied", "failed", "rejected", "expired"} or body.get("receipt_id"):
                return body
        time.sleep(0.5)
    raise TimeoutError(proposal_id)


def main() -> int:
    OUT.mkdir(parents=True, exist_ok=True)
    merchant = os.environ["CARTREMEDY_MERCHANT_TOKEN"]
    shopper = os.environ["CARTREMEDY_SHOPPER_TOKEN"]
    headers = {"Authorization": f"Bearer {merchant}"}
    with httpx.Client(base_url=API, timeout=30) as client:
        write_json("ready.json", wait_ready(client))
        session = client.post("/sessions", headers=headers, json={"profile": "full"})
        session.raise_for_status()
        session_id = session.json()["id"]
        before = listing(client, headers)
        before_summary = catalog_summary(client, shopper)
        append_jsonl("journey.jsonl", {"stage": "before", "summary": before_summary, "listing": before})

        blank = stage(client, session_id, headers, {
            "items": [{"listing_id": SKU, "changes": {"short_description": "   "}}],
        }, "m2-blank")
        append_jsonl("journey.jsonl", {"stage": "blank", "status": blank.status_code, "body": blank.json()})

        extra = stage(client, session_id, headers, {
            "items": [{"listing_id": SKU, "changes": {"short_description": LEGAL_SUMMARY, "price": "1"}}],
        }, "m2-extra-field")
        append_jsonl("journey.jsonl", {"stage": "extra_field", "status": extra.status_code, "body": extra.json()})

        legal = stage(client, session_id, headers, {
            "items": [{"listing_id": SKU, "changes": {"short_description": LEGAL_SUMMARY}}],
        }, "m2-legal")
        legal.raise_for_status()
        legal_body = legal.json()
        approved = client.post(
            f"/proposals/{legal_body['proposal_id']}/approve",
            headers={**headers, "Prefer": "respond-async"},
            json={"digest": legal_body["digest"]},
        )
        approved.raise_for_status()
        application = wait_application(client, legal_body["proposal_id"], headers)
        after = catalog_summary(client, shopper)
        append_jsonl("journey.jsonl", {
            "stage": "legal_applied",
            "proposal_id": legal_body["proposal_id"],
            "application": application,
            "summary": after,
        })

        second = stage(client, session_id, headers, {
            "items": [{"listing_id": SKU, "changes": {"short_description": SECOND_SUMMARY}}],
        }, "m2-second")
        second.raise_for_status()
        second_body = second.json()
        price = client.post(
            f"/sessions/{session_id}/proposals",
            headers={**headers, "Idempotency-Key": "m2-bump-version"},
            json={"tool": "manage_pricing", "arguments": {"items": [{"listing_id": SKU, "new_price_cents": 4100}]}},
        )
        price.raise_for_status()
        price_body = price.json()
        price_ok = client.post(
            f"/proposals/{price_body['proposal_id']}/approve",
            headers={**headers, "Prefer": "respond-async"},
            json={"digest": price_body["digest"]},
        )
        price_ok.raise_for_status()
        price_app = wait_application(client, price_body["proposal_id"], headers)
        stale = client.post(
            f"/proposals/{second_body['proposal_id']}/approve",
            headers={**headers, "Prefer": "respond-async"},
            json={"digest": second_body["digest"]},
        )
        stale_app = None
        if stale.is_success:
            stale_app = wait_application(client, second_body["proposal_id"], headers)
        final_summary = catalog_summary(client, shopper)
        append_jsonl("journey.jsonl", {
            "stage": "stale_approval",
            "second_proposal_id": second_body["proposal_id"],
            "price_application": price_app,
            "approve_status": stale.status_code,
            "approve_body": stale.json() if stale.headers.get("content-type", "").startswith("application/json") else stale.text,
            "application": stale_app,
            "summary": final_summary,
        })

    passed = (
        blank.status_code == 409
        and extra.status_code == 409
        and application.get("status") == "applied"
        and after == LEGAL_SUMMARY
        and final_summary == LEGAL_SUMMARY
        and (stale.status_code in {409, 422} or (stale_app or {}).get("status") in {"failed", "rejected"})
    )
    payload = {
        "case_id": "M2",
        "sku": SKU,
        "before_summary": before_summary,
        "legal_summary": LEGAL_SUMMARY,
        "observed_summary": final_summary,
        "blank_status": blank.status_code,
        "extra_field_status": extra.status_code,
        "stale_status": stale.status_code,
        "passed": passed,
        "ui": None,
        "natural_language": "not_run",
    }
    write_json("oracle.json", payload)
    print(json.dumps({"passed": passed, "summary": final_summary, "stale": stale.status_code}))
    return 0 if passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
