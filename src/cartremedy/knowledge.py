"""Versioned, access-controlled domain knowledge base with hybrid BM25 + dense RRF retrieval."""

from datetime import UTC, datetime
import hashlib
from io import BytesIO
import json
import math
import re
from typing import Awaitable, Callable

from rank_bm25 import BM25Okapi

from functools import partial

from .context import embed as default_embed
from .governance import Rejected
from .runtime.state import Principal

EmbedFn = Callable[[list[str]], Awaitable[tuple[str, list[list[float]]]]]


def tokenize_kb(text: str) -> list[str]:
    return re.findall(r"[a-z0-9]+|[\u4e00-\u9fff]", text.casefold())


def _normalize(vector: list[float]) -> list[float]:
    norm = math.sqrt(sum(v * v for v in vector))
    if not norm or not math.isfinite(norm):
        raise ValueError("Invalid embedding vector norm")
    return [v / norm for v in vector]


def _split_text(text: str, max_chars: int = 600) -> list[str]:
    paragraphs = [p.strip() for p in re.split(r"\n\s*\n", text.strip()) if p.strip()]
    chunks: list[str] = []
    current = ""
    for para in paragraphs:
        if len(current) + len(para) + 2 <= max_chars:
            current = f"{current}\n\n{para}".strip() if current else para
        else:
            if current:
                chunks.append(current)
            if len(para) <= max_chars:
                current = para
            else:
                for start in range(0, len(para), max_chars):
                    chunks.append(para[start:start + max_chars].strip())
                current = ""
    if current:
        chunks.append(current)
    return chunks


def parse_document(content: str | bytes, fmt: str) -> tuple[list[dict], str | None]:
    """Parse markdown, text, json/product, or PDF into structured chunks with locations."""
    fmt = fmt.lower()
    if fmt == "pdf":
        from pypdf import PdfReader

        raw = content if isinstance(content, (bytes, bytearray)) else content.encode("utf-8")
        reader = PdfReader(BytesIO(raw))
        chunks = []
        empty_pages = 0
        for page_num, page in enumerate(reader.pages, start=1):
            text = (page.extract_text() or "").strip()
            if not text:
                empty_pages += 1
                continue
            for part_idx, part in enumerate(_split_text(text), start=1):
                chunks.append({"text": part, "location": f"page:{page_num}:part:{part_idx}"})
        degraded = "ocr_unavailable" if empty_pages > 0 else None
        return chunks, degraded

    text = content.decode("utf-8") if isinstance(content, (bytes, bytearray)) else str(content)
    if fmt == "json":
        data = json.loads(text)
        if isinstance(data, dict) and "policies" in data:
            chunks = [
                {"text": f"{row.get('title', '')}\n{row.get('content', '')}".strip(),
                 "location": f"policy:{row.get('policy_id', idx)}"}
                for idx, row in enumerate(data["policies"])
            ]
            return chunks, None
        if isinstance(data, dict):
            summary = "\n".join(f"{k}: {v}" for k, v in data.items() if v is not None)
            return [{"text": part, "location": f"json:part:{idx}"} for idx, part in enumerate(_split_text(summary), 1)], None
        return [{"text": json.dumps(data, ensure_ascii=False), "location": "json:0"}], None

    if fmt == "markdown":
        chunks = []
        section = "root"
        buffer: list[str] = []

        def flush():
            if not buffer:
                return
            joined = "\n".join(buffer).strip()
            for idx, part in enumerate(_split_text(joined), start=1):
                chunks.append({"text": f"[{section}]\n{part}", "location": f"section:{section}:part:{idx}"})
            buffer.clear()

        for line in text.splitlines():
            heading = re.match(r"^(#{1,4})\s+(.+)$", line.strip())
            if heading:
                flush()
                section = heading.group(2).strip()
            else:
                buffer.append(line)
        flush()
        return chunks, None

    # Default plain text
    return [{"text": part, "location": f"text:part:{idx}"} for idx, part in enumerate(_split_text(text), start=1)], None


class KnowledgeBase:
    def __init__(self, storage, embed_fn: EmbedFn | None = None):
        self.storage = storage
        self.embed_fn = embed_fn or partial(default_embed, storage=storage)

    async def ingest(
        self,
        principal: Principal,
        *,
        doc_id: str,
        content: str | bytes,
        fmt: str = "markdown",
        source: str = "",
        roles: set[str] | None = None,
        owner: str | None = None,
    ) -> dict:
        if not doc_id or len(doc_id) > 120:
            raise Rejected("invalid_doc_id")
        target_roles = sorted(roles or {principal.role})
        if principal.role != "merchant" and set(target_roles) != {principal.role}:
            raise Rejected("denied")
        if principal.role != "merchant":
            owner = principal.actor_id
        raw_bytes = content if isinstance(content, (bytes, bytearray)) else str(content).encode("utf-8")
        sha256 = hashlib.sha256(raw_bytes).hexdigest()
        parsed, degraded = parse_document(content, fmt)
        if not parsed:
            if degraded:
                return {"doc_id": doc_id, "version": 0, "chunk_count": 0, "sha256": sha256,
                        "status": "degraded", "degraded_reason": degraded}
            raise Rejected("empty_document")

        _, vectors = await self.embed_fn([item["text"] for item in parsed])
        if len(vectors) != len(parsed):
            raise Rejected("embedding_mismatch")
        normalized = [_normalize(vec) for vec in vectors]
        now = datetime.now(UTC).isoformat()

        with self.storage.connection(write=True) as conn:
            row = conn.execute(
                "SELECT COALESCE(MAX(version), 0) FROM kb_documents WHERE tenant_id = ? AND doc_id = ?",
                (principal.tenant_id, doc_id),
            ).fetchone()
            next_version = int(row[0]) + 1
            conn.execute(
                "INSERT INTO kb_documents VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'building', ?, ?)",
                (principal.tenant_id, doc_id, next_version, owner, json.dumps(target_roles),
                 source or doc_id, fmt.lower(), sha256, degraded, now),
            )
            for idx, (chunk, vector) in enumerate(zip(parsed, normalized)):
                chunk_id = f"{doc_id}:v{next_version}:{idx}"
                digest = hashlib.sha256(re.sub(r"\s+", " ", chunk["text"]).strip().encode("utf-8")).hexdigest()
                meta = {"location": chunk["location"], "source": source or doc_id, "roles": target_roles, "owner": owner}
                if getattr(conn, "dialect", "sqlite") == "postgresql" and len(vector) == 1024:
                    vec_lit = "[" + ",".join(f"{v:.6f}" for v in vector) + "]"
                    conn.execute(
                        "INSERT INTO kb_chunks(chunk_id, tenant_id, doc_id, version, ordinal, text, metadata_json, digest, vector_json, embedding) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, CAST(? AS vector))",
                        (chunk_id, principal.tenant_id, doc_id, next_version, idx, chunk["text"],
                         json.dumps(meta, ensure_ascii=False), digest, json.dumps(vector), vec_lit),
                    )
                else:
                    conn.execute(
                        "INSERT INTO kb_chunks(chunk_id, tenant_id, doc_id, version, ordinal, text, metadata_json, digest, vector_json) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (chunk_id, principal.tenant_id, doc_id, next_version, idx, chunk["text"],
                         json.dumps(meta, ensure_ascii=False), digest, json.dumps(vector)),
                    )
            conn.execute(
                "UPDATE kb_documents SET status = 'superseded' "
                "WHERE tenant_id = ? AND doc_id = ? AND version < ? AND status = 'active'",
                (principal.tenant_id, doc_id, next_version),
            )
            conn.execute(
                "UPDATE kb_documents SET status = 'active' "
                "WHERE tenant_id = ? AND doc_id = ? AND version = ?",
                (principal.tenant_id, doc_id, next_version),
            )
        return {
            "doc_id": doc_id, "version": next_version, "chunk_count": len(parsed),
            "sha256": sha256, "status": "active", "degraded_reason": degraded,
        }

    def delete(self, principal: Principal, doc_id: str) -> bool:
        with self.storage.connection(write=True) as conn:
            rows = conn.execute(
                "SELECT version, owner, roles_json FROM kb_documents "
                "WHERE tenant_id = ? AND doc_id = ? AND status = 'active'",
                (principal.tenant_id, doc_id),
            ).fetchall()
            if not rows:
                return False
            for row in rows:
                roles = set(json.loads(row["roles_json"]))
                if principal.role != "merchant" and (row["owner"] != principal.actor_id or principal.role not in roles):
                    raise Rejected("denied")
            conn.execute(
                "DELETE FROM kb_chunks WHERE tenant_id = ? AND doc_id = ?",
                (principal.tenant_id, doc_id),
            )
            conn.execute(
                "UPDATE kb_documents SET status = 'deleted' WHERE tenant_id = ? AND doc_id = ? AND status = 'active'",
                (principal.tenant_id, doc_id),
            )
            return True

    def list_documents(self, principal: Principal) -> list[dict]:
        with self.storage.connection() as conn:
            rows = conn.execute(
                "SELECT doc_id, version, owner, roles_json, source, format, sha256, status, degraded_reason, created_at "
                "FROM kb_documents WHERE tenant_id = ? AND status = 'active' ORDER BY doc_id",
                (principal.tenant_id,),
            ).fetchall()
        visible = []
        for row in rows:
            roles = set(json.loads(row["roles_json"]))
            if principal.role not in roles:
                continue
            if row["owner"] is not None and row["owner"] != principal.actor_id:
                continue
            visible.append({
                "doc_id": row["doc_id"], "version": row["version"], "source": row["source"],
                "format": row["format"], "sha256": row["sha256"], "status": row["status"],
                "degraded_reason": row["degraded_reason"], "created_at": row["created_at"],
            })
        return visible

    async def query(
        self,
        principal: Principal,
        query_text: str,
        *,
        limit: int = 5,
        mode: str = "hybrid",
        min_dense_score: float = 0.50,
    ) -> dict:
        if mode not in {"bm25", "dense", "hybrid"}:
            raise Rejected("invalid_mode")
        with self.storage.connection() as conn:
            rows = conn.execute(
                "SELECT c.chunk_id, c.doc_id, c.version, c.ordinal, c.text, c.metadata_json, c.digest, c.vector_json, "
                "d.owner, d.roles_json, d.source, d.status "
                "FROM kb_chunks c JOIN kb_documents d "
                "ON c.tenant_id = d.tenant_id AND c.doc_id = d.doc_id AND c.version = d.version "
                "WHERE c.tenant_id = ? AND d.status = 'active'",
                (principal.tenant_id,),
            ).fetchall()
        eligible = []
        for row in rows:
            roles = set(json.loads(row["roles_json"]))
            if principal.role not in roles:
                continue
            if row["owner"] is not None and row["owner"] != principal.actor_id:
                continue
            eligible.append(row)
        if not eligible:
            return {"status": "no_evidence", "mode": mode, "chunks": [],
                    "message": "No accessible knowledge base documents available."}

        terms = tokenize_kb(query_text)
        corpus = [tokenize_kb(row["text"]) for row in eligible]
        bm25_scores = list(BM25Okapi(corpus).get_scores(terms)) if any(corpus) else [0.0] * len(eligible)
        bm25_order = sorted(
            (i for i in range(len(eligible)) if set(terms) & set(corpus[i])),
            key=lambda i: (-bm25_scores[i], eligible[i]["chunk_id"]),
        )

        dense_scores = [0.0] * len(eligible)
        dense_order: list[int] = []
        dense_engine = "python"
        if mode in {"dense", "hybrid"}:
            _, (q_vec,) = await self.embed_fn([query_text])
            q_norm = _normalize(q_vec)
            if getattr(self.storage, "dialect", "sqlite") == "postgresql" and len(q_norm) == 1024:
                vec_lit = "[" + ",".join(f"{v:.6f}" for v in q_norm) + "]"
                eligible_ids = [r["chunk_id"] for r in eligible]
                placeholders = ",".join("?" for _ in eligible_ids)
                with self.storage.connection() as conn:
                    pg_rows = conn.execute(
                        f"SELECT chunk_id, 1 - (embedding <=> CAST(? AS vector)) AS sim "
                        f"FROM kb_chunks WHERE chunk_id IN ({placeholders}) AND embedding IS NOT NULL "
                        f"ORDER BY embedding <=> CAST(? AS vector)",
                        (vec_lit, *eligible_ids, vec_lit),
                    ).fetchall()
                sim_by_id = {r["chunk_id"]: float(r["sim"]) for r in pg_rows}
                for i, row in enumerate(eligible):
                    dense_scores[i] = sim_by_id.get(row["chunk_id"], 0.0)
                dense_engine = "pgvector"
            else:
                for i, row in enumerate(eligible):
                    vec = json.loads(row["vector_json"])
                    if len(vec) == len(q_norm):
                        dense_scores[i] = sum(a * b for a, b in zip(q_norm, vec))
            dense_order = sorted(range(len(eligible)), key=lambda i: (-dense_scores[i], eligible[i]["chunk_id"]))

        bm25_rank = {i: rank for rank, i in enumerate(bm25_order, start=1)}
        dense_rank = {i: rank for rank, i in enumerate(dense_order, start=1)}

        if mode == "bm25":
            ranked_indices = bm25_order
            score_map = {i: float(bm25_scores[i]) for i in ranked_indices}
            if len(corpus) == 1 and bm25_order:
                # BM25Okapi can report a nonpositive IDF for every term in a singleton corpus.
                score_map[0] = float(len(set(terms) & set(corpus[0])))
            elif ranked_indices and bm25_scores[ranked_indices[0]] <= 0.0 and len(terms) > 1:
                # An exact phrase can have zero IDF in a small corpus.
                phrase = " " + " ".join(terms) + " "
                ranked_indices = [i for i in ranked_indices if phrase in " " + " ".join(corpus[i]) + " "]
                score_map = {i: float(len(terms)) for i in ranked_indices}
        elif mode == "dense":
            ranked_indices = dense_order
            score_map = {i: float(dense_scores[i]) for i in ranked_indices}
        else:
            fused: dict[int, float] = {}
            for order in (bm25_order[:20], dense_order[:20]):
                for rank, i in enumerate(order, start=1):
                    fused[i] = fused.get(i, 0.0) + 1.0 / (60 + rank)
            ranked_indices = sorted(fused, key=lambda i: (-fused[i], eligible[i]["chunk_id"]))
            score_map = fused

        best_dense = max((dense_scores[i] for i in ranked_indices[:limit]), default=0.0)
        best_bm25 = max(((score_map[i] if mode == "bm25" else bm25_scores[i])
                         for i in ranked_indices[:limit]), default=0.0)
        insufficient = (
            not ranked_indices
            or (mode == "bm25" and best_bm25 <= 0.0)
            or (mode == "dense" and best_dense < min_dense_score)
            or (mode == "hybrid" and best_dense < min_dense_score and best_bm25 < 2.0)
        )
        if insufficient:
            return {"status": "no_evidence", "mode": mode, "chunks": [],
                    "message": "Insufficient evidence in knowledge base for this query."}

        seen_digests: set[str] = set()
        results = []
        for i in ranked_indices:
            row = eligible[i]
            # Server-side re-verification of scope and active status
            if row["status"] != "active":
                continue
            if row["digest"] in seen_digests:
                continue
            seen_digests.add(row["digest"])
            meta = json.loads(row["metadata_json"])
            results.append({
                "chunk_id": row["chunk_id"],
                "doc_id": row["doc_id"],
                "version": row["version"],
                "source": row["source"],
                "location": meta.get("location", f"ordinal:{row['ordinal']}"),
                "text": row["text"],
                "digest": row["digest"],
                "score": round(score_map[i], 6),
                "bm25_rank": bm25_rank.get(i),
                "dense_rank": dense_rank.get(i),
            })
            if len(results) >= limit:
                break
        return {"status": "ok", "mode": mode, "dense_engine": dense_engine, "chunks": results, "untrusted_data": True}
