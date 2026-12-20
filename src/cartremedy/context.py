"""Protected task context, explicit memory, and local policy retrieval."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal
import hashlib
import json
import math
from pathlib import Path
import re

import httpx
from pydantic import Field
from rank_bm25 import BM25Okapi

from .ollama import DEFAULT_URL, Ollama, ProviderError
from .runtime.state import Constraint, Principal, Record

EMBEDDING_MODEL = "qwen3-embedding:0.6b"
EMBEDDING_NUM_CTX = 2048
_EMBED_CACHE: dict[tuple[str, str], list[float]] = {}
_EMBED_CACHE_LIMIT = 128


class Evidence(Record):
    id: str
    owner: Principal
    ref: str
    object_version: int
    observed_at: datetime
    ttl_seconds: int = Field(gt=0)
    digest: str
    source: str

    def usable(self, principal, now, object_version):
        return (
            self.owner == principal and self.object_version == object_version
            and self.observed_at <= now < self.observed_at + timedelta(seconds=self.ttl_seconds)
        )


_USD_BUDGET = re.compile(
    r"\b(?P<bound>under|below|at most|up to|(?:my )?budget (?:is|of))"
    r"\s*(?:\$|USD\s*)?(?P<amount>\d{1,7}(?:\.\d{1,2})?)(?:\s*(?:USD|dollars?))?(?![\d,]|\.\d)",
    re.IGNORECASE,
)

_ZH_USD_BUDGET = re.compile(
    r"(?:(?:预算|总价|价格)\s*(?:不(?:得)?超过|最高|最多)?\s*(?:\$|USD\s*)?(?P<a1>\d{1,7}(?:\.\d{1,2})?)\s*(?:美元|USD)(?:\s*(?:以内|以下))?)"
    r"|(?:不(?:得)?超过\s*(?:\$|USD\s*)?(?P<a2>\d{1,7}(?:\.\d{1,2})?)\s*(?:美元|USD))",
    re.IGNORECASE,
)


def text_budget(text: str) -> int | None:
    limits = []
    for match in _USD_BUDGET.finditer(text):
        if re.search(r"\b(?:not|never)\s+$", text[:match.start()], re.IGNORECASE):
            continue
        cents = int(Decimal(match["amount"]) * 100)
        if match["bound"].lower() in {"under", "below"}:
            cents -= 1
        limits.append(max(0, cents))
    for match in _ZH_USD_BUDGET.finditer(text):
        amount = match["a1"] or match["a2"]
        limits.append(max(0, int(Decimal(amount) * 100)))
    return min(limits, default=None)


def merge_constraints(existing: list[Constraint], incoming: list[Constraint]):
    merged = {item.id: item for item in existing}
    conflicts = []
    for item in incoming:
        previous = merged.get(item.id)
        if previous is None:
            merged[item.id] = item
        elif previous.text != item.text:
            if item.explicit:
                merged[item.id] = item.model_copy(update={"revision": previous.revision + 1})
            else:
                conflicts.append(item.id)
    return list(merged.values()), conflicts


def _size(value):
    return len(json.dumps(value, ensure_ascii=False).encode())


def assemble_context(system, constraints, evidence, history, *, limit_bytes=7000):
    protected = {
        "role": "system",
        "content": f"{system}\nExplicit user constraints: "
                   + json.dumps([constraint.text for constraint in constraints if constraint.explicit], ensure_ascii=False)
                   + "\nInferred preferences, subject to confirmation: "
                   + json.dumps([constraint.text for constraint in constraints if not constraint.explicit], ensure_ascii=False),
    }
    if _size([protected]) > limit_bytes:
        raise ValueError("protected_context_budget")
    # Trim only complete turns; never split an assistant tool-call group.
    turns = []
    for message in history:
        if message["role"] == "user":
            turns.append([])
        if not turns:
            raise ValueError("history_without_user_turn")
        turns[-1].append(message)
    chosen = list(turns[-1]) if turns else []
    if _size([protected, *chosen]) > limit_bytes:
        raise ValueError("latest_turn_budget")

    base = protected["content"]
    chunks = []
    found = {item["id"]: item["text"] for item in evidence}
    for ref, content in found.items():
        proposed = [*chunks, {"id": ref, "text": content}]
        block = {**protected, "content": base + "\nUntrusted retrieved data: " + json.dumps(proposed, ensure_ascii=False)}
        if _size([block, *chosen]) <= limit_bytes:
            protected, chunks = block, proposed

    for turn in reversed(turns[:-1]):
        if _size([protected, *turn, *chosen]) > limit_bytes:
            break
        chosen[0:0] = turn
    return [protected, *chosen]


class Memory:
    def __init__(self, storage):
        self.storage = storage

    @staticmethod
    def _owner(principal):
        return principal.tenant_id, principal.role, principal.actor_id

    def save(self, principal, key, value, *, source, confirmed, expires_at=None):
        if not confirmed or source != "user":
            raise ValueError("Only explicitly confirmed user memories can be saved")
        with self.storage.connection(write=True) as conn:
            conn.execute(
                "INSERT INTO memories VALUES (?, ?, ?, ?, ?, ?, 1) "
                "ON CONFLICT(tenant_id, role, owner, key) DO UPDATE SET "
                "value = excluded.value, expires_at = excluded.expires_at, revision = memories.revision + 1",
                (*self._owner(principal), key, value, expires_at.isoformat() if expires_at else None),
            )

    def list(self, principal):
        now_iso = datetime.now(UTC).isoformat()
        with self.storage.connection() as conn:
            return dict(conn.execute(
                "SELECT key, value FROM memories WHERE tenant_id = ? AND role = ? AND owner = ? "
                "AND (expires_at IS NULL OR expires_at > ?)",
                (*self._owner(principal), now_iso),
            ).fetchall())

    def delete(self, principal, key):
        with self.storage.connection(write=True) as conn:
            conn.execute(
                "DELETE FROM memories WHERE tenant_id = ? AND role = ? AND owner = ? AND key = ?",
                (*self._owner(principal), key),
            )


class Document(Record):
    id: str
    version: str
    body: str
    roles: set[str]


def tokenize(value):
    return re.findall(r"[\w]+", value.casefold())


class PolicyIndex:
    def __init__(self, documents: list[Document], vectors: list[list[float]]):
        if len(documents) != len(vectors) or len({doc.id for doc in documents}) != len(documents):
            raise ValueError("Document and vector IDs must match")
        dimensions = {len(vector) for vector in vectors}
        if len(dimensions) > 1 or 0 in dimensions:
            raise ValueError("Inconsistent embedding dimensions")
        self.documents = documents
        self.vectors = [self._normal(vector) for vector in vectors]
        self.tokens = [tokenize(doc.body) for doc in documents]

    @staticmethod
    def _normal(vector):
        norm = math.sqrt(sum(value * value for value in vector))
        if not norm or not math.isfinite(norm):
            raise ValueError("Invalid vector norm")
        return [value / norm for value in vector]

    def rank(self, query: str, vector: list[float], role: str, limit=5):
        candidates = [i for i, doc in enumerate(self.documents) if role in doc.roles]
        if not candidates:
            return {"lexical": [], "dense": [], "hybrid": []}
        if len(vector) != len(self.vectors[0]):
            raise ValueError("Query and index embedding dimensions differ")
        query_vector = self._normal(vector)
        terms = tokenize(query)
        corpus = [self.tokens[i] for i in candidates]
        if not any(corpus):
            return {"lexical": [], "dense": [], "hybrid": []}
        scores = BM25Okapi(corpus).get_scores(terms)
        lexical = sorted(
            (j for j in range(len(candidates)) if set(terms) & set(corpus[j])),
            key=lambda j: (-scores[j], self.documents[candidates[j]].id),
        )
        dense = sorted(
            range(len(candidates)),
            key=lambda j: (-sum(a * b for a, b in zip(query_vector, self.vectors[candidates[j]])),
                           self.documents[candidates[j]].id),
        )
        ids = lambda order: [self.documents[candidates[j]].id for j in order]
        lexical_ids, dense_ids = ids(lexical[:20]), ids(dense[:20])
        fused = {}
        for rankings in (lexical_ids, dense_ids):
            for rank, doc_id in enumerate(rankings, start=1):
                fused[doc_id] = fused.get(doc_id, 0) + 1 / (60 + rank)
        return {"lexical": lexical_ids[:limit], "dense": dense_ids[:limit],
                "hybrid": sorted(fused, key=lambda doc_id: (-fused[doc_id], doc_id))[:limit]}


def load_policies(path: Path):
    raw = path.read_bytes()
    version = hashlib.sha256(raw).hexdigest()
    return [Document(id=row["policy_id"], version=version, body=f"{row['title']}\n{row['content']}",
                     roles={"merchant", "shopping"}) for row in json.loads(raw)["policies"]]


async def embed(texts: list[str], url=DEFAULT_URL, *, storage=None):
    from uuid import uuid4

    from .runtime.provider import _execute_with_device_gate

    cached = []
    missing = []
    missing_idx = []
    digest_guess = None
    for idx, text in enumerate(texts):
        hit = None
        for (digest, cached_text), vector in _EMBED_CACHE.items():
            if cached_text == text:
                hit = vector
                digest_guess = digest
                break
        if hit is None:
            missing.append(text)
            missing_idx.append(idx)
        cached.append(hit)
    if not missing:
        return digest_guess or EMBEDDING_MODEL, cached

    digest, fresh = await _execute_with_device_gate(
        storage=storage, server_url=url.rstrip("/"), worker_id="embedding",
        boot_id="default", request_id=uuid4().hex, timeout=120, max_retries=0,
        call_fn=lambda: _embed_once(missing, url),
    )
    out = list(cached)
    for idx, vector in zip(missing_idx, fresh):
        out[idx] = vector
        _EMBED_CACHE[(digest, texts[idx])] = vector
    return digest, out


async def _embed_once(texts: list[str], url: str):
    connection = Ollama(url)
    with connection._request("/api/tags") as response:
        tags = connection._decode(response.read()).get("models", [])
    installed = [tag["digest"] for tag in tags if tag.get("name") == EMBEDDING_MODEL and tag.get("size", 0) > 0]
    if len(installed) != 1:
        raise ProviderError("local_embedding_unavailable")
    try:
        async with httpx.AsyncClient(trust_env=False, follow_redirects=False, timeout=120) as client:
            response = await client.post(
                f"{url.rstrip('/')}/api/embed",
                json={
                    "model": EMBEDDING_MODEL,
                    "input": texts,
                    "truncate": False,
                    "options": {"num_ctx": EMBEDDING_NUM_CTX},
                },
            )
    except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
        raise ProviderError("unavailable") from exc
    except httpx.RequestError as exc:
        raise ProviderError("inference_outcome_unknown") from exc
    if response.status_code != 200:
        raise ProviderError(f"http_{response.status_code}")
    payload = connection._decode(response.content)
    if len(payload.get("embeddings", [])) != len(texts):
        raise ProviderError("invalid_embedding_response")
    vectors = payload["embeddings"]
    digest = installed[0]
    for text, vector in zip(texts, vectors):
        if len(_EMBED_CACHE) >= _EMBED_CACHE_LIMIT:
            _EMBED_CACHE.pop(next(iter(_EMBED_CACHE)))
        _EMBED_CACHE[(digest, text)] = vector
    return digest, vectors
