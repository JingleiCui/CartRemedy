"""Run the pinned MLX server with verified weights and an actual token limit."""

import argparse
from copy import deepcopy
from functools import partial
from importlib.metadata import version
import json
import os
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from cartremedy.runtime.mlx_snapshot import snapshot_digest, snapshot_files, snapshot_signature

MLX_LM_VERSION = "0.32.2"
MLX_VERSION = "0.32.5"


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("snapshot", type=Path)
    parser.add_argument("--context-window", type=int, choices=(8192, 12288, 16384), default=8192)
    args = parser.parse_args()
    if version("mlx-lm") != MLX_LM_VERSION or version("mlx") != MLX_VERSION:
        parser.error("This launcher requires the verified MLX and MLX-LM versions")
    os.environ["HF_HUB_OFFLINE"] = "1"
    from mlx_lm import server
    from mlx_lm.utils import load_tokenizer

    path = args.snapshot.resolve(strict=True)
    files = snapshot_files(path)
    signature = snapshot_signature(files)
    digest = snapshot_digest(files)
    if snapshot_signature(files) != signature:
        parser.error("MLX snapshot changed while hashing")
    tokenizer = load_tokenizer(path, tokenizer_config_extra={"trust_remote_code": False})
    model_id = str(path)

    def intact():
        return snapshot_files(path) == files and snapshot_signature(files) == signature

    class PinnedHandler(server.APIHandler):
        def do_GET(self):
            if self.path == "/cartremedy/memory":
                try:
                    import mlx.core as mx

                    payload = {
                        "active_bytes": int(mx.get_active_memory()),
                        "peak_bytes": int(mx.get_peak_memory()),
                        "cache_bytes": int(mx.get_cache_memory()),
                    }
                    status = 200
                except Exception:
                    payload = {
                        "active_bytes": None, "peak_bytes": None, "cache_bytes": None,
                        "error": "mlx_memory_unavailable",
                    }
                    status = 503
                self._set_completion_headers(status)
                self.end_headers()
                self.wfile.write(json.dumps(payload).encode())
                return
            if self.path != "/cartremedy/model":
                return super().do_GET()
            try:
                valid = intact()
            except (OSError, ValueError):
                valid = False
            self._set_completion_headers(200 if valid else 409)
            self.end_headers()
            result = {
                "model_id": model_id, "digest": digest, "context_window": args.context_window,
                "mlx_lm_version": MLX_LM_VERSION, "mlx_version": MLX_VERSION,
            } if valid else {"error": "model_version_mismatch"}
            self.wfile.write(json.dumps(result).encode())

        def do_POST(self):
            if self.path != "/v1/chat/completions":
                self._set_completion_headers(404)
                self.end_headers()
                return
            return super().do_POST()

        def validate_model_parameters(self):
            super().validate_model_parameters()
            window = self.body.get("cartremedy_context_window")
            if self.requested_model != model_id or self.adapter or not intact():
                raise ValueError("model_version_mismatch")
            if type(window) is not int or window not in (8192, 12288, 16384) or window > args.context_window:
                raise ValueError("context_window_exceeded")
            if self.chat_template_kwargs or self.body.get("role_mapping"):
                raise ValueError("unsupported_chat_template_override")
            messages = deepcopy(self.body.get("messages", []))
            if not messages or any(not isinstance(msg.get("content"), str) for msg in messages):
                raise ValueError("text_messages_required")
            server.process_message_content(messages, keep_images=False)
            prompt = tokenizer.apply_chat_template(
                messages, tools=self.body.get("tools") or None, tokenize=True,
                add_generation_prompt=True,
            )
            if len(prompt) + self.max_tokens > window:
                raise ValueError("context_window_exceeded")
            print(json.dumps({"prompt_tokens": len(prompt), "reserved_output": self.max_tokens, "context_window": window}), flush=True)

    server._run_http_server = partial(server._run_http_server, handler_class=PinnedHandler)
    server.maybe_set_recommended_wired_limit = lambda: None
    sys.argv = [
        sys.argv[0], "--model", model_id, "--host", "127.0.0.1", "--port", "11436",
        "--decode-concurrency", "1", "--prompt-concurrency", "1",
    ]
    server.main()


if __name__ == "__main__":
    main()
