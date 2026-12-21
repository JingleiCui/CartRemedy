"""M7/M8/S3 remaining natural-language scenes on isolated 5852."""

from __future__ import annotations

import base64
import json
import os
from pathlib import Path
import subprocess
import sys

import httpx

from cartremedy.runtime.state import Principal
from cartremedy.storage.postgres import PostgresStorage
from probes.t28_4_nl_affected import (
    MERCHANT_P,
    SHOPPER_P,
    answer_of,
    resource_sample,
    swap_used,
    tools_of,
    trace_for,
    wait_applied,
    wait_task,
)

# --- user-editable config ---
OUT = Path(sys.argv[1] if len(sys.argv) > 1 else ".cache/cartremedy/evidence/T28/nl-remaining")
API = os.environ.get("CARTREMEDY_PROBE_API", "http://127.0.0.1:20941")
M7_SKU = "AR-1501"
M8_SKU_A = "AR-1306"
M8_SKU_B = "AR-2002"
S3_IMAGE_A = "AR-1106"
S3_IMAGE_B = "AR-1002"
STOREFRONT = Path(".cache/upstream/commerce/examples/retail/storefront-web/public/products")
# --- end config ---


def write_json(name: str, payload) -> None:
    (OUT / name).write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n")


def listing_stock(client, headers, sku: str) -> int:
    body = client.get("/merchant/listings", headers=headers, params={"sku": sku}).json()
    listing = body.get("listing") or body
    return int(listing["stock"])


def jpeg_b64(sku: str) -> str:
    webp = STOREFRONT / f"{sku}.webp"
    jpeg = OUT / f"{sku}.jpg"
    subprocess.run(["sips", "-s", "format", "jpeg", str(webp), "--out", str(jpeg)], check=True, capture_output=True)
    return base64.b64encode(jpeg.read_bytes()).decode()


def submit(client, headers, text, key, baseline, image=None) -> dict:
    session = client.post("/sessions", headers=headers, json={"profile": "full"})
    session.raise_for_status()
    body = {"text": text}
    if image is not None:
        body["image"] = image
    turn = client.post(
        f"/sessions/{session.json()['id']}/turns",
        headers={**headers, "Prefer": "respond-async", "Idempotency-Key": key},
        json=body,
    )
    if turn.status_code >= 400:
        return {
            "http_status": turn.status_code,
            "body": turn.json() if turn.headers.get("content-type", "").startswith("application/json") else turn.text[:300],
        }
    turn.raise_for_status()
    task_id = turn.headers["location"].rsplit("/", 1)[1]
    task = wait_task(client, task_id, headers, baseline)
    view = client.get(f"/tasks/{task_id}/view", headers=headers)
    view.raise_for_status()
    return {"session_id": session.json()["id"], "task_id": task_id, "task": task, "view": view.json()}


def main() -> int:
    OUT.mkdir(parents=True, exist_ok=True)
    shopper = os.environ["CARTREMEDY_SHOPPER_TOKEN"]
    merchant = os.environ["CARTREMEDY_MERCHANT_TOKEN"]
    operator = os.environ["CARTREMEDY_OPERATOR_TOKEN"]
    db_url = os.environ["CARTREMEDY_DATABASE_URL"]
    baseline = swap_used()
    resource_sample(baseline)
    storage = PostgresStorage(db_url)
    shop = {"Authorization": f"Bearer {shopper}"}
    merch = {"Authorization": f"Bearer {merchant}"}
    fixture = {**merch, "X-Operator-Token": operator}
    results = {}
    with httpx.Client(base_url=API, timeout=60, trust_env=False) as client:
        ready = client.get("/health/ready")
        ready.raise_for_status()
        write_json("ready.json", ready.json())
        results["ready"] = {
            "profile_id": ready.json()["checks"]["profile_id"],
            "digest": ready.json()["checks"]["model_digest"],
            "vision": ready.json()["checks"]["vision"],
        }

        stock_before_fixture = listing_stock(client, merch, M7_SKU)
        incident = client.post("/merchant/incidents", headers=fixture, json={"product_id": M7_SKU, "remaining": 0})
        incident.raise_for_status()
        incident_body = incident.json()
        stock_after_fixture = listing_stock(client, merch, M7_SKU)
        m7 = submit(
            client, merch,
            "Investigate the latest stock shortage incident. Report the event id, SKU, current stock, demand, "
            "and recommended restock. If a restock is needed, stage that exact restock for my approval. "
            "Do not change any other listing.",
            "t284-m7-nl", baseline,
        )
        m7_task, m7_approvals = wait_applied(client, merch, m7["task_id"], baseline, {"manage_inventory"})
        stock_after_m7 = listing_stock(client, merch, M7_SKU)
        recheck = client.get(f"/merchant/incidents/{incident_body['id']}", headers=merch).json()
        m7_trace = trace_for(storage, m7["task_id"], MERCHANT_P)
        replay = submit(
            client, merch,
            f"Investigate incident {incident_body['id']} again. If it is already resolved, do not restock.",
            "t284-m7-replay", baseline,
        )
        stock_after_replay = listing_stock(client, merch, M7_SKU)
        replay_trace = trace_for(storage, replay["task_id"], MERCHANT_P)
        results["M7"] = {
            "incident_id": incident_body.get("id"),
            "fixture_stock_before": stock_before_fixture,
            "fixture_stock_after": stock_after_fixture,
            "recommended_restock": incident_body.get("recommended_restock"),
            "task_status": m7_task["status"],
            "answer": answer_of(m7_trace),
            "tool_calls": tools_of(m7_trace),
            "approvals": m7_approvals,
            "stock_after": stock_after_m7,
            "recheck": recheck,
            "replay_status": replay["task"]["status"],
            "replay_tools": tools_of(replay_trace),
            "stock_after_replay": stock_after_replay,
            "passed": (
                incident_body.get("product_id") == M7_SKU
                and stock_after_fixture == 0
                and "investigate_incident" in tools_of(m7_trace)
                and incident_body["id"] in (answer_of(m7_trace) or "")
                and stock_after_m7 == stock_after_fixture + int(incident_body.get("recommended_restock") or 0)
                and int(recheck.get("recommended_restock") or 0) == 0
                and stock_after_replay == stock_after_m7
            ),
        }
        write_json("m7.json", results["M7"])

        stock_a_before = listing_stock(client, merch, M8_SKU_A)
        stock_b_before = listing_stock(client, merch, M8_SKU_B)
        m8_a = submit(
            client, merch,
            f"Stage a restock of 1 unit for listing {M8_SKU_A} and wait for my approval. Do not apply it yourself.",
            "t284-m8-a", baseline,
        )
        m8_b = submit(
            client, merch,
            f"Stage a restock of 1 unit for listing {M8_SKU_B} and wait for my approval. Do not apply it yourself.",
            "t284-m8-b", baseline,
        )
        pending = client.get("/proposals/pending", headers=merch).json()
        pending_items = pending if isinstance(pending, list) else pending.get("proposals") or pending.get("items") or []
        live_pending = [item for item in pending_items if item.get("status") in {None, "pending", "waiting_approval"} or item.get("digest")]
        review = submit(
            client, merch,
            "List every currently pending approval with its proposal id, SKU, action, and status. Do not approve or reject anything.",
            "t284-m8-review", baseline,
        )
        review_trace = trace_for(storage, review["task_id"], MERCHANT_P)
        proposal_a = next((item for item in pending_items if item.get("task_id") == m8_a.get("task_id")), None)
        proposal_b = next((item for item in pending_items if item.get("task_id") == m8_b.get("task_id")), None)
        reject_a = None
        approve_b = None
        if proposal_a and proposal_a.get("digest"):
            reject_a = client.post(
                f"/proposals/{proposal_a['proposal_id']}/reject",
                headers=merch, json={"digest": proposal_a["digest"]},
            )
        if proposal_b and proposal_b.get("digest"):
            approve_b = client.post(
                f"/proposals/{proposal_b['proposal_id']}/approve",
                headers={**merch, "Prefer": "respond-async"}, json={"digest": proposal_b["digest"]},
            )
            wait_task(client, m8_b["task_id"], merch, baseline, pending={"created", "queued", "running", "waiting_approval"})
        stock_a_after = listing_stock(client, merch, M8_SKU_A)
        stock_b_after = listing_stock(client, merch, M8_SKU_B)
        review_answer = answer_of(review_trace)
        results["M8"] = {
            "task_a": m8_a["task"]["status"],
            "task_b": m8_b["task"]["status"],
            "pending_count": len(pending_items),
            "proposal_a": None if proposal_a is None else proposal_a.get("proposal_id"),
            "proposal_b": None if proposal_b is None else proposal_b.get("proposal_id"),
            "review_status": review["task"]["status"],
            "review_answer": review_answer,
            "review_tools": tools_of(review_trace),
            "reject_http": None if reject_a is None else reject_a.status_code,
            "approve_http": None if approve_b is None else approve_b.status_code,
            "stock_a_before": stock_a_before,
            "stock_a_after": stock_a_after,
            "stock_b_before": stock_b_before,
            "stock_b_after": stock_b_after,
            "passed": (
                proposal_a is not None and proposal_b is not None
                and proposal_a.get("proposal_id") != proposal_b.get("proposal_id")
                and proposal_a.get("proposal_id") in review_answer
                and proposal_b.get("proposal_id") in review_answer
                and reject_a is not None and reject_a.is_success
                and approve_b is not None and approve_b.status_code in {200, 202}
                and stock_a_after == stock_a_before
                and stock_b_after == stock_b_before + 1
            ),
        }
        write_json("m8.json", results["M8"])

        bad_session = client.post("/sessions", headers=shop, json={"profile": "full"}).json()
        invalid = client.post(
            f"/sessions/{bad_session['id']}/turns",
            headers={**shop, "Prefer": "respond-async", "Idempotency-Key": "t284-s3-bad-image"},
            json={"text": "Identify the product in this photo.", "image": "not-an-image"},
        )
        oversized = client.post(
            f"/sessions/{bad_session['id']}/turns",
            headers={**shop, "Prefer": "respond-async", "Idempotency-Key": "t284-s3-huge-image"},
            json={"text": "Identify the product in this photo.", "image": "A" * 1_400_001},
        )
        image_a = jpeg_b64(S3_IMAGE_A)
        image_b = jpeg_b64(S3_IMAGE_B)
        s3_a = submit(
            client, shop,
            "Identify the product type in this photo, then look up a matching in-stock catalog SKU and current price. Do not buy.",
            "t284-s3-image-a", baseline, image=image_a,
        )
        s3_b = submit(
            client, shop,
            "Identify the product type in this photo, then look up a matching in-stock catalog SKU and current price. Do not buy.",
            "t284-s3-image-b", baseline, image=image_b,
        )
        trace_a = trace_for(storage, s3_a["task_id"], SHOPPER_P) if s3_a.get("task_id") else []
        trace_b = trace_for(storage, s3_b["task_id"], SHOPPER_P) if s3_b.get("task_id") else []
        answer_a = answer_of(trace_a)
        answer_b = answer_of(trace_b)
        catalog_a = client.get(f"/retail/catalog/{S3_IMAGE_A}", headers=shop).json()
        catalog_b = client.get(f"/retail/catalog/{S3_IMAGE_B}", headers=shop).json()
        results["S3_image"] = {
            "invalid_http": invalid.status_code,
            "oversized_http": oversized.status_code,
            "image_a_sku": S3_IMAGE_A,
            "image_b_sku": S3_IMAGE_B,
            "status_a": None if not s3_a.get("task") else s3_a["task"]["status"],
            "status_b": None if not s3_b.get("task") else s3_b["task"]["status"],
            "answer_a": answer_a,
            "answer_b": answer_b,
            "tools_a": tools_of(trace_a),
            "tools_b": tools_of(trace_b),
            "price_a": catalog_a.get("price"),
            "price_b": catalog_b.get("price"),
            "passed": (
                invalid.status_code == 422
                and oversized.status_code in {413, 422}
                and s3_a.get("task", {}).get("status") == "succeeded"
                and s3_b.get("task", {}).get("status") == "succeeded"
                and S3_IMAGE_A in (answer_a or "")
                and S3_IMAGE_B in (answer_b or "")
                and str(catalog_a.get("price")) in (answer_a or "")
                and str(catalog_b.get("price")) in (answer_b or "")
                and S3_IMAGE_A not in (answer_b or "")
                and S3_IMAGE_B not in (answer_a or "")
            ),
        }
        write_json("s3-image.json", results["S3_image"])

    write_json("summary.json", results)
    print(json.dumps({key: value.get("passed") for key, value in results.items() if isinstance(value, dict) and "passed" in value}))
    return 0 if all(item.get("passed") for item in results.values() if isinstance(item, dict) and "passed" in item) else 1


if __name__ == "__main__":
    raise SystemExit(main())
