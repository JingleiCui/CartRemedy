"""RT-02: staged MLX timeouts, stream progress, and incomplete tool-call rejection."""

import asyncio
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import threading
import time

import pytest

from cartremedy.ollama import ProviderError
from cartremedy.runtime.model_profile import ModelProfile
from cartremedy.runtime.provider import MlxOpenAIProvider, ModelRequest


def _profile(**overrides) -> ModelProfile:
    payload = dict(
        profile_id="rt02-mlx",
        provider="mlx_openai",
        server_key="http://127.0.0.1:9",
        model_tag="mlx-community/Qwen3.8-27B-4bit",
        expected_digest="07a3cb1eb266984ec45b625a4496a591cb6d20aae817ec187812bfea584cc655",
        context_window=8192,
        quantization="mlx-4bit",
        tool_protocol_revision="openai-chat-v1",
        request_timeout_s=2.0,
        connect_timeout_s=0.5,
        first_token_timeout_s=0.8,
        generation_idle_timeout_s=0.25,
        queue_timeout_s=0.4,
    )
    payload.update(overrides)
    return ModelProfile(**payload)


class _Handler(BaseHTTPRequestHandler):
    script = []

    def log_message(self, *_args):
        return

    def do_GET(self):
        if self.path != "/cartremedy/model":
            self.send_error(404)
            return
        body = json.dumps({
            "model_id": "/tmp/rt02-snapshot",
            "digest": "07a3cb1eb266984ec45b625a4496a591cb6d20aae817ec187812bfea584cc655",
            "context_window": 8192,
            "mlx_lm_version": "0.32.2",
            "mlx_version": "0.32.5",
        }).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        length = int(self.headers.get("Content-Length", "0"))
        self.rfile.read(length)
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        for delay, event in self.script:
            time.sleep(delay)
            if event is None:
                break
            self.wfile.write(f"data: {json.dumps(event)}\n\n".encode())
            self.wfile.flush()
        self.wfile.write(b"data: [DONE]\n\n")
        self.wfile.flush()


@pytest.fixture
def mlx_server():
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()


def _provider(server, **overrides) -> MlxOpenAIProvider:
    host, port = server.server_address
    return MlxOpenAIProvider(profile=_profile(server_key=f"http://{host}:{port}", **overrides), boot_id="rt02")


def _request() -> ModelRequest:
    return ModelRequest(
        messages=[{"role": "user", "content": "price?"}],
        tools=[{"type": "function", "function": {"name": "get_product", "parameters": {"type": "object"}}}],
        max_output=32,
        request_id="rt02:1",
        context_window=8192,
    )


def test_slow_stream_with_progress_is_not_killed_by_old_fixed_deadline(mlx_server):
    _Handler.script = [
        (0.05, {"choices": [{"delta": {"content": "A"}, "finish_reason": None}]}),
        (0.15, {"choices": [{"delta": {"content": "B"}, "finish_reason": None}]}),
        (0.15, {"choices": [{"delta": {"content": "C"}, "finish_reason": "stop"}], "usage": {"prompt_tokens": 4, "completion_tokens": 3}}),
    ]
    provider = _provider(mlx_server, request_timeout_s=2.0, generation_idle_timeout_s=0.3, first_token_timeout_s=0.4)
    started = time.monotonic()
    response = asyncio.run(provider.complete(_request()))
    elapsed = time.monotonic() - started
    assert response.content == "ABC"
    assert elapsed > 0.2
    assert response.calls == []
    assert response.timing["progress_events"] >= 3
    assert response.timing["ttft_s"] is not None


def test_stalled_stream_hits_generation_idle_timeout(mlx_server):
    _Handler.script = [
        (0.02, {"choices": [{"delta": {"content": "A"}, "finish_reason": None}]}),
        (0.6, None),
    ]
    provider = _provider(mlx_server, generation_idle_timeout_s=0.2, request_timeout_s=2.0)
    with pytest.raises(ProviderError) as exc:
        asyncio.run(provider.complete(_request()))
    assert exc.value.code == "generation_idle_timeout"


def test_streamed_tool_call_is_reassembled_before_return(mlx_server):
    _Handler.script = [
        (0.01, {"choices": [{"delta": {"tool_calls": [{"index": 0, "id": "call_1", "function": {"name": "get_product", "arguments": ""}}]}, "finish_reason": None}]}),
        (0.01, {"choices": [{"delta": {"tool_calls": [{"index": 0, "function": {"arguments": "{\"sku\":"}}]}, "finish_reason": None}]}),
        (0.01, {"choices": [{"delta": {"tool_calls": [{"index": 0, "function": {"arguments": "\"AR-1301\"}"}}]}, "finish_reason": "tool_calls"}]}),
    ]
    provider = _provider(mlx_server)
    response = asyncio.run(provider.complete(_request()))
    assert len(response.calls) == 1
    assert response.calls[0].name == "get_product"
    assert response.calls[0].arguments == {"sku": "AR-1301"}
    assert response.calls[0].provider_id == "call_1"


def test_incomplete_streamed_tool_call_is_rejected(mlx_server):
    _Handler.script = [
        (0.01, {"choices": [{"delta": {"tool_calls": [{"index": 0, "id": "call_1", "function": {"name": "get_product", "arguments": "{\"sku\":"}}]}, "finish_reason": None}]}),
        (0.01, {"choices": [{"delta": {}, "finish_reason": "stop"}]}),
    ]
    provider = _provider(mlx_server)
    with pytest.raises(ProviderError) as exc:
        asyncio.run(provider.complete(_request()))
    assert exc.value.code == "incomplete_tool_call"
