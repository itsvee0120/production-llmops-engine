"""Redis vector semantic cache (RediSearch HNSW index, cosine metric).

RediSearch returns cosine DISTANCE (0 = identical), not similarity.
similarity = 1 - distance, so a hit needs distance <= 1 - threshold (0.05 for 0.95).
"""

import re
import time
import uuid
from functools import lru_cache

import numpy as np
from redis import Redis
from redis.commands.search.field import VectorField
from redis.commands.search.index_definition import IndexDefinition, IndexType
from redis.commands.search.query import Query
from redis.exceptions import ResponseError

EMBEDDING_MODEL = "sentence-transformers/all-MiniLM-L6-v2"
EMBEDDING_DIM = 384
HNSW_M = 16  # max graph edges per node
HNSW_EF_CONSTRUCTION = 200  # candidate list size while building the graph
DEFAULT_TTL_SECONDS = 86_400  # 24h

# Time-relative queries: the answer depends on when it is asked.
_TIME_RELATIVE = re.compile(
    r"\b(now|currently|latest|at the moment|today|tonight|tomorrow|yesterday|"
    r"current (time|date)|what time is it|what(['’]s| is) the (time|date)|"
    r"(this|last|next) (morning|afternoon|evening|night|week|month|quarter|year))\b",
    re.IGNORECASE,
)
# User-specific / PII queries: the answer belongs to one person.
_USER_SPECIFIC = (
    re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+"),  # email address
    re.compile(r"\d[\d\s().-]{6,}\d"),  # phone / card / id-like digit runs
    re.compile(r"\b(employee|user|customer|badge)\s*(id|number)?\s*[:#]?\s*\d+", re.IGNORECASE),  # short ids
    # "my <noun>", with at most one word between ("my open ticket"). "my password" stays cacheable: how-to question.
    re.compile(
        r"\bmy (\w+ )?(accounts?|orders?|tickets?|salary|balance|schedule|pto|calendar|manager|"
        r"name|email|phone|address|role|permissions|paycheck)\b",
        re.IGNORECASE,
    ),
)


@lru_cache(maxsize=1)
def get_embedding_model():
    """Load the embedding model once (call at startup to keep cache hits fast)."""
    from sentence_transformers import SentenceTransformer

    return SentenceTransformer(EMBEDDING_MODEL)


def embed(text: str) -> np.ndarray:
    """Return an L2-normalized float32 embedding (384 dims)."""
    vector = get_embedding_model().encode(text, normalize_embeddings=True)
    return np.asarray(vector, dtype=np.float32)


def bypass_reason(query: str, force_refresh: bool = False) -> str | None:
    """Why this query must skip the cache (read and write), or None if it may use it."""
    if force_refresh:
        return "force_refresh"
    if _TIME_RELATIVE.search(query):
        return "time_relative"
    if any(pattern.search(query) for pattern in _USER_SPECIFIC):
        return "user_specific"
    return None


class SemanticCache:
    """Semantic cache over Redis hashes. The client must use decode_responses=True."""

    def __init__(
        self,
        client: Redis,
        threshold: float = 0.95,
        index_name: str = "semantic_cache_idx",
        prefix: str = "semcache:",
        ttl: int = DEFAULT_TTL_SECONDS,
    ) -> None:
        if not 0.0 < threshold <= 1.0:
            raise ValueError("threshold must be in (0, 1]")
        self.client = client
        self.threshold = threshold
        self.max_distance = 1.0 - threshold
        self.index_name = index_name
        self.prefix = prefix
        self.ttl = ttl
        self._index_ready = False

    def ensure_index(self) -> None:
        """Create the HNSW vector index if it does not exist yet (checked once per process)."""
        if self._index_ready:
            return
        index = self.client.ft(self.index_name)
        try:
            index.info()
            self._index_ready = True
            return
        except ResponseError:
            pass  # index does not exist
        index.create_index(
            [
                VectorField(
                    "embedding",
                    "HNSW",
                    {
                        "TYPE": "FLOAT32",
                        "DIM": EMBEDDING_DIM,
                        "DISTANCE_METRIC": "COSINE",
                        "M": HNSW_M,
                        "EF_CONSTRUCTION": HNSW_EF_CONSTRUCTION,
                    },
                )
            ],
            definition=IndexDefinition(prefix=[self.prefix], index_type=IndexType.HASH),
        )
        self._index_ready = True

    def get(self, query: str, force_refresh: bool = False) -> dict:
        """Look up the nearest cached query. Always returns a dict with `cached` and `similarity`."""
        reason = bypass_reason(query, force_refresh)
        if reason:
            return {"cached": False, "bypassed": True, "bypass_reason": reason, "similarity": None}

        knn = (
            Query("*=>[KNN 1 @embedding $vec AS distance]")
            .return_fields("query", "response", "tokens_used", "cost_usd", "latency_ms", "distance")
            .sort_by("distance")
            .paging(0, 1)
            .dialect(2)
        )
        start = time.perf_counter()
        vector = embed(query)
        embedding_ms = (time.perf_counter() - start) * 1000
        result = self.client.ft(self.index_name).search(knn, query_params={"vec": vector.tobytes()})
        if not result.docs:
            return {"cached": False, "bypassed": False, "similarity": None, "embedding_ms": embedding_ms}

        doc = result.docs[0]
        distance = float(doc.distance)
        similarity = 1.0 - distance
        if distance <= self.max_distance:
            return {
                "cached": True,
                "bypassed": False,
                "similarity": similarity,
                "distance": distance,
                "response": doc.response,
                "tokens_saved": int(doc.tokens_used),
                "cost_saved_usd": float(getattr(doc, "cost_usd", 0) or 0),  # cost of the original model call
                "original_latency_ms": float(getattr(doc, "latency_ms", 0) or 0),
                "matched_query": doc.query,
                "embedding_ms": embedding_ms,
            }
        return {
            "cached": False,
            "bypassed": False,
            "similarity": similarity,
            "distance": distance,
            "embedding_ms": embedding_ms,
        }

    def set(
        self,
        query: str,
        response_text: str,
        tokens_used: int,
        ttl: int | None = None,
        cost_usd: float = 0.0,
        latency_ms: float = 0.0,
    ) -> bool:
        """Store a response with a TTL. Skips time-relative/user-specific queries; returns whether it stored.

        Callers must not call this for force_refresh requests or tool-dependent responses.
        """
        if bypass_reason(query):
            return False
        key = f"{self.prefix}{uuid.uuid4().hex}"
        pipe = self.client.pipeline(transaction=True)
        pipe.hset(
            key,
            mapping={
                "query": query,
                "response": response_text,
                "tokens_used": int(tokens_used),
                "cost_usd": float(cost_usd),
                "latency_ms": float(latency_ms),
                "embedding": embed(query).tobytes(),
            },
        )
        pipe.expire(key, ttl or self.ttl)
        pipe.execute()
        return True


def create_semantic_cache(redis_url: str, threshold: float) -> SemanticCache:
    """Connect to Redis, ensure the index exists, and return a ready cache."""
    cache = SemanticCache(Redis.from_url(redis_url, decode_responses=True), threshold=threshold)
    cache.ensure_index()
    return cache
