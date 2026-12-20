"""Per-request output budgets derived from Intent complexity. Thinking stays unverified until a live protocol probe."""

from cartremedy.intent import detect_complexity
from .state import Constraint, Goal

DIRECT_MAX_OUTPUT = 512
STANDARD_MAX_OUTPUT = 1024
COMPLEX_MAX_OUTPUT = 2048
EXTENDED_MAX_OUTPUT = 2048


def classify_inference_mode(text: str, role: str, goals: list[Goal], constraints: list[Constraint], *, structured: bool = False) -> str:
    complexity = detect_complexity(text, role, goals, constraints)
    if structured or complexity == "complex" or len(goals) >= 2:
        return "complex"
    if len(text) <= 80 and not constraints:
        return "direct"
    return "standard"


def request_output_budget(mode: str, *, remaining: int, profile_max: int = 2048) -> int:
    caps = {
        "direct": DIRECT_MAX_OUTPUT,
        "standard": STANDARD_MAX_OUTPUT,
        "complex": COMPLEX_MAX_OUTPUT,
        "extended": EXTENDED_MAX_OUTPUT,
    }
    cap = min(caps.get(mode, STANDARD_MAX_OUTPUT), profile_max, remaining)
    return max(1, cap)
