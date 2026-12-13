"""Test 6: health endpoint against a real Redis. Anthropic/Langfuse get dummy keys and are never called."""

import os
import time
import uuid

import pytest
import redis
from fastapi.testclient import TestClient

from src.config import get_settings

REDIS_URL = os.getenv("TEST_REDIS_URL", "redis://localhost:6379/0")


def _client(monkeypatch, redis_url: str) -> TestClient:
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-anthropic-key")
    monkeypatch.setenv("LANGFUSE_PUBLIC_KEY", f"test-public-{uuid.uuid4().hex}")
    monkeypatch.setenv("LANGFUSE_SECRET_KEY", "test-secret")
    monkeypatch.setenv("LANGFUSE_HOST", "http://localhost:3000")
    monkeypatch.setenv("REDIS_URL", redis_url)
    get_settings.cache_clear()

    from src.main import app

    return TestClient(app)


@pytest.fixture(autouse=True)
def _reset_settings():
    yield
    get_settings.cache_clear()


def test_health_ok_with_redis(monkeypatch):
    try:
        redis.Redis.from_url(REDIS_URL).ping()
    except redis.ConnectionError:
        pytest.skip(f"Redis Stack not reachable at {REDIS_URL}")

    with _client(monkeypatch, REDIS_URL) as client:
        start = time.perf_counter()
        response = client.get("/health")
        elapsed_ms = (time.perf_counter() - start) * 1000

    assert response.status_code == 200
    assert response.json() == {"status": "ok", "redis": "connected"}
    assert elapsed_ms < 500


def test_health_503_without_redis(monkeypatch):
    with _client(monkeypatch, "redis://localhost:6390/0") as client:  # nothing listens here
        response = client.get("/health")

    assert response.status_code == 503
    assert response.json()["redis"] == "unreachable"
