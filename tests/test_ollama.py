import asyncio
import json
import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from cartremedy.ollama import Ollama, ProviderError


def test_rejects_remote_endpoint():
    with pytest.raises(ValueError):
        Ollama("https://ollama.com")


def test_connection_refused_has_distinct_error():
    with socket.socket() as bound:
        bound.bind(("127.0.0.1", 0))
        host = f"http://127.0.0.1:{bound.getsockname()[1]}"
        bound.close()
        with pytest.raises(ProviderError, match="unavailable"):
            Ollama(host).chat([])


def test_server_failure_empty_result_timeout_and_redirect_are_distinct():
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            case = payload["messages"][0]["content"]
            if case == "timeout":
                release.wait(2)
                return
            status, body = {
                "empty": (200, b'{"message":{"role":"assistant","content":""}}'),
                "failure": (503, b'{"error":"unavailable"}'),
                "redirect": (302, b''),
            }[case]
            self.send_response(status)
            if status == 302:
                self.send_header("Location", "https://example.com")
            self.end_headers()
            self.wfile.write(body)

    release = threading.Event()
    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        worker = threading.Thread(target=server.serve_forever)
        worker.start()
        try:
            client = Ollama(f"http://127.0.0.1:{server.server_port}")
            for case, code in [
                ("empty", "provider_empty"),
                ("failure", "http_503"),
                ("redirect", "http_302"),
                ("timeout", "timeout"),
            ]:
                with pytest.raises(ProviderError, match=code):
                    client.chat([{"role": "user", "content": case}], timeout=0.25)
        finally:
            release.set()
            server.shutdown()
            worker.join()


def test_provider_context_override_preserves_production_default(monkeypatch):
    import asyncio

    import httpx

    from cartremedy.runtime.provider import ModelRequest, OllamaProvider

    observed = []

    def respond(request):
        observed.append(json.loads(request.content)["options"]["num_ctx"])
        return httpx.Response(200, json={"message": {"content": "ok"}})

    client = httpx.AsyncClient

    def make_client(**kwargs):
        return client(transport=httpx.MockTransport(respond), **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", make_client)
    request = ModelRequest(messages=[], tools=[], max_output=16, request_id="budget")
    asyncio.run(OllamaProvider().complete(request))
    asyncio.run(OllamaProvider(context_window=16384).complete(request))
    assert observed == [8192, 16384]


def test_provider_classifies_tool_call_parse_error_and_applies_retry_options(monkeypatch):
    import asyncio

    import httpx

    from cartremedy.runtime.provider import ModelRequest, OllamaProvider

    sent = []

    def respond(request):
        body = json.loads(request.content)
        sent.append(body)
        if len(sent) == 1:
            return httpx.Response(500, json={"error": "expected element type <function> but have <parameter>"})
        if len(sent) == 2:
            return httpx.Response(500, json={"error": "internal server error"})
        return httpx.Response(200, json={"message": {"content": "ok"}})

    client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: client(transport=httpx.MockTransport(respond), **kw))
    provider = OllamaProvider()
    tool_req = ModelRequest(
        messages=[{"role": "user", "content": "hi"}],
        tools=[{"type": "function", "function": {"name": "find_products"}}],
        max_output=16, request_id="r1", context_window=16384,
    )
    with pytest.raises(ProviderError, match="tool_call_parse_error"):
        asyncio.run(provider.complete(tool_req))
    with pytest.raises(ProviderError, match="http_500"):
        asyncio.run(provider.complete(tool_req))
    retry_req = tool_req.model_copy(update={"request_id": "r2", "retry_attempt": 1})
    result = asyncio.run(provider.complete(retry_req))
    assert result.content == "ok"
    assert sent[0]["think"] is False and sent[0]["options"]["num_ctx"] == 16384 and sent[0]["options"]["temperature"] == 0
    assert sent[2]["think"] is True and sent[2]["options"]["temperature"] == 0.6 and sent[2]["options"]["seed"] == 1


def test_pinned_product_provider_checks_live_weights_before_dispatch(monkeypatch):
    from cartremedy.runtime.model_profile import DEFAULT_MODEL_PROFILES
    from cartremedy.runtime.provider import ModelRequest, OllamaProvider

    profile = DEFAULT_MODEL_PROFILES.resolve("qwen3.5-9b-16k")
    provider = OllamaProvider(profile=profile)
    monkeypatch.setattr(provider.endpoint, "metadata", lambda _model: {
        "model": profile.model_tag, "digest": "different-weights", "version": "0.40.4",
    })

    async def unexpected_dispatch(*args):
        pytest.fail("model request was dispatched with mismatched weights")

    monkeypatch.setattr(provider, "_post_once", unexpected_dispatch)
    with pytest.raises(ProviderError, match="model_version_mismatch"):
        asyncio.run(provider.complete(ModelRequest(
            messages=[{"role": "user", "content": "hello"}], tools=[], max_output=16, request_id="weight-check",
        )))
