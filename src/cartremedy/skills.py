"""Role-scoped trusted domain skills with just-in-time selection."""

from dataclasses import dataclass
from pathlib import Path
import re

from .tools import load_skill

DEFAULT_SKILLS_DIR = Path(__file__).resolve().parents[2] / "skills" / "domain"


@dataclass(frozen=True)
class SkillSpec:
    name: str
    role: str
    triggers: tuple[str, ...]
    version: str = "1.0.0"


BUILTIN_SKILLS: tuple[SkillSpec, ...] = (
    SkillSpec("shopping-aftercare", "shopping", ("exchange", "refund", "return", "cancel", "换货", "换成", "退款", "退货", "售后", "取消订单")),
    SkillSpec("shopping-checkout", "shopping", ("checkout", "buy", "purchase", "cart", "结账", "下单", "买", "购物车")),
    SkillSpec("shopping-compare", "shopping", ("compare", "comparison", "versus", "vs", "比较", "对比")),
    SkillSpec("merchant-inventory", "merchant", ("shortage", "incident", "restock", "out_of_stock", "短缺", "异常", "补货", "缺货")),
    SkillSpec("merchant-catalog", "merchant", ("promotion", "discount", "price", "campaign", "listing", "description", "促销", "定价", "调价", "营销", "描述")),
)


class SkillRegistry:
    def __init__(self, root: Path = DEFAULT_SKILLS_DIR, specs: tuple[SkillSpec, ...] = BUILTIN_SKILLS):
        self.root = Path(root)
        self.specs = specs

    def allowed_for(self, role: str) -> set[str]:
        return {spec.name for spec in self.specs if spec.role == role}

    def select(self, role: str, query: str, *, extra_candidates: list[dict] | None = None) -> dict | None:
        """Select at most one matching trusted skill (approved dynamic candidates take precedence on tie)."""
        lowered = query.casefold()
        best_score = 0
        chosen: dict | None = None

        for cand in (extra_candidates or ()):
            hits = sum(1 for kw in cand.get("triggers", []) if kw.casefold() in lowered)
            if hits > best_score:
                best_score = hits
                chosen = {
                    "name": cand["name"],
                    "version": f"candidate-v{cand['version']}",
                    "role": role,
                    "source": "verified_candidate",
                    "content": cand["content"],
                }

        allowed = self.allowed_for(role)
        from .intent import classify_effect_level

        effect = classify_effect_level(query)
        write_skills = {"shopping-aftercare", "shopping-checkout"}
        for spec in self.specs:
            if spec.role != role:
                continue
            if spec.name in write_skills and effect != "write":
                continue
            hits = sum(1 for kw in spec.triggers if kw in lowered)
            if hits > best_score and (self.root / f"{spec.name}.md").is_file():
                best_score = hits
                content = load_skill(self.root, spec.name, allowed)
                chosen = {
                    "name": spec.name,
                    "version": spec.version,
                    "role": spec.role,
                    "source": "builtin",
                    "content": content,
                }
        return chosen
