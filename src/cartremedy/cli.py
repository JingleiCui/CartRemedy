import argparse
import json
import os
from pathlib import Path
import sys

from .doctor import run_checks
from .ollama import Ollama, ProviderError


def main():
    parser = argparse.ArgumentParser(prog="cartremedy")
    subcommands = parser.add_subparsers(dest="command", required=True)
    subcommands.add_parser("doctor", help="run real checks against the local Ollama model")
    serve = subcommands.add_parser("serve", help="start the local CartRemedy API")
    serve.add_argument("--storage", choices=["postgres", "lite"], default="postgres")
    serve.add_argument("--database-url", default=None)
    serve.add_argument("--database", type=Path, default=Path(".cache/cartremedy/state.db"))
    serve.add_argument("--backend", choices=["retail", "medusa"], default="retail")
    serve.add_argument("--retail", type=Path, default=Path(".cache/upstream/commerce"))
    serve.add_argument("--port", type=int, default=20830)
    serve.add_argument("--external-worker", action="store_true",
                       help="Do not start an embedded PG worker; rely on standalone `cartremedy worker` processes.")
    worker_cmd = subcommands.add_parser("worker", help="run a standalone durable PostgreSQL Agent Worker")
    worker_cmd.add_argument("--database-url", default=None)
    worker_cmd.add_argument("--backend", choices=["retail", "medusa"], default="retail")
    worker_cmd.add_argument("--retail", type=Path, default=Path(".cache/upstream/commerce"))
    worker_cmd.add_argument("--worker-id", default=None)
    worker_cmd.add_argument("--lease-ttl", type=int, default=30)
    replay = subcommands.add_parser("replay", help="replay one stored trace offline")
    replay.add_argument("trace_id")
    replay.add_argument("--database", type=Path, default=Path(".cache/cartremedy/state.db"))
    evaluation = subcommands.add_parser("eval", help="run local-only model and Retail checks")
    run_eval = evaluation.add_subparsers(dest="evaluation", required=True).add_parser("run")
    run_eval.add_argument("--profile", choices=["smoke", "public-dev", "public-held-out"], default="smoke")
    run_eval.add_argument("--provider", choices=["ollama"], default="ollama")
    run_eval.add_argument("--task-id", choices=["0", "1", "2", "3", "4"], default="0")
    run_eval.add_argument("--strategy", choices=["all", "candidate", "full"], default="all")
    args = parser.parse_args()
    if args.command == "eval":
        return evaluate(args.profile, args.task_id, args.strategy)
    if args.command == "replay":
        return replay_trace(args.database, args.trace_id)
    if args.command == "serve":
        return serve_api(
            args.database, args.port, args.retail,
            storage_mode=args.storage, database_url=args.database_url, backend=args.backend,
            external_worker=args.external_worker,
        )
    if args.command == "worker":
        return run_worker(
            args.retail, database_url=args.database_url, backend=args.backend,
            worker_id=args.worker_id, lease_ttl=args.lease_ttl,
        )
    try:
        for record in run_checks():
            print(json.dumps(record, ensure_ascii=False), flush=True)
    except ProviderError as exc:
        print(json.dumps({"passed": False, "error": exc.code}), flush=True)
        return 1
    return 0 if record["passed"] else 1


def serve_api(path, port, retail_path, *, storage_mode="postgres", database_url=None, backend="retail", external_worker=False):
    import uvicorn

    from .adapters.commerce import Retail
    from .api import create_app
    from .durable import reconcile_and_recover, redact_dsn
    from .runtime.provider import OllamaProvider
    from .runtime.state import Principal
    from .storage import Storage
    from .storage.postgres import DEFAULT_PG_URL, PostgresStorage

    shopper = os.environ.get("CARTREMEDY_SHOPPER_TOKEN")
    merchant = os.environ.get("CARTREMEDY_MERCHANT_TOKEN")
    if not shopper or not merchant or shopper == merchant:
        print("Set distinct CARTREMEDY_SHOPPER_TOKEN and CARTREMEDY_MERCHANT_TOKEN values.", file=sys.stderr)
        return 2
    try:
        Ollama().metadata()
    except ProviderError as exc:
        print(f"Local Ollama preflight failed: {exc.code}", file=sys.stderr)
        return 1
    identities = {
        shopper: Principal(actor_id="demo-user", role="shopping", tenant_id="acme-retail"),
        merchant: Principal(actor_id="demo-operator", role="merchant", tenant_id="acme-retail"),
    }
    if storage_mode == "postgres":
        url = database_url or os.environ.get("CARTREMEDY_DATABASE_URL", DEFAULT_PG_URL)
        try:
            storage = PostgresStorage(url)
            storage.check_health()
        except Exception as exc:
            print(f"Formal PostgreSQL storage unavailable ({redact_dsn(url)}): {exc}", file=sys.stderr)
            return 1
    else:
        storage = Storage(path)
    reconcile_and_recover(storage)
    use_embedded = (not external_worker) and (os.environ.get("CARTREMEDY_EXTERNAL_WORKER", "") != "1")

    if backend == "medusa":
        from .adapters.medusa import MedusaAdapter

        medusa_url = os.environ.get("CARTREMEDY_MEDUSA_URL", "http://127.0.0.1:9000")
        pub_key = os.environ.get("CARTREMEDY_MEDUSA_PUBLISHABLE_KEY", "")
        admin_tok = os.environ.get("CARTREMEDY_MEDUSA_ADMIN_TOKEN", "")
        if not pub_key:
            print("Set CARTREMEDY_MEDUSA_PUBLISHABLE_KEY for Medusa backend.", file=sys.stderr)
            return 2
        adapter = MedusaAdapter(medusa_url, publishable_key=pub_key, admin_token=admin_tok)
        app = create_app(
            storage, identities, provider=OllamaProvider(storage=storage, worker_id="api-medusa"), registry=adapter.registry(),
            retail=None, embedded_worker=use_embedded,
        )
    else:
        if not retail_path.is_dir():
            print("Prepare the pinned Retail checkout with bash probes/retail.sh.", file=sys.stderr)
            return 2
        app = create_app(
            storage, identities, provider=OllamaProvider(storage=storage, worker_id="api-retail"), retail=Retail(retail_path),
            embedded_worker=use_embedded,
        )
    uvicorn.run(app, host="127.0.0.1", port=port)
    return 0


def run_worker(retail_path, *, database_url=None, backend="retail", worker_id=None, lease_ttl=30):
    import asyncio
    from .adapters.commerce import Retail
    from .durable import reconcile_and_recover, redact_dsn
    from .runtime.provider import OllamaProvider
    from .storage.postgres import DEFAULT_PG_URL, PostgresStorage
    from .worker import AgentWorker

    url = database_url or os.environ.get("CARTREMEDY_DATABASE_URL", DEFAULT_PG_URL)
    try:
        storage = PostgresStorage(url)
        storage.check_health()
    except Exception as exc:
        print(f"Worker PostgreSQL unavailable ({redact_dsn(url)}): {exc}", file=sys.stderr)
        return 1
    reconcile_and_recover(storage)
    if backend == "medusa":
        from .adapters.medusa import MedusaAdapter

        medusa_url = os.environ.get("CARTREMEDY_MEDUSA_URL", "http://127.0.0.1:9000")
        pub_key = os.environ.get("CARTREMEDY_MEDUSA_PUBLISHABLE_KEY", "")
        admin_tok = os.environ.get("CARTREMEDY_MEDUSA_ADMIN_TOKEN", "")
        adapter = MedusaAdapter(medusa_url, publishable_key=pub_key, admin_token=admin_tok)
        retail, registry = None, adapter.registry()
    else:
        retail = Retail(retail_path)
        registry = retail.registry(storage)
    worker = AgentWorker(
        storage,
        OllamaProvider(storage=storage, worker_id=worker_id or f"worker-{os.getpid()}"),
        registry,
        retail,
        worker_id=worker_id,
        lease_ttl=lease_ttl,
    )
    print(json.dumps({"event": "worker_started", "worker_id": worker.worker_id, "pid": os.getpid(),
                      "backend": backend, "dsn": redact_dsn(url)}), flush=True)
    try:
        asyncio.run(worker.run_forever())
    except KeyboardInterrupt:
        return 0
    return 0


def replay_trace(path, task_id):
    import asyncio
    from .lab import Divergence, replay_turn
    from .runtime.state import Principal
    from .storage import Storage

    if not path.is_file():
        print("Trace database does not exist.", file=sys.stderr)
        return 2
    storage = Storage(path)
    with storage.connection() as conn:
        principal = conn.execute(
            "SELECT s.actor_id, s.role, s.tenant_id FROM sessions s JOIN tasks t ON t.session_id=s.id WHERE t.id=?",
            (task_id,),
        ).fetchone()
    if principal is None:
        print("Trace not found.", file=sys.stderr)
        return 2
    try:
        result = asyncio.run(replay_turn([event.model_dump(mode="json")
                                         for event in storage.trace(task_id, Principal(**dict(principal)))]))
    except Divergence as exc:
        print(json.dumps({"status": "replay_divergence", "reason": str(exc)}))
        return 1
    print(result.model_dump_json())
    return 0


def evaluate(profile, task_id, strategy):
    import subprocess

    source = Path.cwd()
    if not (source / "probes/tau2_local.sh").is_file():
        print("Run evaluation from the CartRemedy repository root.", file=sys.stderr)
        return 2
    print(json.dumps({"profile": profile, "provider": "ollama", "api_budget_yuan": 0}), flush=True)
    if profile.startswith("public-"):
        benchmark_id = "held-out" if profile == "public-held-out" else task_id
        steps = [["bash", "probes/tau2_local.sh", benchmark_id, "--strategy", strategy]]
    else:
        steps = [[sys.executable, "probes/acceptance.py"], [sys.executable, "probes/retrieval.py"],
                 [sys.executable, "probes/model_journeys.py"]]
    failed = False
    for command in steps:
        failed |= subprocess.run(command, cwd=source, check=False).returncode != 0
    return int(failed)
