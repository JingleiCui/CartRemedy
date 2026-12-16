"""Provider-independent request/response records and the Ollama adapter."""

import hashlib
import json
from typing import Protocol

import httpx
from pydantic import Field, JsonValue, ValidationError

from cartremedy.privacy import redact
from cartremedy.ollama import DEFAULT_URL, Ollama, ProviderError
from .state import Record


class ProposedCall(Record):
    name: str
    arguments: dict[str, JsonValue] = Field(default_factory=dict)
    provider_id: str | None = None


class ModelRequest(Record):
    messages: list[dict[str, JsonValue]]
    tools: list[dict[str, JsonValue]]
    max_output: int
    request_id: str

    @staticmethod
    def _digest(payload):
        value = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
        return hashlib.sha256(value.encode()).hexdigest()

    def schema_digest(self):
        return self._digest(self.tools)

    def context_digest(self):
        return self._digest(redact(self.messages))


class ModelResponse(Record):
    content: str = ""
    calls: list[ProposedCall] = Field(default_factory=list)
    stop_reason: str | None = None
    input_tokens: int | None = Field(default=None, ge=0)
    output_tokens: int | None = Field(default=None, ge=0)


class Provider(Protocol):
    async def complete(self, request: ModelRequest) -> ModelResponse: ...


class OllamaProvider:
    def __init__(self, url=DEFAULT_URL):
        self.endpoint = Ollama(url)
        self.url = url.rstrip("/")

    async def complete(self, request: ModelRequest) -> ModelResponse:
        payload = self.endpoint._payload(request.messages, request.tools, False, request.max_output, False)
        try:
            async with httpx.AsyncClient(trust_env=False, follow_redirects=False, timeout=120) as client:
                response = await client.post(f"{self.url}/api/chat", json=payload)
        except httpx.TimeoutException as exc:
            raise ProviderError("timeout") from exc
        except httpx.RequestError as exc:
            raise ProviderError("unavailable") from exc
        if response.status_code != 200:
            raise ProviderError(f"http_{response.status_code}")
        data = self.endpoint._decode(response.content)
        try:
            message = data["message"]
            calls = [
                ProposedCall(name=call["function"]["name"], arguments=call["function"]["arguments"],
                             provider_id=call.get("id"))
                for call in message.get("tool_calls", [])
            ]
            result = ModelResponse(
                content=message.get("content", ""), calls=calls, stop_reason=data.get("done_reason"),
                input_tokens=data.get("prompt_eval_count"), output_tokens=data.get("eval_count"),
            )
        except (KeyError, AttributeError, TypeError, ValidationError) as exc:
            raise ProviderError("invalid_response") from exc
        if not (result.content or result.calls):
            raise ProviderError("provider_empty")
        return result
