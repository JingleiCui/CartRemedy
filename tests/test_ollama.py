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
