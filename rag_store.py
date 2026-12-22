"""Retrieval store for tools and knowledge.

Every tenant gets its own store. Items carry an optional embedding vector. Search
uses cosine similarity when vectors are available for both the query and the
items, otherwise falls back to BM25 keyword scoring so the product keeps working
without embeddings.

Vectors are stored as plain Python float arrays (pgvector-style). When Postgres
is available the same cosine math can be pushed into SQL; here the in-memory
store is used so unit tests run without a database.
"""

from __future__ import annotations

import hashlib
import math
import re
from typing import Any, Dict, List, Optional, Sequence, Tuple

import core

EMBED_URL = "https://integrate.api.nvidia.com/v1/embeddings"


class EmbeddingError(RuntimeError):
    """Raised when the embeddings endpoint cannot be reached or fails."""


def embed_texts(texts: Sequence[str], model: Optional[str] = None, timeout: float = 20.0) -> Optional[List[List[float]]]:
    """Embed a list of texts via NVIDIA's embeddings endpoint.

    Returns None (rather than raising) when embeddings are unavailable so the
    caller can fall back to BM25. ``model`` defaults to the ``NVIDIA_EMBED_MODEL``
    environment variable; when unset, embeddings are disabled and BM25 is used.
    """
    import os

    model = model or os.environ.get("NVIDIA_EMBED_MODEL", "").strip()
    if not model:
        return None
    texts = [t for t in texts if t]
    if not texts:
        return []
    api_key = core._model_api_key({}) or os.environ.get("NVIDIA_API_KEY", "").strip()
    if not api_key:
        return None
    try:
        response = core.requests.post(
            EMBED_URL,
            json={"input": texts, "model": model},
            headers={
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
                "Accept": "application/json",
            },
            timeout=timeout,
        )
    except Exception:
        return None
    status = int(getattr(response, "status_code", 0) or 0)
    if status >= 400:
        return None
    try:
        data = response.json()
    except Exception:
        return None
    vectors: List[List[float]] = []
    for item in data.get("data") or []:
        if not isinstance(item, dict):
            return None
        emb = item.get("embedding")
        if not isinstance(emb, list) or not all(isinstance(x, (int, float)) for x in emb):
            return None
        vectors.append([float(x) for x in emb])
    if len(vectors) != len(texts):
        return None
    return vectors


def _tokenize(text: str) -> List[str]:
    return [t for t in re.findall(r"[A-Za-z0-9]+", str(text).lower()) if t]


def _bm25_scores(query: str, texts: Sequence[str], k1: float = 1.5, b: float = 0.75) -> List[float]:
    query_terms = _tokenize(query)
    if not query_terms or not texts:
        return [0.0] * len(texts)
    doc_terms = [_tokenize(t) for t in texts]
    n = len(doc_terms)
    doc_len = [max(1, len(d)) for d in doc_terms]
    avgdl = sum(doc_len) / n
    # document frequency per term
    df: Dict[str, int] = {}
    for terms in doc_terms:
        for term in set(terms):
            df[term] = df.get(term, 0) + 1
    # term frequency per doc
    tfs: List[Dict[str, int]] = []
    for terms in doc_terms:
        tf: Dict[str, int] = {}
        for term in terms:
            tf[term] = tf.get(term, 0) + 1
        tfs.append(tf)
    scores = [0.0] * n
    for term in query_terms:
        if term not in df:
            continue
        idf = math.log((n - df[term] + 0.5) / (df[term] + 0.5) + 1.0)
        for i in range(n):
            tf = tfs[i].get(term, 0)
            if not tf:
                continue
            denom = tf + k1 * (1 - b + b * doc_len[i] / avgdl)
            scores[i] += idf * (tf * (k1 + 1)) / denom
    return scores


def _cosine_similarity(a: Sequence[float], b: Sequence[float]) -> float:
    if len(a) != len(b) or not a:
        return 0.0
    dot = 0.0
    na = 0.0
    nb = 0.0
    for x, y in zip(a, b):
        dot += x * y
        na += x * x
        nb += y * y
    if na == 0.0 or nb == 0.0:
        return 0.0
    return dot / (math.sqrt(na) * math.sqrt(nb))


class Store:
    """Tenant-scoped retrieval store.

    ``items`` is a list of dicts: {id, text, vector, metadata, tokens}.
    """

    def __init__(self, tenant_id: str):
        self.tenant_id = str(tenant_id)
        self.items: List[Dict[str, Any]] = []
        self._by_id: Dict[str, int] = {}

    def add(self, item_id: str, text: str, vector: Optional[Sequence[float]] = None,
            metadata: Optional[Dict[str, Any]] = None) -> None:
        item_id = str(item_id)
        vector = list(vector) if vector is not None else None
        item = {
            "id": item_id,
            "text": str(text),
            "vector": vector,
            "metadata": metadata or {},
            "tokens": _tokenize(text),
        }
        if item_id in self._by_id:
            self.items[self._by_id[item_id]] = item
        else:
            self._by_id[item_id] = len(self.items)
            self.items.append(item)

    def remove(self, item_id: str) -> bool:
        idx = self._by_id.pop(str(item_id), None)
        if idx is None:
            return False
        del self.items[idx]
        # Rebuild index map (simple, correct).
        self._by_id = {it["id"]: i for i, it in enumerate(self.items)}
        return True

    def _vectors_present(self) -> bool:
        return any(it.get("vector") for it in self.items)

    def search(self, query: str, top_k: int = 10,
               query_vector: Optional[Sequence[float]] = None) -> List[Dict[str, Any]]:
        """Return up to ``top_k`` items ranked by relevance, each with ``score``."""
        if not self.items:
            return []
        top_k = max(1, min(int(top_k), len(self.items)))
        results: List[Dict[str, Any]] = []
        if query_vector is not None and self._vectors_present():
            qv = [float(x) for x in query_vector]
            for it in self.items:
                if not it.get("vector"):
                    continue
                score = _cosine_similarity(qv, it["vector"])
                results.append({"item": it, "score": score})
            results.sort(key=lambda r: r["score"], reverse=True)
        else:
            texts = [it["text"] for it in self.items]
            scores = _bm25_scores(query, texts)
            for it, score in zip(self.items, scores):
                results.append({"item": it, "score": score})
            results.sort(key=lambda r: r["score"], reverse=True)
        out: List[Dict[str, Any]] = []
        for r in results[:top_k]:
            it = r["item"]
            out.append({
                "id": it["id"],
                "text": it["text"],
                "score": float(r["score"]),
                "metadata": it["metadata"],
            })
        return out
