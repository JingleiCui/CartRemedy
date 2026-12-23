"""Server-owned trusted ModelProfile registry, canonical digests, and live digest verification."""

import hashlib
import json
from typing import Literal

from pydantic import Field, model_validator

from cartremedy.ollama import DEFAULT_URL, Ollama, ProviderError
from .state import Record


class ModelCapabilities(Record):
    native_tool_calls: bool = True
    vision: bool = False
    probe_digest: str | None = None


class ModelProfile(Record):
    profile_id: str = Field(min_length=1, max_length=64)
    version: str = Field(default="1", min_length=1, max_length=32)
    provider: Literal["ollama", "mlx_openai"] = "ollama"
    server_key: str = DEFAULT_URL
    model_tag: str = Field(min_length=1, max_length=128)
    expected_digest: str | None = None
    context_window: int = Field(ge=1024, le=32768)
    max_output_per_request: int = Field(default=2048, ge=128, le=12288)
    request_timeout_s: float = Field(default=120.0, gt=0.0, le=600.0)
    queue_timeout_s: float = Field(default=30.0, gt=0.0, le=120.0)
    connect_timeout_s: float = Field(default=10.0, gt=0.0, le=60.0)
    first_token_timeout_s: float = Field(default=120.0, gt=0.0, le=600.0)
    generation_idle_timeout_s: float = Field(default=30.0, gt=0.0, le=300.0)
    cancel_confirm_timeout_s: float = Field(default=15.0, gt=0.0, le=120.0)
    temperature: float = Field(default=0.0, ge=0.0, le=2.0)
    think_policy: Literal["retry_only", "never", "always"] = "retry_only"
    capabilities: ModelCapabilities = Field(default_factory=ModelCapabilities)
    ollama_version: str | None = None
    quantization: str | None = None
    tool_protocol_revision: str = "ollama-native-v1"
    kv_cache_type: Literal["f16", "q8_0", "q4_0"] | None = None
    flash_attention: bool | None = None

    @model_validator(mode="after")
    def _validate_loopback(self):
        # Enforces strict numeric HTTP loopback via Ollama endpoint validator
        Ollama(self.server_key, model=self.model_tag)
        return self

    @property
    def profile_digest(self) -> str:
        payload = self.model_dump(mode="json")
        # Keep historical profile digests identical when optional runtime KV fields are unset.
        if payload.get("kv_cache_type") is None:
            payload.pop("kv_cache_type", None)
        if payload.get("flash_attention") is None:
            payload.pop("flash_attention", None)
        canonical = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
        return hashlib.sha256(canonical.encode()).hexdigest()

    def snapshot(self) -> dict:
        return self.model_dump(mode="json") | {"profile_digest": self.profile_digest}


def verify_live_profile_digest(profile: ModelProfile, live_metadata: dict) -> None:
    """Reject execution if live Ollama model tag or digest drifted from pinned ModelProfile."""
    if not isinstance(live_metadata, dict):
        raise ProviderError("model_version_mismatch")
    if live_metadata.get("model") != profile.model_tag:
        raise ProviderError("model_version_mismatch")
    if profile.expected_digest and live_metadata.get("digest") != profile.expected_digest:
        raise ProviderError("model_version_mismatch")
    if profile.ollama_version and live_metadata.get("version") != profile.ollama_version:
        raise ProviderError("model_version_mismatch")
    if profile.quantization and (live_metadata.get("details") or {}).get("quantization_level") != profile.quantization:
        raise ProviderError("model_version_mismatch")


class ModelProfileRegistry:
    """Server-only registry of approved local loopback model profiles (clients cannot inject URLs or arbitrary tags)."""

    def __init__(self, profiles: list[ModelProfile] | None = None):
        self._profiles: dict[str, ModelProfile] = {}
        for prof in profiles or []:
            self.register(prof)

    def register(self, profile: ModelProfile) -> None:
        self._profiles[profile.profile_id] = profile

    def resolve(self, profile_id: str) -> ModelProfile:
        prof = self._profiles.get(profile_id)
        if prof is None:
            raise ValueError(f"unknown_model_profile:{profile_id}")
        return prof

    def list_ids(self) -> list[str]:
        return sorted(self._profiles.keys())


DEFAULT_PRODUCT_PROFILE_ID = "qwen3.5-9b-8k-5852-kvq8"

DEFAULT_MODEL_PROFILES = ModelProfileRegistry([
    ModelProfile(
        profile_id="qwen3.5-9b-8k",
        model_tag="qwen3.5:9b",
        expected_digest="56671c2ab9385f9cfcb404638e32cd62d88e3501d44822208363c010179a3c90",
        ollama_version="0.40.4",
        quantization="Q4_K_M",
        context_window=8192,
        capabilities=ModelCapabilities(native_tool_calls=True, vision=True),
    ),
    ModelProfile(
        profile_id="qwen3.5-9b-16k",
        model_tag="qwen3.5:9b",
        expected_digest="56671c2ab9385f9cfcb404638e32cd62d88e3501d44822208363c010179a3c90",
        ollama_version="0.40.4",
        quantization="Q4_K_M",
        context_window=16384,
        capabilities=ModelCapabilities(native_tool_calls=True, vision=True),
    ),
    # Isolated 8K test candidate for the currently installed local digest.
    # Historical 56671c2a locks stay on qwen3.5-9b-8k/16k; this ID is not the default.
    ModelProfile(
        profile_id="qwen3.5-9b-8k-5852",
        model_tag="qwen3.5:9b",
        expected_digest="5852b52876b93f88a1d3b8f6a9888e3f6f904a38dff024a18f28831f6cbc1048",
        ollama_version="0.40.4",
        quantization="Q4_K_M",
        context_window=8192,
        think_policy="retry_only",
        tool_protocol_revision="ollama-native-v1",
        capabilities=ModelCapabilities(native_tool_calls=True, vision=True),
    ),
    # Isolated P0 lower-memory 8K candidate: same 5852 weights, effective KV-cache q8_0 + Flash Attention.
    # Never replaces default or existing 5852 profile.
    ModelProfile(
        profile_id="qwen3.5-9b-8k-5852-kvq8",
        model_tag="qwen3.5:9b",
        expected_digest="5852b52876b93f88a1d3b8f6a9888e3f6f904a38dff024a18f28831f6cbc1048",
        ollama_version="0.40.4",
        quantization="Q4_K_M",
        context_window=8192,
        think_policy="retry_only",
        tool_protocol_revision="ollama-native-v1",
        kv_cache_type="q8_0",
        flash_attention=True,
        capabilities=ModelCapabilities(native_tool_calls=True, vision=True),
    ),
    ModelProfile(
        profile_id="qwen3.8-27b-8k",
        model_tag="qwen3.8:27b",
        context_window=8192,
        capabilities=ModelCapabilities(native_tool_calls=True, vision=False),
    ),
    ModelProfile(
        profile_id="qwen3.8-27b-16k",
        model_tag="qwen3.8:27b",
        context_window=16384,
        capabilities=ModelCapabilities(native_tool_calls=True, vision=False),
    ),
    ModelProfile(
        profile_id="qwen3.8-27b-mlx-8k",
        provider="mlx_openai",
        server_key="http://127.0.0.1:11436",
        model_tag="mlx-community/Qwen3.8-27B-4bit",
        expected_digest="07a3cb1eb266984ec45b625a4496a591cb6d20aae817ec187812bfea584cc655",
        context_window=8192,
        quantization="mlx-4bit",
        tool_protocol_revision="openai-chat-v1",
        request_timeout_s=600.0,
        first_token_timeout_s=180.0,
        generation_idle_timeout_s=45.0,
        capabilities=ModelCapabilities(native_tool_calls=True, vision=False),
    ),
    ModelProfile(
        profile_id="qwen3.8-27b-mlx-12k",
        provider="mlx_openai",
        server_key="http://127.0.0.1:11436",
        model_tag="mlx-community/Qwen3.8-27B-4bit",
        expected_digest="07a3cb1eb266984ec45b625a4496a591cb6d20aae817ec187812bfea584cc655",
        context_window=12288,
        quantization="mlx-4bit",
        tool_protocol_revision="openai-chat-v1",
        request_timeout_s=600.0,
        first_token_timeout_s=180.0,
        generation_idle_timeout_s=45.0,
        capabilities=ModelCapabilities(native_tool_calls=True, vision=False),
    ),
    ModelProfile(
        profile_id="qwen3.8-27b-mlx-16k",
        provider="mlx_openai",
        server_key="http://127.0.0.1:11436",
        model_tag="mlx-community/Qwen3.8-27B-4bit",
        expected_digest="07a3cb1eb266984ec45b625a4496a591cb6d20aae817ec187812bfea584cc655",
        context_window=16384,
        quantization="mlx-4bit",
        tool_protocol_revision="openai-chat-v1",
        request_timeout_s=600.0,
        first_token_timeout_s=180.0,
        generation_idle_timeout_s=45.0,
        capabilities=ModelCapabilities(native_tool_calls=True, vision=False),
    ),
])
