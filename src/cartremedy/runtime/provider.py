"""Provider-independent request/response records and the Ollama adapter."""

import hashlib
import json
from typing import Awaitable, Callable, Protocol, TypeVar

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
    timing: dict[str, JsonValue] | None = None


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
        from .daemon_identity import verify_ollama_runtime_evidence
        from .model_profile import verify_live_profile_digest

        meta = self.endpoint.metadata(self.profile.model_tag)
        verify_live_profile_digest(self.profile, meta)
        if self.profile.kv_cache_type is not None or self.profile.flash_attention is not None:
            attestation = verify_ollama_runtime_evidence(
                self.url,
                required_kv_cache_type=self.profile.kv_cache_type,
                required_flash_attention=self.profile.flash_attention,
            )
            meta = {**meta, "runtime_attestation": attestation}
        return meta

    async def _post_once(self, payload: dict, request: ModelRequest) -> ModelResponse:
        try:
            async with httpx.AsyncClient(trust_env=False, follow_redirects=False, timeout=self.timeout) as client:
                response = await client.post(f"{self.url}/api/chat", json=payload)
        except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
            raise ProviderError("unavailable") from exc
        except httpx.TimeoutException as exc:
            raise ProviderError("timeout") from exc
        except httpx.RequestError as exc:
            raise ProviderError("inference_outcome_unknown") from exc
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
        if self.profile is not None and num_ctx > self.context_window:
            raise ProviderError("context_window_exceeded")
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

        async def complete_pinned():
            if self.profile is not None and self.profile.expected_digest:
                await asyncio.to_thread(self.verify_pinned_digest)
            return await self._post_once(payload, request)

        return await _execute_with_device_gate(
            storage=self.storage,
            server_url=self.url,
            worker_id=self.worker_id,
            boot_id=self.boot_id,
            request_id=request.request_id,
            timeout=self.timeout,
            max_retries=self.max_retries,
            call_fn=complete_pinned,
            queue_timeout_s=(self.profile.queue_timeout_s if self.profile is not None else 30.0),
        )


_InferenceResult = TypeVar("_InferenceResult")


async def _execute_with_device_gate(
    *,
    storage,
    server_url: str,
    worker_id: str,
    boot_id: str,
    request_id: str,
    timeout: float,
    max_retries: int,
    call_fn: Callable[[], Awaitable[_InferenceResult]],
    queue_timeout_s: float = 30.0,
) -> _InferenceResult:
    """T25-B.3: Shared physical device slot + heartbeat + cancellation/timeout quarantine + circuit breaker for BOTH Ollama and MLX."""
    import asyncio
    import os

    track_daemon = boot_id == "default"
    gate = None
    breaker = None
    lease = None
    if storage is not None and getattr(storage, "dialect", "sqlite") == "postgresql":
        from cartremedy.runtime_control import (
            DEFAULT_DEVICE_SLOT_KEY,
            CircuitOpenError,
            InferenceGate,
            OverloadedError,
            ProviderCircuitBreaker,
            SlotQuarantinedError,
        )
        device_key = os.environ.get("CARTREMEDY_DEVICE_SLOT_KEY", DEFAULT_DEVICE_SLOT_KEY)
        if boot_id == "default":
            from .daemon_identity import daemon_boot_id

            boot_id = await asyncio.to_thread(daemon_boot_id, server_url)
        breaker = ProviderCircuitBreaker(storage, server_key=server_url)
        gate = InferenceGate(storage, server_key=device_key, boot_id=boot_id)
        try:
            breaker.before_call(worker_id)
        except CircuitOpenError as exc:
            raise ProviderError("circuit_open") from exc
        try:
            lease = await gate.acquire(
                f"{worker_id}:{request_id}",
                wait_timeout_s=min(float(queue_timeout_s), float(timeout)),
            )
        except SlotQuarantinedError as exc:
            raise ProviderError("slot_quarantined") from exc
        except OverloadedError as exc:
            raise ProviderError("inference_slot_timeout") from exc

    from .residency import admit_embedding, admit_generation, management_enabled, release_embedding

    stop_hb = asyncio.Event()
    lease_lost = False
    hb_task = None
    if gate is not None and lease is not None:
        async def _hb():
            nonlocal lease_lost
            while not stop_hb.is_set():
                await asyncio.sleep(5.0)
                if not stop_hb.is_set():
                    try:
                        ok = await asyncio.to_thread(gate.heartbeat, lease)
                    except Exception:
                        ok = False
                    if not ok:
                        lease_lost = True
                        return
        hb_task = asyncio.create_task(_hb())

    quarantined = False
    in_flight = False
    embedding_needs_cleanup = False

    async def _cleanup_embedding():
        nonlocal embedding_needs_cleanup, quarantined
        if not embedding_needs_cleanup:
            return
        try:
            await asyncio.to_thread(release_embedding)
            embedding_needs_cleanup = False
        except ProviderError:
            if gate is not None and lease is not None and not quarantined:
                await asyncio.to_thread(gate.quarantine, lease, "cleanup:residency_unload_failed")
                quarantined = True
            raise

    try:
        if management_enabled():
            target = "mlx" if ":11436" in server_url else "ollama"
            try:
                if worker_id == "embedding":
                    await asyncio.to_thread(admit_embedding)
                    embedding_needs_cleanup = True
                else:
                    await asyncio.to_thread(admit_generation, target=target)
            except ProviderError as exc:
                if exc.code in {"residency_unknown", "residency_unload_failed"} and gate is not None and lease is not None:
                    await asyncio.to_thread(gate.quarantine, lease, f"admission:{exc.code}")
                    quarantined = True
                raise
        attempts = 0
        while True:
            in_flight = True
            try:
                res = await call_fn()
                in_flight = False
                if management_enabled() and worker_id == "embedding":
                    await _cleanup_embedding()
                if gate is not None and lease is not None:
                    stop_hb.set()
                    try:
                        daemon_unchanged = not track_daemon or await asyncio.to_thread(daemon_boot_id, server_url) == boot_id
                        accepted = daemon_unchanged and not lease_lost and await asyncio.to_thread(gate.release, lease)
                    except Exception:
                        accepted = False
                    if not accepted:
                        quarantined = True
                        await asyncio.to_thread(gate.quarantine, lease, "heartbeat_lost_uncertain")
                        raise ProviderError("slot_lease_lost")
                    lease = None
                if breaker is not None:
                    await asyncio.to_thread(breaker.record_success, worker_id)
                return res
            except ProviderError as exc:
                in_flight = False
                if management_enabled() and worker_id == "embedding" and embedding_needs_cleanup:
                    try:
                        await _cleanup_embedding()
                    except ProviderError:
                        raise
                if breaker is not None:
                    await asyncio.to_thread(breaker.record_failure, worker_id, exc.code)
                from .failure_class import classify_runtime_failure, requires_quarantine

                if requires_quarantine(exc.code) and gate is not None and lease is not None:
                    reason = f"{classify_runtime_failure(exc.code)}:{exc.code}"
                    await asyncio.to_thread(gate.quarantine, lease, reason)
                    quarantined = True
                    raise
                if exc.code in ("unavailable", "http_503", "http_429") and attempts < max_retries:
                    attempts += 1
                    await asyncio.sleep(0.5)
                    if management_enabled():
                        target = "mlx" if ":11436" in server_url else "ollama"
                        try:
                            if worker_id == "embedding":
                                await asyncio.to_thread(admit_embedding)
                                embedding_needs_cleanup = True
                            else:
                                await asyncio.to_thread(admit_generation, target=target)
                        except ProviderError as admit_exc:
                            if admit_exc.code in {"residency_unknown", "residency_unload_failed"} and gate is not None and lease is not None:
                                await asyncio.to_thread(gate.quarantine, lease, f"admission:{admit_exc.code}")
                                quarantined = True
                            raise
                    continue
                raise
    except asyncio.CancelledError:
        if in_flight and gate is not None and lease is not None:
            gate.quarantine(lease, "cancelled_in_flight_uncertain")
            quarantined = True
        raise
    finally:
        stop_hb.set()
        if hb_task is not None:
            hb_task.cancel()
            try:
                await hb_task
            except asyncio.CancelledError:
                pass
        if embedding_needs_cleanup and not in_flight:
            try:
                await asyncio.to_thread(release_embedding)
                embedding_needs_cleanup = False
            except Exception:
                if gate is not None and lease is not None and not quarantined:
                    await asyncio.to_thread(gate.quarantine, lease, "cleanup:uncertain")
                    quarantined = True
        if gate is not None and lease is not None and not quarantined:
            await asyncio.to_thread(gate.release, lease)


def build_provider(profile=None, *, storage=None, worker_id: str = "api", boot_id: str = "default"):
    """T05.3: Single server-owned provider factory for CLI, API, Worker, and Lab."""
    if profile is None:
        return OllamaProvider(storage=storage, worker_id=worker_id, boot_id=boot_id)
    if profile.provider == "mlx_openai":
        return MlxOpenAIProvider(profile=profile, storage=storage, worker_id=worker_id, boot_id=boot_id)
    return OllamaProvider(profile=profile, storage=storage, worker_id=worker_id, boot_id=boot_id)
def _serialize_openai_messages(messages: list[dict]) -> list[dict]:
    """Ensure OpenAI-compatible wire format: assistant tool_calls carry JSON-encoded arguments and tool messages preserve tool_call_id."""
    out = []
    for msg in messages:
        role = msg.get("role")
        if role == "assistant" and msg.get("tool_calls"):
            formatted_calls = []
            for idx, tc in enumerate(msg["tool_calls"]):
                fn = tc.get("function") or {}
                args = fn.get("arguments", {})
                arg_str = args if isinstance(args, str) else json.dumps(args, ensure_ascii=False, sort_keys=True)
                formatted_calls.append({
                    "id": tc.get("id") or f"call_{idx}",
                    "type": "function",
                    "function": {"name": fn.get("name", ""), "arguments": arg_str},
                })
            out.append({"role": "assistant", "content": msg.get("content") or "", "tool_calls": formatted_calls})
        elif role == "tool":
            item = {"role": "tool", "content": str(msg.get("content", ""))}
            if msg.get("tool_call_id"):
                item["tool_call_id"] = str(msg["tool_call_id"])
            if msg.get("name"):
                item["name"] = str(msg["name"])
            out.append(item)
        else:
            out.append({"role": role, "content": msg.get("content", "")})
    return out


class MlxOpenAIProvider:
    """Local loopback OpenAI-compatible provider for Apple Silicon MLX (mlx_lm.server), sharing PG physical device InferenceGate and CircuitBreaker."""

    def __init__(self, *, profile, storage=None, worker_id="api", boot_id="default", max_retries=1):
        self.profile = profile
        self.storage = storage
        self.worker_id = worker_id
        self.boot_id = boot_id
        self.max_retries = max(0, min(int(max_retries), 1))
        self.url = profile.server_key.rstrip("/")
        self.context_window = profile.context_window
        self.timeout = profile.request_timeout_s
        self.queue_timeout_s = profile.queue_timeout_s
        self.connect_timeout_s = profile.connect_timeout_s
        self.first_token_timeout_s = profile.first_token_timeout_s
        self.generation_idle_timeout_s = profile.generation_idle_timeout_s

    def verify_live_identity(self) -> dict:
        """Read the pinned launcher's weight and tokenizer identity."""
        try:
            response = httpx.get(
                f"{self.url}/cartremedy/model", timeout=3.0, trust_env=False, follow_redirects=False,
            )
            response.raise_for_status()
            metadata = response.json()
            valid = (
                self.profile.expected_digest is not None
                and metadata["digest"] == self.profile.expected_digest
                and metadata["context_window"] >= self.context_window
                and metadata["mlx_lm_version"] == "0.32.2"
                and metadata["mlx_version"] == "0.32.5"
                and metadata["model_id"].startswith("/")
            )
        except (httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError) as exc:
            raise ProviderError("model_identity_unavailable") from exc
        if not valid:
            raise ProviderError("model_version_mismatch")
        return metadata | {"provider": "mlx_openai", "model": self.profile.model_tag, "server": self.url}

    def _parse_tool_calls(self, raw_calls: list) -> list[ProposedCall]:
        calls = []
        for tc in raw_calls:
            fn = tc["function"]
            raw_args = fn.get("arguments", "{}")
            if isinstance(raw_args, str):
                if not raw_args.strip():
                    raise ProviderError("incomplete_tool_call")
                try:
                    parsed_args = json.loads(raw_args)
                except json.JSONDecodeError as exc:
                    raise ProviderError("incomplete_tool_call") from exc
            else:
                parsed_args = dict(raw_args)
            if not isinstance(parsed_args, dict) or not fn.get("name"):
                raise ProviderError("incomplete_tool_call")
            calls.append(ProposedCall(name=fn["name"], arguments=parsed_args, provider_id=tc.get("id")))
        return calls

    async def _post_once(self, payload: dict) -> ModelResponse:
        import time

        stream_payload = dict(payload)
        stream_payload["stream"] = True
        timeout = httpx.Timeout(
            connect=self.connect_timeout_s,
            read=self.generation_idle_timeout_s,
            write=self.connect_timeout_s,
            pool=self.connect_timeout_s,
        )
        started = time.monotonic()
        first_token_at = None
        progress_events = 0
        content_parts: list[str] = []
        tool_acc: dict[int, dict] = {}
        finish_reason = None
        usage: dict = {}
        try:
            async with httpx.AsyncClient(trust_env=False, follow_redirects=False, timeout=timeout) as client:
                async with client.stream("POST", f"{self.url}/v1/chat/completions", json=stream_payload) as response:
                    if response.status_code != 200:
                        body = await response.aread()
                        if response.status_code == 400:
                            try:
                                error_code = json.loads(body).get("error")
                            except (ValueError, AttributeError):
                                error_code = None
                            if error_code in ("context_window_exceeded", "model_version_mismatch"):
                                raise ProviderError(error_code)
                        raise ProviderError(f"http_{response.status_code}")
                    async for line in response.aiter_lines():
                        now = time.monotonic()
                        if now - started > self.timeout:
                            raise ProviderError("timeout")
                        if first_token_at is None and (now - started) > self.first_token_timeout_s:
                            raise ProviderError("first_token_timeout")
                        if not line:
                            continue
                        if line.startswith("data: "):
                            data = line[6:]
                        else:
                            continue
                        if data.strip() == "[DONE]":
                            break
                        try:
                            event = json.loads(data)
                        except json.JSONDecodeError as exc:
                            raise ProviderError("invalid_response") from exc
                        choice = (event.get("choices") or [{}])[0]
                        delta = choice.get("delta") or choice.get("message") or {}
                        progressed = False
                        piece = delta.get("content") or ""
                        if piece:
                            content_parts.append(piece)
                            progressed = True
                        for tc in delta.get("tool_calls") or []:
                            idx = int(tc.get("index", 0))
                            slot = tool_acc.setdefault(idx, {"id": None, "name": "", "arguments": ""})
                            if tc.get("id"):
                                slot["id"] = tc.get("id")
                            fn = tc.get("function") or {}
                            if fn.get("name"):
                                slot["name"] = fn["name"]
                            if fn.get("arguments"):
                                slot["arguments"] += fn["arguments"] if isinstance(fn["arguments"], str) else json.dumps(fn["arguments"])
                            progressed = True
                        if choice.get("finish_reason"):
                            finish_reason = choice.get("finish_reason")
                            progressed = True
                        if event.get("usage"):
                            usage = event.get("usage") or usage
                        if progressed:
                            progress_events += 1
                            if first_token_at is None:
                                first_token_at = now
        except ProviderError:
            raise
        except httpx.ConnectTimeout as exc:
            raise ProviderError("connect_timeout") from exc
        except httpx.ConnectError as exc:
            raise ProviderError("unavailable") from exc
        except httpx.ReadTimeout as exc:
            code = "first_token_timeout" if first_token_at is None else "generation_idle_timeout"
            raise ProviderError(code) from exc
        except httpx.TimeoutException as exc:
            raise ProviderError("timeout") from exc
        except httpx.RequestError as exc:
            raise ProviderError("inference_outcome_unknown") from exc
        if finish_reason is None:
            raise ProviderError("incomplete_tool_call" if tool_acc else "invalid_response")
        raw_calls = [
            {"id": slot["id"], "function": {"name": slot["name"], "arguments": slot["arguments"] or "{}"}}
            for _, slot in sorted(tool_acc.items())
        ]
        try:
            calls = self._parse_tool_calls(raw_calls) if raw_calls else []
            result = ModelResponse(
                content="".join(content_parts),
                calls=calls,
                stop_reason=finish_reason,
                input_tokens=usage.get("prompt_tokens"),
                output_tokens=usage.get("completion_tokens"),
                timing={
                    "elapsed_s": round(time.monotonic() - started, 4),
                    "ttft_s": None if first_token_at is None else round(first_token_at - started, 4),
                    "progress_events": progress_events,
                    "stream": True,
                },
            )
        except (KeyError, IndexError, ValueError, TypeError, ValidationError) as exc:
            raise ProviderError("invalid_response") from exc
        if not (result.content or result.calls):
            raise ProviderError("provider_empty")
        return result

    async def complete(self, request: ModelRequest) -> ModelResponse:
        if request.profile_digest and request.profile_digest != self.profile.profile_digest:
            raise ProviderError("model_version_mismatch")
        max_output = min(request.max_output, self.profile.max_output_per_request)
        wire_messages = _serialize_openai_messages(request.messages)
        import asyncio

        ctx_win = min(request.context_window or self.context_window, self.context_window)
        if ctx_win not in (8192, 12288, 16384):
            raise ProviderError("context_window_exceeded")
        identity = await asyncio.to_thread(self.verify_live_identity)
        payload = {
            "model": identity["model_id"],
            "cartremedy_context_window": ctx_win,
            "messages": wire_messages,
            "max_tokens": max_output,
            "temperature": self.profile.temperature,
        }
        if request.tools:
            payload["tools"] = request.tools
        return await _execute_with_device_gate(
            storage=self.storage,
            server_url=self.url,
            worker_id=self.worker_id,
            boot_id=self.boot_id,
            request_id=request.request_id,
            timeout=self.timeout,
            max_retries=self.max_retries,
            call_fn=lambda: self._post_once(payload),
            queue_timeout_s=self.queue_timeout_s,
        )
