import argparse
import json
import os
from pathlib import Path
import sys

from .doctor import run_checks
from .ollama import Ollama, ProviderError
from .runtime.model_profile import DEFAULT_PRODUCT_PROFILE_ID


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
    serve.add_argument("--model-profile", default=os.environ.get("CARTREMEDY_MODEL_PROFILE", DEFAULT_PRODUCT_PROFILE_ID))
    worker_cmd = subcommands.add_parser("worker", help="run a standalone durable PostgreSQL Agent Worker")
    worker_cmd.add_argument("--database-url", default=None)
    worker_cmd.add_argument("--backend", choices=["retail", "medusa"], default="retail")
    worker_cmd.add_argument("--retail", type=Path, default=Path(".cache/upstream/commerce"))
    worker_cmd.add_argument("--worker-id", default=None)
    worker_cmd.add_argument("--lease-ttl", type=int, default=30)
    worker_cmd.add_argument("--model-profile", default=os.environ.get("CARTREMEDY_MODEL_PROFILE", DEFAULT_PRODUCT_PROFILE_ID))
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
            external_worker=args.external_worker, model_profile=args.model_profile,
        )
    if args.command == "worker":
        return run_worker(
            args.retail, database_url=args.database_url, backend=args.backend,
            worker_id=args.worker_id, lease_ttl=args.lease_ttl, model_profile=args.model_profile,
        )
    try:
        for record in run_checks():
            print(json.dumps(record, ensure_ascii=False), flush=True)
    except ProviderError as exc:
        print(json.dumps({"passed": False, "error": exc.code}), flush=True)
        return 1
    return 0 if record["passed"] else 1


def serve_api(path, port, retail_path, *, storage_mode="postgres", database_url=None, backend="retail", external_worker=False, model_profile=DEFAULT_PRODUCT_PROFILE_ID):
    import uvicorn

    from .adapters.commerce import Retail
    from .api import create_app
    from .durable import reconcile_and_recover, redact_dsn
    from .runtime.model_profile import DEFAULT_MODEL_PROFILES
    from .runtime.provider import build_provider
    from .runtime.state import Principal
    from .storage import Storage
    from .storage.postgres import DEFAULT_PG_URL, PostgresStorage

    os.environ.setdefault("CARTREMEDY_MANAGE_RESIDENCY", "1")
    shopper = os.environ.get("CARTREMEDY_SHOPPER_TOKEN")
    merchant = os.environ.get("CARTREMEDY_MERCHANT_TOKEN")
    if not shopper or not merchant or shopper == merchant:
        print("Set distinct CARTREMEDY_SHOPPER_TOKEN and CARTREMEDY_MERCHANT_TOKEN values.", file=sys.stderr)
        return 2
    try:
        prof = DEFAULT_MODEL_PROFILES.resolve(model_profile)
    except ValueError as exc:
        print(f"Invalid --model-profile: {exc}", file=sys.stderr)
        return 2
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
    prov = build_provider(prof, storage=storage, worker_id=f"api-{backend}")
    try:
        if prof.provider == "mlx_openai":
            prov.verify_live_identity()
        else:
            prov.verify_pinned_digest()
    except ProviderError as exc:
        print(f"Local {prof.provider} preflight failed ({prof.profile_id}): {exc.code}", file=sys.stderr)
        return 1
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
            storage, identities, provider=prov, registry=adapter.registry(),
            retail=None, embedded_worker=use_embedded,
        )
    else:
        if not retail_path.is_dir():
            print("Prepare the pinned Retail checkout with bash probes/retail.sh.", file=sys.stderr)
            return 2
        app = create_app(
            storage, identities, provider=prov, retail=Retail(retail_path),
            embedded_worker=use_embedded,
        )
    uvicorn.run(app, host="127.0.0.1", port=port, timeout_graceful_shutdown=5)
    return 0


def run_worker(retail_path, *, database_url=None, backend="retail", worker_id=None, lease_ttl=30, model_profile=DEFAULT_PRODUCT_PROFILE_ID):
    import asyncio
    from .adapters.commerce import Retail
    from .durable import reconcile_and_recover, redact_dsn
    from .runtime.model_profile import DEFAULT_MODEL_PROFILES
    from .runtime.provider import build_provider
    from .storage.postgres import DEFAULT_PG_URL, PostgresStorage
    from .worker import AgentWorker

    os.environ.setdefault("CARTREMEDY_MANAGE_RESIDENCY", "1")
    try:
        prof = DEFAULT_MODEL_PROFILES.resolve(model_profile)
    except ValueError as exc:
        print(f"Invalid --model-profile: {exc}", file=sys.stderr)
        return 2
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
    wid = worker_id or f"worker-{os.getpid()}"
    prov = build_provider(prof, storage=storage, worker_id=wid)
    try:
        if prof.provider == "mlx_openai":
            prov.verify_live_identity()
        else:
            prov.verify_pinned_digest()
    except ProviderError as exc:
        print(f"Worker {prof.provider} preflight failed ({prof.profile_id}): {exc.code}", file=sys.stderr)
        return 1
    worker = AgentWorker(
        storage,
        prov,
        registry,
        retail,
        worker_id=wid,
        lease_ttl=lease_ttl,
    )
    print(json.dumps({"event": "worker_started", "worker_id": worker.worker_id, "pid": os.getpid(),
                      "backend": backend, "model_profile": prof.profile_id, "dsn": redact_dsn(url)}), flush=True)
    async def serve_until_stopped():
        import signal

        stop = asyncio.Event()
        loop = asyncio.get_running_loop()
        loop.add_signal_handler(signal.SIGTERM, stop.set)
        try:
            await worker.run_forever(stop_event=stop)
        finally:
            loop.remove_signal_handler(signal.SIGTERM)

    try:
        asyncio.run(serve_until_stopped())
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
