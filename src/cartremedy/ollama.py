"""Ollama's native protocol over a direct loopback connection."""

import http.client
import ipaddress
import json
from contextlib import contextmanager
from urllib.parse import urlsplit

MODEL = "qwen3.5:9b"
DEFAULT_URL = "http://127.0.0.1:11434"


class ProviderError(RuntimeError):
    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


class Ollama:
    def __init__(self, url: str = DEFAULT_URL, *, model: str = MODEL):
        endpoint = urlsplit(url)
        try:
            loopback = ipaddress.ip_address(endpoint.hostname or "").is_loopback
        except ValueError:
            loopback = False
        if (
            not loopback
            or endpoint.scheme != "http"
            or endpoint.username is not None
            or endpoint.path not in ("", "/")
            or endpoint.query
            or endpoint.fragment
        ):
            raise ValueError("Ollama requires a numeric HTTP loopback endpoint")
        self.host = endpoint.hostname
        self.port = endpoint.port or 80
        self.model = model

    @contextmanager
    def _request(self, path, payload=None, timeout=120):
        connection = http.client.HTTPConnection(self.host, self.port, timeout=timeout)
        try:
            if payload is None:
                connection.request("GET", path)
            else:
                connection.request("POST", path, json.dumps(payload), {"Content-Type": "application/json"})
            with connection.getresponse() as response:
                if response.status != 200:
                    raise ProviderError(f"http_{response.status}")
                yield response
        except TimeoutError as exc:
            raise ProviderError("timeout") from exc
        except (OSError, http.client.HTTPException) as exc:
            raise ProviderError("unavailable") from exc
        finally:
            connection.close()

    @staticmethod
    def _decode(data):
        try:
            value = json.loads(data)
        except (ValueError, UnicodeError) as exc:
            raise ProviderError("invalid_response") from exc
        if not isinstance(value, dict) or "error" in value:
            raise ProviderError("invalid_response")
        return value

    def metadata(self, model: str | None = None):
        target = model or self.model
        with self._request("/api/version") as response:
            version = self._decode(response.read()).get("version")
        with self._request("/api/tags") as response:
            tags = self._decode(response.read()).get("models", [])
        for tag in tags:
            if tag.get("name") == target and tag.get("digest") and tag.get("size", 0) > 0:
                return {"version": version, "model": target, "digest": tag["digest"],
                        "size": tag.get("size"), "details": tag.get("details"),
                        "capabilities": tag.get("capabilities")}
        raise ProviderError("local_model_unavailable")

    @staticmethod
    def _payload(messages, tools, think, output, stream, *, model: str = MODEL, temperature: float = 0, num_ctx: int = 8192):
        return {
            "model": model, "messages": messages, "tools": tools, "think": think,
            "stream": stream, "options": {"temperature": temperature, "num_ctx": num_ctx, "num_predict": output},
        }

    def chat(self, messages, *, tools=(), think=False, output=1024, timeout=120):
        payload = self._payload(messages, tools, think, output, False, model=self.model)
        with self._request("/api/chat", payload, timeout) as response:
            value = self._decode(response.read())
        message = value.get("message")
        if not isinstance(message, dict):
            raise ProviderError("invalid_response")
        if not (message.get("content") or message.get("tool_calls")):
            raise ProviderError("provider_empty")
        return value

    @contextmanager
    def stream(self, messages, *, output=256, timeout=120):
        payload = self._payload(messages, (), False, output, True)
        with self._request("/api/chat", payload, timeout) as response:
            yield (self._decode(line) for line in response)
