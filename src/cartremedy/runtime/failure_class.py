"""Classify runtime failures so recovery only happens after compute is proven stopped."""

UNKNOWN_COMPUTE = frozenset({
    "timeout",
    "inference_outcome_unknown",
    "first_token_timeout",
    "generation_idle_timeout",
    "slot_lease_lost",
})
TERMINATED_INFERENCE = frozenset({
    "unavailable",
    "connect_timeout",
    "http_503",
    "http_429",
})
MODEL_OUTPUT = frozenset({
    "incomplete_tool_call",
    "tool_call_parse_error",
    "invalid_response",
    "provider_empty",
})
RESOURCE = frozenset({
    "resource_pressure",
    "inference_slot_timeout",
    "slot_quarantined",
    "circuit_open",
})
IDENTITY = frozenset({
    "model_version_mismatch",
    "context_window_exceeded",
})


def classify_runtime_failure(code: str | None) -> str:
    if not code:
        return "unknown_compute"
    if code in UNKNOWN_COMPUTE:
        return "unknown_compute"
    if code in TERMINATED_INFERENCE:
        return "terminated_inference"
    if code in MODEL_OUTPUT:
        return "model_output"
    if code in RESOURCE:
        return "resource"
    if code in IDENTITY:
        return "identity"
    if code.startswith("http_"):
        return "terminated_inference"
    return "business"


def requires_quarantine(code: str | None) -> bool:
    return classify_runtime_failure(code) == "unknown_compute"
