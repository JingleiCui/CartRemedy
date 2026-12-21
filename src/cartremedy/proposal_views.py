"""Shared scoped proposal query and public projection for HTTP and merchant tools."""

from __future__ import annotations

import base64
import binascii
from datetime import datetime
import json

from .privacy import redact
from .runtime_control import canonical_digest


class CursorError(ValueError):
    def __init__(self, status_code: int, detail: str):
        self.status_code = status_code
        self.detail = detail
        super().__init__(detail)


def scoped_cursor(principal, cursor, *view):
    cursor_scope = canonical_digest([principal.tenant_id, principal.role, principal.actor_id, *view])
    if cursor is None:
        return cursor_scope, []
    try:
        scope_key, timestamp, row_id = json.loads(base64.b64decode(cursor, altchars=b"-_", validate=True))
        if scope_key != cursor_scope:
            raise CursorError(404, "Cursor not found")
        if not isinstance(timestamp, str) or not isinstance(row_id, str) or not row_id:
            raise ValueError
        if timestamp:
            datetime.fromisoformat(timestamp)
    except CursorError:
        raise
    except (ValueError, TypeError, binascii.Error) as exc:
        raise CursorError(422, "Invalid cursor") from exc
    return cursor_scope, [timestamp, row_id]


def next_view_cursor(rows, limit, scope_key, time_column):
    if len(rows) <= limit:
        return None
    last = rows[limit - 1]
    return base64.urlsafe_b64encode(json.dumps(
        [scope_key, str(last[time_column]), last["id"]], separators=(",", ":"),
    ).encode()).decode()


def public_preview(stored):
    rows = []
    preview = stored.get("preview") or {}
    quote = (stored.get("expected_versions") or {}).get("quote") or {}
    for item in preview.get("items", []):
        change = item.get("change") or {}
        for line in change.get("items", []):
            rows.append({key: redact(line[key]) for key in ("target", "field", "before", "after")
                         if key in line and isinstance(line[key], (str, int, float, bool, type(None)))})
        for note in change.get("guardrail_notes") or []:
            rows.append({"field": "note", "after": redact(note)})
        if item.get("reason"):
            rows.append({"field": "rejected", "after": redact(item["reason"])})
    if stored["tool"] == "draft_campaign":
        args = stored.get("arguments") or {}
        for key in ("name", "objective", "audience", "copy_text", "listing_ids"):
            if key in args:
                rows.append({"field": key, "after": redact(args[key])})
    if stored["tool"] in ("checkout", "aftercare", "set_cart_quantity"):
        facts = quote or preview
        for line in facts.get("lines", []):
            rows.append({key: redact(line[key]) for key in
                         ("title", "product_id", "quantity", "unit_cents", "line_total_cents") if key in line})
        for key in ("action", "order_id", "product_id", "quantity", "unit_cents", "amount_cents",
                    "replacement_id", "replacement_price_cents", "currency", "policy_version",
                    "shipping_cents", "cart_revision", "total_cents"):
            if facts.get(key) is not None:
                rows.append({"field": key, "after": redact(facts[key])})
    return rows


def proposal_skus(stored) -> list[str]:
    args = stored.get("arguments") or {}
    skus = []
    for item in args.get("items") or []:
        sku = item.get("listing_id") or item.get("product_id") or item.get("target")
        if isinstance(sku, str) and sku not in skus:
            skus.append(sku)
    for key in ("listing_id", "product_id", "replacement_id"):
        value = args.get(key)
        if isinstance(value, str) and value not in skus:
            skus.append(value)
    for row in public_preview(stored):
        for key in ("target", "product_id"):
            value = row.get(key)
            if isinstance(value, str) and value.startswith("AR-") and value not in skus:
                skus.append(value)
    return skus or ["no_sku"]


def list_filtered_proposals(storage, principal, *, backend: str, status: str, limit: int, cursor: str | None):
    cursor_scope, position = scoped_cursor(principal, cursor, "proposals", backend, status)
    filters = {
        "actionable": "effect_status='pending'",
        "inflight": "effect_status IN ('queued','applying')",
        "attention": "effect_status IN ('effect_unknown','partial','failed')",
        "history": "effect_status NOT IN ('pending','queued','applying')",
    }
    seek = " AND (event_time,id) < (?,?)" if position else ""
    params = [principal.actor_id, principal.role, principal.tenant_id, backend, *position, limit + 1]
    with storage.connection() as conn:
        rows = conn.execute(
            """WITH current_proposals AS (
                SELECT p.id, p.task_id, p.digest, p.body, r.result AS receipt_json, t.status AS task_status,
                    COALESCE((
                        SELECT MIN(e.timestamp) FROM events e
                        WHERE e.task_id=t.id AND e.type='proposal_staged'
                        AND e.payload::jsonb->>'proposal_id'=p.id
                    ), '') AS event_time,
                    CASE
                        WHEN r.result IS NOT NULL AND r.result::jsonb->'data'->>'status'='partial' THEN 'partial'
                        WHEN r.result IS NOT NULL THEN COALESCE(r.result::jsonb->>'status','applied')
                        WHEN j.status IN ('succeeded','effect_unknown') THEN 'effect_unknown'
                        WHEN a.decision='rejected' THEN 'rejected'
                        WHEN j.status='ready' THEN 'queued'
                        WHEN j.status='running' THEN 'applying'
                        WHEN a.decision='approved' THEN 'effect_unknown'
                        WHEN (p.body::jsonb->>'expires_at')::timestamptz <= NOW() THEN 'expired'
                        WHEN j.status IS NOT NULL THEN j.status
                        WHEN t.status='waiting_approval' AND t.state::jsonb->>'pending_approval'=p.id
                            AND t.revision=(p.body::jsonb->>'task_revision')::bigint+1
                            AND (p.body::jsonb->>'intent_revision' IS NULL
                                 OR t.state::jsonb->>'intent_revision'=p.body::jsonb->>'intent_revision')
                            AND (p.body::jsonb->>'plan_revision' IS NULL
                                 OR t.state::jsonb->>'plan_revision'=p.body::jsonb->>'plan_revision')
                            THEN 'pending'
                        ELSE 'superseded'
                    END AS effect_status
                FROM proposals p JOIN tasks t ON t.id=p.task_id JOIN sessions s ON s.id=t.session_id
                LEFT JOIN approvals a ON a.proposal_id=p.id
                LEFT JOIN receipts r ON r.proposal_id=p.id
                LEFT JOIN task_jobs j ON j.dedup_key='approve:' || p.id
                WHERE s.actor_id=? AND s.role=? AND s.tenant_id=? AND s.backend=?
            ) SELECT * FROM current_proposals WHERE """ + filters[status] + seek
            + " ORDER BY event_time DESC,id DESC LIMIT ?", tuple(params),
        ).fetchall()
    next_cursor = next_view_cursor(rows, limit, cursor_scope, "event_time")
    items = []
    for row in rows[:limit]:
        proposal = json.loads(row["body"])
        receipt = json.loads(row["receipt_json"]) if row["receipt_json"] else {}
        data = receipt.get("data") or {}
        receipt_rows = []
        if proposal["tool"] in {"manage_inventory", "manage_pricing", "manage_promotion", "update_listing"}:
            for item in data.get("items") or []:
                lines = (item.get("change") or {}).get("items") or []
                for line in lines:
                    receipt_rows.append({key: redact(line[key]) for key in ("target", "field", "before", "after")
                                         if key in line and isinstance(line[key], (str, int, float, bool, type(None)))}
                                        | {"status": item.get("status")})
                if not lines and item.get("status") == "rejected":
                    receipt_rows.append({"status": "rejected", "reason": redact(item.get("reason", ""))})
        order_ref = None
        if proposal["tool"] in {"checkout", "aftercare"}:
            order_ref = data.get("order_id") or (data.get("order") or {}).get("order_id")
        items.append({
            "proposal_id": row["id"], "task_id": row["task_id"], "digest": row["digest"],
            "status": row["effect_status"], "task_status": row["task_status"], "created_at": row["event_time"] or None,
            "expires_at": proposal.get("expires_at"), "summary": proposal.get("tool"),
            "receipt_ref": receipt.get("receipt_id"), "preview_rows": public_preview(proposal),
            "receipt_rows": receipt_rows, "order_ref": order_ref,
            "action": proposal.get("tool"), "skus": proposal_skus(proposal),
        })
    return {"proposals": items, "next_cursor": next_cursor}


def pending_approval_tool_view(page: dict) -> dict:
    return {
        "proposals": [
            {
                "proposal_id": row["proposal_id"],
                "status": "pending",
                "action": row.get("action") or row.get("summary"),
                "skus": row.get("skus") or ["no_sku"],
                "preview_rows": row.get("preview_rows") or [],
                "expires_at": row.get("expires_at"),
            }
            for row in page.get("proposals") or []
        ],
        "next_cursor": page.get("next_cursor"),
    }
