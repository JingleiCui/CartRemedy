"""E6 development comparison on predeclared Retail policy queries."""

import asyncio
import json
from pathlib import Path

from network_guard import restrict_network

restrict_network(11434)

from cartremedy.context import PolicyIndex, embed, load_policies

QUERIES = [
    ("What is the return window for opened electronics?", "returns"),
    ("When will express delivery arrive?", "shipping"),
    ("Does ACME guarantee a competitor price match?", "price-match"),
    ("Does the protection plan cover accidental damage?", "warranty"),
]


async def main():
    policies = load_policies(Path(".cache/upstream/commerce/examples/retail/data/policies.json"))
    texts = [doc.body for doc in policies] + [question for question, _ in QUERIES]
    model_digest, vectors = await embed(texts)
    index = PolicyIndex(policies, vectors[:len(policies)])
    print(json.dumps({"model_digest": model_digest, "policy_version": policies[0].version,
                      "documents": len(policies), "top_k": 5}))
    reciprocals = {"lexical": [], "dense": [], "hybrid": []}
    for (query, gold), vector in zip(QUERIES, vectors[len(policies):]):
        rankings = index.rank(query, vector, "shopping")
        print(json.dumps({"query": query, "gold": gold, "rankings": rankings}))
        for kind, ids in rankings.items():
            reciprocals[kind].append(1 / (ids.index(gold) + 1) if gold in ids else 0)
    print(json.dumps({kind: {"recall_at_5": sum(v > 0 for v in ranks) / len(ranks),
                             "mrr_at_5": sum(ranks) / len(ranks)} for kind, ranks in reciprocals.items()}))


if __name__ == "__main__":
    asyncio.run(main())
