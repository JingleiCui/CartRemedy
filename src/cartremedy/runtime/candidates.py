"""Deterministic role-filtered candidates from public tool metadata."""

import re

_ALIASES = {
    "buy": "catalog product checkout cart price",
    "purchase": "catalog product checkout cart price",
    "refund": "return exchange aftercare order policy payment",
    "return": "return exchange aftercare order policy payment",
    "exchange": "return exchange aftercare order policy product",
    "delayed": "order fulfillment incident",
    "recommend": "product catalog preferences",
    "stock": "inventory listing product restock",
    "restock": "inventory listing product restock",
    "sales": "analysis metrics listing campaigns",
    "discount": "price pricing promotion campaign",
}


def words(value):
    return set(re.findall(r"[a-z0-9]+", value.casefold()))


def candidates(names_and_descriptions, query, *, max_tools=8):
    query_words = words(query)
    expanded = query_words | set().union(*(words(_ALIASES.get(term, "")) for term in query_words))
    scores = []
    has_match = False
    for name, description in names_and_descriptions:
        terms = words(name)
        score = 4 * len(expanded & terms) + len(expanded & words(description))
        has_match |= score > 0
        if terms & {"get", "find", "list", "search"}:
            score += 1
        if score > 0:
            scores.append((-score, name))
    if not has_match:
        return {name for name, _ in names_and_descriptions}
    return {name for _, name in sorted(scores)[:max_tools]}
