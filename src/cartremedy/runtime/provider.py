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
    retry_attempt: int = Field(default=0, ge=0)
    context_window: int | None = Field(default=None, ge=1024)
    profile_digest: str | None = None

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


def _is_tool_call_parse_error(response: httpx.Response) -> bool:
    if response.status_code != 500:
        return False
    try:
        error = str(response.json().get("error", "")).lower()
    except (ValueError, AttributeError, TypeError):
        return False
    return any(marker in error for marker in ("expected element type", "tool call", "unmarshal"))


class OllamaProvider:
    def __init__(self, url=DEFAULT_URL, *, context_window=8192, profile=None, storage=None, worker_id="api", boot_id="default", max_retries=1):
        self.profile = profile
        self.storage = storage
        self.worker_id = worker_id
        self.boot_id = boot_id
        self.max_retries = max(0, min(int(max_retries), 1))
        if profile is not None:
            self.endpoint = Ollama(profile.server_key, model=profile.model_tag)
            self.url = profile.server_key.rstrip("/")
            self.context_window = profile.context_window
            self.timeout = profile.request_timeout_s
        else:
            self.endpoint = Ollama(url)
            self.url = url.rstrip("/")
            self.context_window = context_window
            self.timeout = 120.0

    def verify_pinned_digest(self) -> dict | None:
        if self.profile is None:
            return None
        from .model_profile import verify_live_profile_digest

        meta = self.endpoint.metadata(self.profile.model_tag)
        verify_live_profile_digest(self.profile, meta)
        return meta

    async def _post_once(self, payload: dict, request: ModelRequest) -> ModelResponse:
        try:
            async with httpx.AsyncClient(trust_env=False, follow_redirects=False, timeout=self.timeout) as client:
                response = await client.post(f"{self.url}/api/chat", json=payload)
        except httpx.TimeoutException as exc:
            raise ProviderError("timeout") from exc
        except httpx.RequestError as exc:
            raise ProviderError("unavailable") from exc
        if response.status_code != 200:
            if request.tools and _is_tool_call_parse_error(response):
                raise ProviderError("tool_call_parse_error")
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

    async def complete(self, request: ModelRequest) -> ModelResponse:
        import asyncio
        if self.profile is not None and request.profile_digest and request.profile_digest != self.profile.profile_digest:
            raise ProviderError("model_version_mismatch")
        think_policy = self.profile.think_policy if self.profile is not None else "retry_only"
        think = (think_policy == "always") or (think_policy == "retry_only" and request.retry_attempt > 0)
        max_output = request.max_output
        if self.profile is not None:
            max_output = min(max_output, self.profile.max_output_per_request)
        num_ctx = request.context_window or self.context_window
        temp = self.profile.temperature if self.profile is not None else 0
        payload = self.endpoint._payload(
            request.messages, request.tools, think, max_output, False,
            model=self.endpoint.model, temperature=temp, num_ctx=num_ctx,
        )
        if think and request.retry_attempt > 0:
            payload["options"]["temperature"] = round(min(0.4 + 0.2 * request.retry_attempt, 0.8), 2)
            payload["options"]["top_p"] = 0.95
            payload["options"]["top_k"] = 20
            payload["options"]["seed"] = request.retry_attempt

        gate = None
        breaker = None
        if self.storage is not None and getattr(self.storage, "dialect", "sqlite") == "postgresql":
            from cartremedy.runtime_control import CircuitOpenError, InferenceGate, ProviderCircuitBreaker, SlotQuarantinedError
            breaker = ProviderCircuitBreaker(self.storage, server_key=self.url)
            gate = InferenceGate(self.storage, server_key=self.url, boot_id=self.boot_id)
            try:
                breaker.before_call(self.worker_id)
            except CircuitOpenError as exc:
                raise ProviderError("circuit_open") from exc
            try:
                lease = await gate.acquire(f"{self.worker_id}:{request.request_id}", wait_timeout_s=min(30.0, self.timeout))
            except SlotQuarantinedError as exc:
                raise ProviderError("slot_quarantined") from exc
        else:
            lease = None

        stop_hb = asyncio.Event()
        hb_task = None
        if gate is not None and lease is not None:
            async def _hb():
                while not stop_hb.is_set():
                    await asyncio.sleep(5.0)
                    if not stop_hb.is_set():
                        await asyncio.to_thread(gate.heartbeat, lease)
            hb_task = asyncio.create_task(_hb())

        quarantined = False
        try:
            attempts = 0
            while True:
                try:
                    res = await self._post_once(payload, request)
                    if breaker is not None:
                        await asyncio.to_thread(breaker.record_success, self.worker_id)
                    return res
                except ProviderError as exc:
                    if breaker is not None:
                        await asyncio.to_thread(breaker.record_failure, self.worker_id, exc.code)
                    if exc.code == "timeout" and gate is not None and lease is not None:
                        await asyncio.to_thread(gate.quarantine, lease, "timeout_uncertain")
                        quarantined = True
                        raise
                    if exc.code in ("unavailable", "http_503", "http_429") and attempts < self.max_retries:
                        attempts += 1
                        await asyncio.sleep(0.5)
                        continue
                    raise
        finally:
            stop_hb.set()
            if hb_task is not None:
                hb_task.cancel()
                try:
                    await hb_task
                except asyncio.CancelledError:
                    pass
            if gate is not None and lease is not None and not quarantined:
                await asyncio.to_thread(gate.release, lease)


class MlxOpenAIProvider:
    """Local loopback OpenAI-compatible provider for Apple Silicon MLX (mlx_lm.server), sharing PG InferenceGate and CircuitBreaker."""

    def __init__(self, *, profile, storage=None, worker_id="api", boot_id="mlx-default", max_retries=1):
        self.profile = profile
        self.storage = storage
        self.worker_id = worker_id
        self.boot_id = boot_id
        self.max_retries = max(0, min(int(max_retries), 1))
        self.url = profile.server_key.rstrip("/")
        self.context_window = profile.context_window
        self.timeout = profile.request_timeout_s

    async def _post_once(self, payload: dict) -> ModelResponse:
        try:
            async with httpx.AsyncClient(trust_env=False, follow_redirects=False, timeout=self.timeout) as client:
                response = await client.post(f"{self.url}/v1/chat/completions", json=payload)
        except httpx.TimeoutException as exc:
            raise ProviderError("timeout") from exc
        except httpx.RequestError as exc:
            raise ProviderError("unavailable") from exc
        if response.status_code != 200:
            raise ProviderError(f"http_{response.status_code}")
        try:
            data = response.json()
            choice = data["choices"][0]
            msg = choice["message"]
            calls = []
            for tc in msg.get("tool_calls") or []:
                fn = tc["function"]
                raw_args = fn.get("arguments", "{}")
                parsed_args = json.loads(raw_args) if isinstance(raw_args, str) else dict(raw_args)
                calls.append(ProposedCall(name=fn["name"], arguments=parsed_args, provider_id=tc.get("id")))
            usage = data.get("usage") or {}
            result = ModelResponse(
                content=msg.get("content") or "",
                calls=calls,
                stop_reason=choice.get("finish_reason"),
                input_tokens=usage.get("prompt_tokens"),
                output_tokens=usage.get("completion_tokens"),
            )
        except (KeyError, IndexError, ValueError, TypeError, ValidationError) as exc:
            raise ProviderError("invalid_response") from exc
        if not (result.content or result.calls):
            raise ProviderError("provider_empty")
        return result

    async def complete(self, request: ModelRequest) -> ModelResponse:
        import asyncio

        if request.profile_digest and request.profile_digest != self.profile.profile_digest:
            raise ProviderError("model_version_mismatch")
        max_output = min(request.max_output, self.profile.max_output_per_request)
        payload = {
            "model": self.profile.model_tag,
            "messages": request.messages,
            "max_tokens": max_output,
            "temperature": self.profile.temperature,
        }
        if request.tools:
            payload["tools"] = request.tools

        gate = None
        breaker = None
        if self.storage is not None and getattr(self.storage, "dialect", "sqlite") == "postgresql":
            from cartremedy.runtime_control import CircuitOpenError, InferenceGate, ProviderCircuitBreaker, SlotQuarantinedError
            breaker = ProviderCircuitBreaker(self.storage, server_key=self.url)
            gate = InferenceGate(self.storage, server_key=self.url, boot_id=self.boot_id)
            try:
                breaker.before_call(self.worker_id)
            except CircuitOpenError as exc:
                raise ProviderError("circuit_open") from exc
            try:
                lease = await gate.acquire(f"{self.worker_id}:{request.request_id}", wait_timeout_s=min(30.0, self.timeout))
            except SlotQuarantinedError as exc:
                raise ProviderError("slot_quarantined") from exc
        else:
            lease = None

        quarantined = False
        try:
            attempts = 0
            while True:
                try:
                    res = await self._post_once(payload)
                    if breaker is not None:
                        await asyncio.to_thread(breaker.record_success, self.worker_id)
                    return res
                except ProviderError as exc:
                    if breaker is not None:
                        await asyncio.to_thread(breaker.record_failure, self.worker_id, exc.code)
                    if exc.code == "timeout" and gate is not None and lease is not None:
                        await asyncio.to_thread(gate.quarantine, lease, "timeout_uncertain")
                        quarantined = True
                        raise
                    if exc.code in ("unavailable", "http_503", "http_429") and attempts < self.max_retries:
                        attempts += 1
                        await asyncio.sleep(0.5)
                        continue
                    raise
        finally:
            if gate is not None and lease is not None and not quarantined:
                await asyncio.to_thread(gate.release, lease)
