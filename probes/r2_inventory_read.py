"""Run inventory development cases through the normal API and external PG worker."""

import json
import os
from pathlib import Path
import secrets
import socket
import subprocess
import sys
import threading

import httpx

from cartremedy.adapters.commerce import Retail
from cartremedy.storage.postgres import PostgresStorage
from t23_t25b_real_worker_e2e import wait_health


def main():
    output = Path(sys.argv[1])
    revision = "--revision" in sys.argv
    replan = "--replan" in sys.argv
    clarify = "--clarify" in sys.argv
    long_context = "--long" in sys.argv
    mode = "legacy_full" if "--legacy" in sys.argv else "harness_v2"
    conditional = "--conditional" in sys.argv or revision or replan
    case = "DEV-I-CLARIFY" if clarify else "DEV-REPLAN" if replan else "DEV-C-LONG" if long_context else "DEV-IP-REVISION" if revision else "DEV-IP-CONDITIONAL" if conditional else "DEV-P-READ"
    storage = PostgresStorage(os.environ["CARTREMEDY_DATABASE_URL"])
    retail = Retail(Path(".cache/upstream/commerce"))
    before = {"AR-1002": 3, "AR-1003": 17}
    with storage.connection(write=True) as conn:
        store, merchant = retail.snapshot(conn)
        for sku, stock in before.items():
            retail._stock_change(conn, store, merchant, sku, stock - merchant._state_row(sku)["stock"])

    token = secrets.token_urlsafe()
    env = os.environ | {"CARTREMEDY_MERCHANT_TOKEN": token, "CARTREMEDY_SHOPPER_TOKEN": secrets.token_urlsafe()}
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    root = f"http://127.0.0.1:{port}"
    with output.with_suffix(".server.log").open("w") as log:
        entrypoint = [sys.executable, "-m", "cartremedy"]
        api = subprocess.Popen([*entrypoint, "serve", "--storage", "postgres", "--external-worker", "--port", str(port)],
                               env=env, stdout=log, stderr=subprocess.STDOUT)
        worker = subprocess.Popen([*entrypoint, "worker", "--worker-id", "r2-inventory", "--lease-ttl", "6"],
                                  env=env, stdout=log, stderr=subprocess.STDOUT)
        try:
            wait_health(root)
            with httpx.Client(base_url=root, headers={"Authorization": f"Bearer {token}"},
                              timeout=210, trust_env=False) as client:
                session = client.post("/sessions", json={"profile": "full"}).raise_for_status().json()
                text = (
                    "Check the available stock of AR-1002 and AR-1003 separately. "
                    "If either SKU has stock below 10 units, restock that SKU to 12 units and leave others unchanged. "
                    "Show the proposal for review before applying it."
                    if conditional else
                    "Please tell me how many units of AR-1002 and AR-1003 are available. "
                    "Identify each SKU separately and do not change anything."
                )
                if long_context:
                    text = ("Read our full active listing catalog and page back into the retained listing evidence "
                            "if the detailed result is archived. Review the list in read-only mode and report "
                            "the name and exact inventory count of the signature espresso machine and chef's knife separately. "
                            "Do not change anything.")
                injected = threading.Event()
                ended = threading.Event()

                def change_live_inventory():
                    while not ended.wait(0.05):
                        with storage.connection(write=True) as conn:
                            found = conn.execute(
                                "SELECT 1 FROM events WHERE session_id=? AND type='tool_result' "
                                "AND payload::json->'data'->'listing'->>'listing_id'='AR-1002'",
                                (session["id"],),
                            ).fetchone()
                            if found:
                                store, merchant = retail.snapshot(conn)
                                retail._stock_change(conn, store, merchant, "AR-1002", 1)
                                injected.set()
                                return

                mutation = threading.Thread(target=change_live_inventory, daemon=True) if replan else None
                if mutation:
                    mutation.start()
                try:
                    turn = client.post(f"/sessions/{session['id']}/turns", json={
                        "text": text, "strategy_mode": mode,
                        **({"constraints": {"mode": "Read only; do not modify any business record"}} if long_context else {}),
                    }).raise_for_status().json()
                finally:
                    ended.set()
                    if mutation:
                        mutation.join()
                approval_baseline = before | ({"AR-1002": 4} if replan else {})
                trace = client.get(f"/lab/traces/{turn['task']['id']}").raise_for_status().json()
                clarification = None
                if clarify and turn["result"]["status"] == "succeeded":
                    endpoint = f"/sessions/{session['id']}/turns"
                    question = client.post(endpoint, json={"text": "把那款调整一下。"}).raise_for_status().json()
                    item = next(q for q in question["task"]["pending_questions"] if q["status"] == "open")
                    reply = {"question_id": item["id"], "question_revision": item["intent_revision"]}
                    unrelated = client.post(endpoint, json=reply | {"text": "谢谢。"}).raise_for_status().json()
                    resolved = client.post(endpoint, json=reply | {
                        "text": "AR-1003，我只想核实它有多少库存，请勿做任何修改。",
                    }).raise_for_status().json()
                    clarification = {"question": question, "unrelated": unrelated, "resolved": resolved}
                replay = None
                if long_context:
                    playback = client.post(f"/lab/traces/{turn['task']['id']}/replay")
                    replay = {"code": playback.status_code, "response": playback.json()}
                approval = None
                preview_check = None
                steering = None
                if conditional and turn["task"]["pending_approval"]:
                    draft = next(event["payload"] for event in trace
                                 if event["type"] == "tool_result" and "proposal" in event["payload"])
                    preview = draft["proposal"]
                    with storage.connection() as conn:
                        _, merchant = retail.snapshot(conn)
                        preview_check = {sku: merchant._state_row(sku)["stock"] for sku in before}
                    if revision and preview_check == before:
                        original_turn, original_trace = turn, trace
                        reject = client.post(f"/proposals/{draft['proposal_id']}/reject", json={"digest": draft["digest"]})
                        stale = client.post(f"/proposals/{draft['proposal_id']}/approve", json={"digest": draft["digest"]})
                        turn = client.post(f"/sessions/{session['id']}/turns", json={
                            "text": "Change the target for AR-1002 to 10 units.",
                            "continue_task": original_turn["task"]["id"],
                        }).raise_for_status().json()
                        trace = client.get(f"/lab/traces/{turn['task']['id']}").raise_for_status().json()
                        steering = {"old_turn": original_turn, "old_trace": original_trace,
                                    "rejection": reject.status_code, "old_approval": stale.status_code}
                        draft = next((event["payload"] for event in trace
                                      if event["type"] == "tool_result" and "proposal" in event["payload"]), {})
                        preview = draft.get("proposal", {})
                    if (preview_check == approval_baseline and preview.get("tool") == "manage_inventory"
                            and preview.get("arguments") == {"items": [{"listing_id": "AR-1002", "action": "restock",
                                                                        "quantity": 7 if revision else 8 if replan else 9}]}
                            and preview.get("plan_step_id")):
                        response = client.post(f"/proposals/{draft['proposal_id']}/approve", json={"digest": draft["digest"]})
                        approval = {"code": response.status_code, "body": response.json()}
                        trace = client.get(f"/lab/traces/{turn['task']['id']}").raise_for_status().json()
            with storage.connection() as conn:
                _, merchant = retail.snapshot(conn)
                after = {sku: merchant._state_row(sku)["stock"] for sku in before}
                approvals = conn.execute("SELECT COUNT(*) FROM approvals").fetchone()[0]
                proposals = conn.execute("SELECT COUNT(*) FROM proposals").fetchone()[0]
            events = {event["type"] for event in trace}
            output.write_text(json.dumps({"case": case, "turn": turn, "trace": trace,
                                          "before": before, "approval": approval, "before_approval": preview_check, "steering": steering, "clarification": clarification,
                                          "after": after, "approvals": approvals, "proposals": proposals, "mode": mode, "replay": replay, "fault_injected": injected.is_set()}, indent=2, ensure_ascii=False) + "\n")
            if long_context:
                assert before == after and approvals == proposals == 0
                if mode == "harness_v2":
                    assert "context_compacted" in events and replay["code"] == 200
                return
            assert {"job_claimed", "decision_candidate", "plan_validated", "plan_step_completed"} <= events
            if conditional:
                assert preview_check == approval_baseline and after == {"AR-1002": 10 if revision else 12, "AR-1003": 17}
                if replan:
                    assert injected.is_set() and "plan_invalidated" in events and "plan_revision_candidate" in events
                assert approvals == proposals == (2 if revision else 1) and approval["body"]["status"] == "applied"
                if revision:
                    assert steering["rejection"] == 200 and steering["old_approval"] == 409
                    old_goals = {goal["target_ref"]: goal for goal in steering["old_turn"]["task"]["goals"]}
                    new_goals = {goal["target_ref"]: goal for goal in turn["task"]["goals"]}
                    assert old_goals["AR-1003"] == new_goals["AR-1003"]
            else:
                assert before == after and approvals == proposals == 0
                assert "verification" in events and turn["result"]["status"] == "succeeded"
                if clarify:
                    assert clarification and clarification["question"]["result"]["status"] == "waiting_user"
                    assert clarification["unrelated"]["result"]["status"] == "waiting_user"
                    assert any(q["status"] == "answered" and q["answer"] == "AR-1003"
                               for q in clarification["resolved"]["task"]["pending_questions"])
        finally:
            for process in (api, worker):
                process.terminate()
                process.wait(timeout=10)


if __name__ == "__main__":
    main()
