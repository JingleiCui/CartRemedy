"""Deterministic real-process API acceptance on the pinned Retail sandbox."""

from contextlib import contextmanager
import json
import os
from pathlib import Path
import secrets
import socket
import subprocess
import tempfile
import time

import httpx

ROOT = Path(__file__).resolve().parents[1]
EXECUTABLE = ROOT / ".venv/bin/cartremedy"


def token_headers(token):
    return {"Authorization": "Bearer " + token}


def require(response, code=200):
    assert response.status_code == code, (response.status_code, response.text)
    return response.json()


def port_number():
    with socket.socket() as socket_:
        socket_.bind(("127.0.0.1", 0))
        return socket_.getsockname()[1]


@contextmanager
def host(database, port, shopper, merchant, server_log):
    with server_log.open("a") as log:
        environment = os.environ | {"CARTREMEDY_SHOPPER_TOKEN": shopper, "CARTREMEDY_MERCHANT_TOKEN": merchant}
        process = subprocess.Popen(
            [EXECUTABLE, "serve", "--storage", "lite", "--database", database, "--port", str(port)],
            cwd=ROOT, env=environment, stdout=log, stderr=subprocess.STDOUT,
        )
        try:
            url = f"http://127.0.0.1:{port}"
            with httpx.Client(base_url=url, trust_env=False, timeout=20) as client:
                deadline = time.monotonic() + 20
                while time.monotonic() < deadline:
                    if process.poll() is not None:
                        raise RuntimeError(f"CartRemedy server exited early. See {server_log}")
                    try:
                        if client.get("/health").status_code == 200:
                            break
                    except httpx.ConnectError:
                        time.sleep(0.2)
                else:
                    raise RuntimeError("CartRemedy server startup timed out")
                print(json.dumps({"server_pid": process.pid, "port": port}), flush=True)
                yield client
        finally:
            process.terminate()
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()


def proposal(client, session, headers, name, args):
    return require(client.post(f"/sessions/{session}/proposals", headers=headers,
                               json={"tool": name, "arguments": args}), 201)


def decision(client, draft, headers, choice="approve"):
    return client.post(f"/proposals/{draft['proposal_id']}/{choice}", headers=headers, json={"digest": draft["digest"]})


def approve_without_reading_response(port, draft, token):
    body = json.dumps({"digest": draft["digest"]}).encode()
    request = (
        f"POST /proposals/{draft['proposal_id']}/approve HTTP/1.1\r\n"
        f"Host: 127.0.0.1:{port}\r\nAuthorization: Bearer {token}\r\n"
        f"Content-Type: application/json\r\nContent-Length: {len(body)}\r\nConnection: close\r\n\r\n"
    ).encode() + body
    with socket.create_connection(("127.0.0.1", port), timeout=5) as con:
        con.sendall(request)
        con.shutdown(socket.SHUT_WR)
    # The socket closes before the caller reads any response bytes.


def main():
    shopper, merchant = secrets.token_urlsafe(), secrets.token_urlsafe()
    buyer, operator = token_headers(shopper), token_headers(merchant)
    port = port_number()
    with tempfile.TemporaryDirectory(prefix="cartremedy-e2e-") as directory:
        work = Path(directory)
        log = ROOT / ".cache/cartremedy/evidence/T11/server.log"
        log.parent.mkdir(parents=True, exist_ok=True)
        log.write_text("")
        with host(work / "state.db", port, shopper, merchant, log) as client:
            buyer_session = require(client.post("/sessions", headers=buyer, json={}), 201)["id"]
            merchant_session = require(client.post("/sessions", headers=operator, json={}), 201)["id"]
            assert client.get(f"/sessions/{buyer_session}", headers=operator).status_code == 404
            require(client.put("/retail/cart/AR-1301", json={"quantity": 1}, headers=buyer))
            checkout = proposal(client, buyer_session, buyer, "checkout", {"max_total_cents": 8000})
            assert checkout["proposal"]["expected_versions"]["quote"]["total_cents"] == 4799
            approve_without_reading_response(port, checkout, shopper)
            limit = time.monotonic() + 5
            while time.monotonic() < limit:
                task = require(client.get(f"/tasks/{checkout['task_id']}", headers=buyer))
                if task["status"] == "succeeded":
                    break
                time.sleep(0.05)
            assert task["status"] == "succeeded"
            stale = proposal(client, merchant_session, operator, "manage_inventory", {"items": [
                {"listing_id": "AR-1501", "action": "restock", "quantity": 1},
            ]})
            pending = proposal(client, merchant_session, operator, "manage_inventory", {"items": [
                {"listing_id": "AR-1002", "action": "restock", "quantity": 3},
            ]})
            incident = require(client.post("/merchant/incidents", headers=operator, json={
                "product_id": "AR-1501", "remaining": 0,
            }), 201)
            assert any(order["order_id"] == "AR-77903" for order in incident["affected_orders"])
        with host(work / "state.db", port, shopper, merchant, log) as client:
            receipt = require(decision(client, checkout, buyer))
            assert require(decision(client, checkout, buyer)) == receipt
            orders = require(client.get("/retail/orders", headers=buyer))
            assert sum(order["order_id"].startswith("CR-") for order in orders) == 1
            assert client.get(f"/retail/orders/{receipt['data']['order_id']}", headers=operator).status_code == 403
            assert require(client.get("/retail/cart", headers=buyer))["item_count"] == 0
            assert require(client.get(f"/tasks/{checkout['task_id']}", headers=buyer))["status"] == "succeeded"
            assert require(decision(client, stale, operator), 409)["detail"] == "stale_state"
            assert require(decision(client, pending, operator))["status"] == "applied"
            assert require(client.get("/retail/catalog/AR-1002", headers=buyer))["in_stock"]
            updated = require(client.get(f"/merchant/incidents/{incident['id']}", headers=operator))
            fresh = proposal(client, merchant_session, operator, "manage_inventory", {"items": [
                {"listing_id": updated["product_id"], "action": "restock",
                 "quantity": updated["recommended_restock"]},
            ]})
            assert require(decision(client, fresh, operator))["status"] == "applied"
            resolved = require(client.get(f"/merchant/incidents/{incident['id']}", headers=operator))
            assert resolved["resolution"] == "stock_available" and resolved["affected_orders"] == []
            assert require(client.get("/retail/orders/AR-78214", headers=buyer))["status"] == "shipped"
            event_count = len(require(client.get(f"/sessions/{buyer_session}/events", headers=buyer)))
            replay = client.get(f"/sessions/{buyer_session}/events", headers={
                **buyer, "Accept": "text/event-stream", "Last-Event-ID": str(event_count - 1),
            })
            assert replay.text.count("id: ") == 1 and f"id: {event_count}" in replay.text
            print(json.dumps({"checkout": "read_back", "receipt_recovery": "same_receipt_no_duplicate",
                              "incident_stale": "rejected", "pending_approval_after_restart": "applied",
                              "sse_reconnected_events": 1}), flush=True)
            require(client.put("/retail/cart/AR-1606-KING-IVORY", headers=buyer, json={"quantity": 1}))
            linen = proposal(client, buyer_session, buyer, "checkout", {"max_total_cents": 5000})
            linen_order = require(decision(client, linen, buyer))["data"]["order_id"]
            require(client.post(f"/merchant/fixtures/orders/{linen_order}/delivery", headers=operator))
            aftercare = proposal(client, buyer_session, buyer, "aftercare", {
                "order_id": linen_order, "product_id": "AR-1606-KING-IVORY", "action": "exchange",
                "replacement_id": "AR-1606-KING-BLUSH", "refund_if_unavailable": True,
                "original_condition": True,
            })
            quote = aftercare["proposal"]["expected_versions"]["quote"]
            assert quote["action"] == "refund" and quote["amount_cents"] == 3700
            assert require(client.get(f"/retail/orders/{linen_order}", headers=buyer))["status"] == "delivered"
            result = require(decision(client, aftercare, buyer))
            assert result["data"]["order"]["status"] == "refunded"
            assert require(client.get(f"/retail/orders/{linen_order}", headers=buyer))["status"] == "refunded"
            print(json.dumps({"case": "F3", "requested": "exchange", "applied": "refund",
                              "amount_cents": 3700, "verified_from_order": "refunded",
                              "incident_after_fresh_approval": "stock_available"}), flush=True)


if __name__ == "__main__":
    main()
