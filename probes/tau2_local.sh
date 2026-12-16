#!/usr/bin/env bash
set -euo pipefail
root="$(cd "$(dirname "$0")/.." && pwd)"
cd "$root"
repo=.cache/upstream/tau2
revision=d92229001ad574251e4696545abcae1e74c3edaf
if [[ ! -d "$repo/.git" ]]; then
    mkdir -p "$repo"
    git -C "$repo" init
    git -C "$repo" fetch --depth 1 https://github.com/sierra-research/tau2-bench.git "$revision"
    git -C "$repo" checkout --detach "$revision"
fi
if [[ "$(git -C "$repo" rev-parse HEAD)" != "$revision" ]]; then
    printf 'Tau2 checkout has an unexpected revision\n' >&2
    exit 2
fi
uv sync --locked --python 3.12 --project "$repo"
mkdir -p .cache/benchmarks
env -i PATH="$PATH" PYTHONPATH="$root/src" TERM=dumb HOME="$HOME" \
    "$repo/.venv/bin/python" probes/tau2_local.py "$@"
