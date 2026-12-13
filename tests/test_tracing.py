"""Test 5: span context integrity. Spans go to an in-memory exporter; nothing is sent to Langfuse."""

import json
import time
import uuid

import pytest
from langfuse import Langfuse
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from src.config import Settings
from src.telemetry.tracing import CACHE_SPAN, LLM_SPAN, ROOT_NAME, TOOL_SPAN, Tracer, create_langfuse

MODEL = "claude-haiku-5-5"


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


def test_langfuse_host_setting_wins_over_sdk_env_var(monkeypatch):
    monkeypatch.setenv("LANGFUSE_BASE_URL", "http://localhost:3999")
    settings = Settings.model_validate(
        {
            "ANTHROPIC_API_KEY": "test-anthropic-key",
            "LANGFUSE_PUBLIC_KEY": f"test-public-{uuid.uuid4().hex}",
            "LANGFUSE_SECRET_KEY": "test-secret",
            "LANGFUSE_HOST": "http://localhost:3000",
        }
    )
    langfuse = create_langfuse(settings)
    try:
        assert langfuse._base_url == "http://localhost:3000"
    finally:
        langfuse.shutdown()


def test_span_context_integrity(traced):
    tracer, langfuse, exporter = traced

    # Mock agent run: cache miss -> LLM call -> tool call.
    with tracer.request(session_id="session-1", message="How do I reset my password?") as root:
        with tracer.cache_lookup("How do I reset my password?") as span:
            time.sleep(0.002)
            span.update(output={"cached": False}, metadata={"cache_hit": False, "similarity": 0.42})
        with tracer.generation(MODEL, [{"role": "user", "content": "How do I reset my password?"}]) as gen:
            time.sleep(0.002)
            cost = Tracer.record_generation(gen, MODEL, input_tokens=120, output_tokens=45, output="Use the SSO portal.")
        with tracer.tool_execution("lookup_runbook", {"topic": "password"}) as tool:
            time.sleep(0.002)
            tool.update(output={"runbook": "RB-12"})
        root.update(output="Use the SSO portal.", metadata={"cache_hit": False})
    langfuse.flush()

    spans = {s.name: s for s in exporter.get_finished_spans()}
    assert {ROOT_NAME, CACHE_SPAN, LLM_SPAN, TOOL_SPAN} <= spans.keys()

    root_span = spans[ROOT_NAME]
    assert root_span.parent is None
    assert root_span.attributes["session.id"] == "session-1"
    for name in (CACHE_SPAN, LLM_SPAN, TOOL_SPAN):
        child = spans[name]
        assert child.context.trace_id == root_span.context.trace_id  # same trace
        assert child.parent.span_id == root_span.context.span_id  # direct child, not orphaned
        assert child.end_time - child.start_time > 0  # non-zero latency
        assert float(child.attributes["langfuse.observation.metadata.latency_ms"]) > 0

    llm = spans[LLM_SPAN]
    usage = json.loads(llm.attributes["langfuse.observation.usage_details"])
    assert usage == {"input": 120, "output": 45, "total": 165}
    assert llm.attributes["langfuse.observation.model.name"] == MODEL
    assert cost == pytest.approx(120 * 0.10 / 1e6 + 45 * 0.50 / 1e6)
    assert json.loads(llm.attributes["langfuse.observation.cost_details"])["total"] == pytest.approx(cost)
