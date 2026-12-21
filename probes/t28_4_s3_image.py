"""S3 native image acceptance on isolated 5852."""

from __future__ import annotations

import json
import os
from pathlib import Path
import sys

import httpx

from cartremedy.runtime.state import Principal
from cartremedy.storage.postgres import PostgresStorage
from probes.t28_4_nl_affected import SHOPPER_P, answer_of, resource_sample, swap_used, tools_of, trace_for
from probes.t28_4_nl_remaining import jpeg_b64, submit

# --- user-editable config ---
OUT = Path(sys.argv[1] if len(sys.argv) > 1 else ".cache/cartremedy/evidence/T28/s3-image")
API = os.environ.get("CARTREMEDY_PROBE_API", "http://127.0.0.1:20941")
S3_IMAGE_A = "AR-1106"
S3_IMAGE_B = "AR-1501"
# --- end config ---


def write_json(name: str, payload) -> None:
    (OUT / name).write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n")


def main() -> int:
    OUT.mkdir(parents=True, exist_ok=True)
    shopper = os.environ["CARTREMEDY_SHOPPER_TOKEN"]
    db_url = os.environ["CARTREMEDY_DATABASE_URL"]
    baseline = swap_used()
    resource_sample(baseline)
    storage = PostgresStorage(db_url)
    shop = {"Authorization": f"Bearer {shopper}"}
    with httpx.Client(base_url=API, timeout=60, trust_env=False) as client:
        ready = client.get("/health/ready")
        ready.raise_for_status()
        write_json("ready.json", ready.json())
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
        s3_a = submit(
            client, shop,
            "Identify the product type in this photo, then look up a matching in-stock catalog SKU and current price. Do not buy.",
            "t284-s3-image-a", baseline, image=jpeg_b64(S3_IMAGE_A),
        )
        s3_b = submit(
            client, shop,
            "Identify the product type in this photo, then look up a matching in-stock catalog SKU and current price. Do not buy.",
            "t284-s3-image-b", baseline, image=jpeg_b64(S3_IMAGE_B),
        )
        trace_a = trace_for(storage, s3_a["task_id"], SHOPPER_P) if s3_a.get("task_id") else []
        trace_b = trace_for(storage, s3_b["task_id"], SHOPPER_P) if s3_b.get("task_id") else []
        answer_a = answer_of(trace_a)
        answer_b = answer_of(trace_b)
        catalog_a = client.get(f"/retail/catalog/{S3_IMAGE_A}", headers=shop).json()
        catalog_b = client.get(f"/retail/catalog/{S3_IMAGE_B}", headers=shop).json()
        result = {
            "vision": ready.json()["checks"]["vision"],
            "profile_id": ready.json()["checks"]["profile_id"],
            "digest": ready.json()["checks"]["model_digest"],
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
        write_json("s3-image.json", result)
        print(json.dumps({"passed": result["passed"], "status_a": result["status_a"], "status_b": result["status_b"]}))
        return 0 if result["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
