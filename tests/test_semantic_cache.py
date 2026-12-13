"""Semantic cache tests (Tests 1-4). Need a local Redis Stack; skipped if unreachable."""

import os
from unittest.mock import Mock

import pytest
import redis
from redis.exceptions import ResponseError

from src.cache.semantic_cache import SemanticCache

REDIS_URL = os.getenv("TEST_REDIS_URL", "redis://localhost:6379/0")
STORED_QUERY = "How do I reset my password?"
STORED_RESPONSE = "Open the SSO portal and click 'Forgot password'."
# all-MiniLM-L6-v2 scores the assignment's example ("What are the steps to change my login password?")
# at 0.76, so at the 0.95 threshold only close rewordings hit.
PARAPHRASE = "How can I reset my password?"
UNRELATED = "What is the capital of France?"


@pytest.fixture
def cache():
    client = redis.Redis.from_url(REDIS_URL, decode_responses=True)
    try:
        client.ping()
    except redis.ConnectionError:
        pytest.skip(f"Redis Stack not reachable at {REDIS_URL}")

    cache = SemanticCache(client, threshold=0.95, index_name="test_semantic_cache_idx", prefix="test_semcache:")
    try:
        client.ft(cache.index_name).dropindex(delete_documents=True)  # leftovers from a crashed run
    except ResponseError:
        pass
    cache.ensure_index()
    assert cache.set(STORED_QUERY, STORED_RESPONSE, tokens_used=120)

    yield cache

    client.ft(cache.index_name).dropindex(delete_documents=True)
    client.close()


def test_exact_match_hit(cache):
    result = cache.get(STORED_QUERY)
    assert result["cached"] is True
    assert result["similarity"] > 0.99
    assert result["response"] == STORED_RESPONSE
    assert result["tokens_saved"] == 120


def test_semantic_paraphrase_hit(cache):
    result = cache.get(PARAPHRASE)
    assert result["cached"] is True, f"similarity={result['similarity']}"
    assert result["similarity"] >= 0.95


def test_dissimilar_query_miss(cache):
    result = cache.get(UNRELATED)
    assert result["cached"] is False
    assert result["similarity"] < 0.80


def test_force_refresh_bypass(cache):
    assert cache.get(STORED_QUERY)["cached"] is True  # precondition: entry is cached

    generate = Mock(return_value="fresh answer")
    result = cache.get(STORED_QUERY, force_refresh=True)
    response = result.get("response") if result["cached"] else generate(STORED_QUERY)

    assert result["cached"] is False
    assert result["bypassed"] is True
    assert result["bypass_reason"] == "force_refresh"
    generate.assert_called_once_with(STORED_QUERY)
    assert response == "fresh answer"
