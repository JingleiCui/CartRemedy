"""RT-08: inspect whether the pinned chat template changes when thinking flags are set.

This does not load 27B weights and does not send unverified think parameters to the server.
"""

from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
SNAPSHOT = Path(
    "/Users/cuijinglei/.cache/huggingface/hub/models--mlx-community--Qwen3.8-27B-4bit/"
    "snapshots/b935172e4bb5dcd0543774a34748fb92422e3027"
)
MLX_PYTHON = Path("/Users/cuijinglei/.local/share/uv/tools/mlx-lm/bin/python")
RUN_ID = str(int(time.time()))
OUT = Path(sys.argv[1]) if len(sys.argv) > 1 else ROOT / ".cache/cartremedy/evidence/T05" / f"rt08-thinking-template-{RUN_ID}"

SCRIPT = r"""
import json, sys
from pathlib import Path
from mlx_lm.utils import load_tokenizer

tok = load_tokenizer(Path(sys.argv[1]), tokenizer_config_extra={"trust_remote_code": False})
messages = [{"role": "user", "content": "What is AR-1002 price?"}]
variants = {
    "default": {},
    "enable_thinking_false": {"enable_thinking": False},
    "enable_thinking_true": {"enable_thinking": True},
    "reasoning_effort_low": {"reasoning_effort": "low"},
}
out = {}
for name, kwargs in variants.items():
    try:
        rendered = tok.apply_chat_template(messages, tokenize=False, add_generation_prompt=True, **kwargs)
        out[name] = {"ok": True, "chars": len(rendered), "tail": rendered[-180:]}
    except TypeError as exc:
        out[name] = {"ok": False, "error": str(exc)}
print(json.dumps(out, ensure_ascii=False))
"""


def main() -> int:
    OUT.mkdir(parents=True, exist_ok=False)
    raw = subprocess.check_output([str(MLX_PYTHON), "-c", SCRIPT, str(SNAPSHOT)], text=True, timeout=60)
    variants = json.loads(raw.strip().splitlines()[-1])
    default_tail = (variants.get("default") or {}).get("tail")
    report = {
        "snapshot": str(SNAPSHOT),
        "loaded_weights": False,
        "server_request_changed": False,
        "note": "Template inspection only. Live MLX protocol for enable_thinking/reasoning_effort remains unverified; runtime still does not send these fields.",
        "variants": variants,
        "thinking_flag_changes_template": any(
            (variants.get(name) or {}).get("ok") and (variants.get(name) or {}).get("tail") != default_tail
            for name in ("enable_thinking_false", "enable_thinking_true", "reasoning_effort_low")
        ),
    }
    (OUT / "probe.json").write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n")
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
