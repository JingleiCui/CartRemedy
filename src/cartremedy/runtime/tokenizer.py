"""Actual MLX tokenizer counts for context budgeting. Falls back to a conservative upper bound."""

from __future__ import annotations

import atexit
import json
import os
from pathlib import Path
import subprocess
import threading

_LOCK = threading.Lock()
_PROC: subprocess.Popen | None = None
_AVAILABLE: bool | None = None

DEFAULT_MLX_PYTHON = Path("/Users/cuijinglei/.local/share/uv/tools/mlx-lm/bin/python")
DEFAULT_SNAPSHOT = Path(
    "/Users/cuijinglei/.cache/huggingface/hub/models--mlx-community--Qwen3.8-27B-4bit/"
    "snapshots/b935172e4bb5dcd0543774a34748fb92422e3027"
)

_SERVER = r"""
import json, sys
from pathlib import Path
from mlx_lm.utils import load_tokenizer

tok = load_tokenizer(Path(sys.argv[1]), tokenizer_config_extra={"trust_remote_code": False})

def encode_len(text):
    if not text:
        return 0
    return len(tok.encode(text, add_special_tokens=False))

for line in sys.stdin:
    req = json.loads(line)
    op = req.get("op")
    if op == "encode":
        n = encode_len(req.get("text") or "")
    elif op == "chat":
        prompt = tok.apply_chat_template(
            req["messages"], tools=req.get("tools") or None, tokenize=True, add_generation_prompt=True,
        )
        n = len(prompt)
    else:
        n = -1
    sys.stdout.write(json.dumps({"tokens": n}) + "\n")
    sys.stdout.flush()
"""


def mlx_python() -> Path | None:
    override = os.environ.get("CARTREMEDY_MLX_TOKENIZER_PYTHON")
    path = Path(override) if override else DEFAULT_MLX_PYTHON
    return path if path.is_file() else None


def snapshot_path() -> Path | None:
    override = os.environ.get("CARTREMEDY_MLX_SNAPSHOT")
    path = Path(override) if override else DEFAULT_SNAPSHOT
    if path.is_dir() and (path / "tokenizer.json").is_file():
        return path
    return None


def tokenizer_available() -> bool:
    global _AVAILABLE
    if _AVAILABLE is None:
        _AVAILABLE = mlx_python() is not None and snapshot_path() is not None
    return _AVAILABLE


def conservative_token_upper_bound(value) -> int:
    raw = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    if not raw:
        return 1
    # UTF-8 bytes and code points are both upper bounds for the audited Qwen3.8 samples.
    return max(1, len(raw), len(raw.encode("utf-8")))


def _stop() -> None:
    global _PROC
    proc = _PROC
    _PROC = None
    if proc is None:
        return
    try:
        proc.stdin.close()
    except Exception:
        pass
    try:
        proc.terminate()
        proc.wait(timeout=2)
    except Exception:
        proc.kill()


atexit.register(_stop)


def _ensure_proc() -> subprocess.Popen:
    global _PROC
    if _PROC is not None and _PROC.poll() is None:
        return _PROC
    python = mlx_python()
    snapshot = snapshot_path()
    if python is None or snapshot is None:
        raise RuntimeError("mlx_tokenizer_unavailable")
    _PROC = subprocess.Popen(
        [str(python), "-u", "-c", _SERVER, str(snapshot)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
    )
    return _PROC


def _ask(payload: dict) -> int:
    with _LOCK:
        proc = _ensure_proc()
        assert proc.stdin is not None and proc.stdout is not None
        proc.stdin.write(json.dumps(payload, ensure_ascii=False) + "\n")
        proc.stdin.flush()
        line = proc.stdout.readline()
        if not line:
            _stop()
            raise RuntimeError("mlx_tokenizer_eof")
        tokens = int(json.loads(line)["tokens"])
        if tokens < 0:
            raise RuntimeError("mlx_tokenizer_bad_op")
        return tokens


def count_text_tokens(value) -> int:
    raw = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    if tokenizer_available():
        try:
            return max(1, _ask({"op": "encode", "text": raw})) if raw else 0
        except Exception:
            return conservative_token_upper_bound(raw)
    return conservative_token_upper_bound(raw)


def count_chat_tokens(messages: list[dict], tools: list[dict] | None = None) -> int:
    cleaned = [{k: v for k, v in message.items() if k != "images" and not str(k).startswith("_")} for message in messages]
    if tokenizer_available():
        try:
            return _ask({"op": "chat", "messages": cleaned, "tools": tools or None})
        except Exception:
            pass
    return conservative_token_upper_bound(cleaned) + conservative_token_upper_bound(tools or [])


def estimator_name() -> str:
    return "mlx_chat_template_v1" if tokenizer_available() else "conservative_utf8_upper_v1"
