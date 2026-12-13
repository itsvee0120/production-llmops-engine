"""Regression tests for the AI audit: cache pollution and detached async spans. No Redis or network needed."""

import asyncio
import uuid
from types import SimpleNamespace

import pytest
from langfuse import Langfuse
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from src.agent.backend import AgentBackend
from src.cache.semantic_cache import bypass_reason
from src.telemetry.tracing import CACHE_SPAN, LLM_SPAN, ROOT_NAME, TOOL_SPAN, Tracer


class FakeCache:
    """Always misses and records what would have been stored."""

    def __init__(self):
        self.stored = []

    def get(self, query, force_refresh=False):
        return {"cached": False, "bypassed": False, "similarity": None}

    def set(self, query, response_text, tokens_used, **kwargs):
        self.stored.append(response_text)
        return True


def _reply(stop_reason, *content):
    return SimpleNamespace(
        content=list(content), stop_reason=stop_reason, usage=SimpleNamespace(input_tokens=10, output_tokens=5)
    )


def _text(text):
    return SimpleNamespace(type="text", text=text)


def _backend(create, tracer, cache):
    client = SimpleNamespace(messages=SimpleNamespace(create=create))
    return AgentBackend(client, cache, tracer, "claude-haiku-5-5")


@pytest.fixture
def traced():
    exporter = InMemorySpanExporter()
    langfuse = Langfuse(
        public_key=f"test-public-{uuid.uuid4().hex}",  # unique: Langfuse caches clients per key
        secret_key="test-secret",
        host="http://localhost:3000",
        tracer_provider=TracerProvider(),
        span_exporter=exporter,
    )
    yield Tracer(langfuse), langfuse, exporter
    langfuse.shutdown()


@pytest.mark.parametrize(
    ("query", "reason"),
    [
        ("What is the time right now?", "time_relative"),
        ("What is the time?", "time_relative"),
        ("Which deploys are currently running?", "time_relative"),
        ("How many incidents happened this month?", "time_relative"),
        ("My name is Jane, what can I access?", "user_specific"),
        ("Why is my open ticket blocked?", "user_specific"),
        ("What can employee 48213 access?", "user_specific"),
        ("How do I reset my password?", None),
        ("How do I request access to the staging Kubernetes cluster?", None),
    ],
)
def test_bypass_guards(query, reason):
    assert bypass_reason(query) == reason


@pytest.mark.asyncio
@pytest.mark.parametrize(("stop_reason", "stored"), [("end_turn", ["An answer"]), ("max_tokens", [])])
async def test_truncated_answer_is_not_cached(traced, stop_reason, stored):
    async def create(**kwargs):
        return _reply(stop_reason, _text("An answer"))

    cache = FakeCache()
    result = await _backend(create, traced[0], cache).chat("How do deployments work?", "s1")

    assert result.response == "An answer"
    assert cache.stored == stored


@pytest.mark.asyncio
async def test_concurrent_async_spans_stay_in_their_trace(traced):
    tracer, langfuse, exporter = traced

    async def create(messages, **kwargs):
        await asyncio.sleep(0.01)  # lets the two requests interleave
        if len(messages) == 1:
            tool_use = SimpleNamespace(
                type="tool_use", id="t1", name="get_service_status", input={"service": "payments-api"}
            )
            return _reply("tool_use", tool_use)
        return _reply("end_turn", _text("degraded"))

    cache = FakeCache()
    backend = _backend(create, tracer, cache)
    results = await asyncio.gather(backend.chat("Is payments-api up?", "s1"), backend.chat("Is payments-api ok?", "s2"))
    langfuse.flush()

    spans = exporter.get_finished_spans()
    roots = {format(s.context.trace_id, "032x"): s for s in spans if s.name == ROOT_NAME}
    assert roots.keys() == {r.trace_id for r in results} and len(roots) == 2
    for trace_id, root in roots.items():
        assert root.parent is None
        children = [s for s in spans if format(s.context.trace_id, "032x") == trace_id and s is not root]
        assert sorted(s.name for s in children) == sorted([CACHE_SPAN, LLM_SPAN, TOOL_SPAN, LLM_SPAN])
        assert all(s.parent.span_id == root.context.span_id for s in children)
    for result in results:  # the UI waterfall must not mix steps of concurrent requests
        assert [step["name"] for step in result.spans] == [CACHE_SPAN, LLM_SPAN, TOOL_SPAN, LLM_SPAN]
        assert all(step["duration_ms"] >= 0 for step in result.spans)
    assert cache.stored == []  # tool-dependent answers are never cached
