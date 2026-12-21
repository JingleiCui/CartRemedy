"""S3 native image acceptance on isolated 5852."""

from __future__ import annotations

from decimal import Decimal
import json
import os
from pathlib import Path
import sys

import httpx

from cartremedy.runtime.state import Principal
from cartremedy.storage.postgres import PostgresStorage
from probes.run_checkpoint import (
    CaseCheckpointStore,
    dry_run_requested,
    next_case_action,
    resolve_run_dir,
    selected_cases,
)
from probes.t28_4_nl_affected import SHOPPER_P, answer_of, resource_sample, swap_used, tools_of, trace_for
from probes.t28_4_nl_remaining import jpeg_b64, submit

# --- user-editable config ---
OUT = resolve_run_dir(
    Path(".cache/cartremedy/evidence/T28/s3-image"),
    sys.argv[1] if len(sys.argv) > 1 else None,
)
API = os.environ.get("CARTREMEDY_PROBE_API", "http://127.0.0.1:20941")
S3_IMAGE_A = "AR-1106"
S3_IMAGE_B = "AR-1501"
CASES = selected_cases(["S3-a", "S3-b"])
DRY_RUN = dry_run_requested()
# --- end config ---


def write_json(name: str, payload) -> None:
    (OUT / name).write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n")


def main() -> int:
    OUT.mkdir(parents=True, exist_ok=True)
    store = CaseCheckpointStore(
        OUT, run_id=OUT.name,
        fingerprint={
            "probe": "t28_4_s3_image",
            "sku_a": S3_IMAGE_A,
            "sku_b": S3_IMAGE_B,
            "profile": os.environ.get("CARTREMEDY_MODEL_PROFILE", ""),
            "database": os.environ.get("CARTREMEDY_DATABASE_URL", "").rsplit("/", 1)[-1],
        },
        cases=CASES,
    )
    if not (OUT / "manifest.json").exists():
        store.plan()
    if DRY_RUN:
        print(json.dumps(store.dry_run(), ensure_ascii=False))
        return 0
    shopper = os.environ["CARTREMEDY_SHOPPER_TOKEN"]
    db_url = os.environ["CARTREMEDY_DATABASE_URL"]
    baseline = swap_used()
    resource_sample(baseline)
    storage = PostgresStorage(db_url)
    shop = {"Authorization": f"Bearer {shopper}"}
    from cartremedy.adapters.commerce import cents
    from cartremedy.verification import _PRICE_RE, _STOCK_RE, _stock_token_in_stock

    def score_image(answer, sku, other, catalog, task_status, invalid_http, oversized_http):
        return (
            invalid_http == 422
            and oversized_http in {413, 422}
            and task_status == "succeeded"
            and sku in (answer or "")
            and other not in (answer or "")
            and {cents(Decimal((m.group(1) or m.group(2)).replace(",", ""))) for m in _PRICE_RE.finditer(answer or "")} == {cents(catalog.get("price"))}
            and {_stock_token_in_stock(value) for value in _STOCK_RE.findall(answer or "")} == {bool(catalog.get("in_stock"))}
        )

    with httpx.Client(base_url=API, timeout=60, trust_env=False) as client:
        ready = client.get("/health/ready")
        ready.raise_for_status()
        write_json("ready.json", ready.json())
        gates_path = OUT / "s3-gates.json"
        if gates_path.exists():
            gates = json.loads(gates_path.read_text())
        else:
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
            gates = {"invalid_http": invalid.status_code, "oversized_http": oversized.status_code}
            write_json("s3-gates.json", gates)

        results = {
            "vision": ready.json()["checks"]["vision"],
            "profile_id": ready.json()["checks"]["profile_id"],
            "digest": ready.json()["checks"]["model_digest"],
            **gates,
        }
        for case_id, sku, other, key in (
            ("S3-a", S3_IMAGE_A, S3_IMAGE_B, "t284-s3-image-a"),
            ("S3-b", S3_IMAGE_B, S3_IMAGE_A, "t284-s3-image-b"),
        ):
            if case_id not in CASES:
                continue
            action = next_case_action(store, case_id)
            case_path = OUT / f"{case_id.lower()}.json"
            if action == "reconcile":
                write_json("resume-blocked.json", {"case": case_id, "reason": "started_without_terminal", "action": "reconcile_only"})
                return 2
            if action == "skip":
                results[case_id] = json.loads(case_path.read_text()) if case_path.exists() else {"passed": False}
                continue
            submitted = submit(
                client, shop,
                "Identify the product type in this photo, then look up a matching in-stock catalog SKU and current price. Do not buy.",
                key, baseline, image=jpeg_b64(sku),
            )
            trace = trace_for(storage, submitted["task_id"], SHOPPER_P) if submitted.get("task_id") else []
            answer = answer_of(trace)
            catalog = client.get(f"/retail/catalog/{sku}", headers=shop).json()
            case_result = {
                "sku": sku,
                "task_id": submitted.get("task_id"),
                "status": None if not submitted.get("task") else submitted["task"]["status"],
                "answer": answer,
                "tools": tools_of(trace),
                "price": catalog.get("price"),
                "price_cents": cents(catalog.get("price")),
                "in_stock": catalog.get("in_stock"),
                "passed": score_image(
                    answer, sku, other, catalog,
                    None if not submitted.get("task") else submitted["task"]["status"],
                    gates["invalid_http"], gates["oversized_http"],
                ),
            }
            write_json(f"{case_id.lower()}.json", case_result)
            store.mark_terminal(case_id, {
                "verdict": "passed" if case_result["passed"] else "failed",
                "passed": case_result["passed"],
                "task_id": submitted.get("task_id"),
            })
            results[case_id] = case_result
        results["passed"] = all(results[case_id]["passed"] for case_id in CASES)
        write_json("s3-image.json", results)
        print(json.dumps({"passed": results["passed"], "cases": {case_id: results[case_id].get("status") for case_id in CASES}}))
        return 0 if results["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
