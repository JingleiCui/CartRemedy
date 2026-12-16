#!/usr/bin/env bash
set -euo pipefail
root="$(cd "$(dirname "$0")/.." && pwd)"
cd "$root"
mkdir -p .cache/release-check
target="$(mktemp -d "$root/.cache/release-check/checkout.XXXXXX")"
printf 'Fresh checkout at %s\n' "$target"
rsync -a --exclude=.git --exclude=.idea --exclude=.cache --exclude=.venv \
    --exclude=__pycache__ --exclude=.pytest_cache --exclude=docs/evidence/ "$root/" "$target/"
mkdir -p "$target/.cache/upstream"
git clone --quiet "$root/.cache/upstream/commerce" "$target/.cache/upstream/commerce"
cd "$target"
uv sync --locked --python 3.12
uv run --locked pytest -q
uv run --locked cartremedy --help
