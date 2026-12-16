#!/usr/bin/env bash
set -euo pipefail
root="$(cd "$(dirname "$0")/.." && pwd)"
cd "$root"
repo=.cache/upstream/commerce
revision=fdb88e34c4e414671fc87a5df2018ebe3bf1e81d
if [[ ! -d "$repo/.git" ]]; then
    mkdir -p "$repo"
    git -C "$repo" init
    git -C "$repo" fetch --depth 1 https://github.com/anthropics/commerce-agents.git "$revision"
    git -C "$repo" checkout --detach "$revision"
fi
if [[ "$(git -C "$repo" rev-parse HEAD)" != "$revision" ]]; then
    printf 'Retail checkout has an unexpected revision\n' >&2
    exit 2
fi

uv venv --allow-existing --python 3.12 .cache/upstream/retail-env
python="$root/.cache/upstream/retail-env/bin/python"
cd "$repo"
# Use upstream's runtime pins without pulling in its alternate Claude Agent SDK.
awk '/^[a-zA-Z0-9._-]+==/' requirements.txt > "$root/.cache/upstream/retail-constraints.txt"
uv pip install --python "$python" -c "$root/.cache/upstream/retail-constraints.txt" \
    './commerce-common[examples]' ./shopping-agent/core ./merchant-agent/core \
    ./shopping-agent/runtime-messages-api ./merchant-agent/runtime-messages-api \
    "$(sed -n '/^pytest==/p' requirements-dev.txt)" \
    "$(sed -n '/^pytest-asyncio==/p' requirements-dev.txt)"
cd "$root"
"$python" probes/retail_backend.py
PYTHONPATH="$root/probes:$root/$repo/examples" "$python" -c '
import sys
from network_guard import restrict_network
restrict_network()
import pytest
sys.exit(pytest.main(sys.argv[1:]))
' -q --asyncio-mode=auto "$repo/examples/retail/api/tests/test_mock_retail.py" \
    "$repo/examples/retail/api/tests/test_retail_merchant_backend.py"
