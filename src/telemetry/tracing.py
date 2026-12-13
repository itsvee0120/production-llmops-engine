"""Langfuse tracing: one root trace per request with child spans
"Semantic Cache Lookup", "LLM Generation" and "Tool Execution".

Spans are OpenTelemetry-based and tracked with contextvars, so any child span opened
inside `Tracer.request(...)`, including inside awaited coroutines, attaches to the
active trace. Work started in a new thread or task must be started from inside the
request context (asyncio tasks and anyio/Starlette threadpools copy the context).
"""

import time
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any

from langfuse import Langfuse, propagate_attributes

from src.config import Settings

ROOT_NAME = "chat-request"
CACHE_SPAN = "Semantic Cache Lookup"
LLM_SPAN = "LLM Generation"
TOOL_SPAN = "Tool Execution"

# USD per million tokens (input, output), for prompts up to 100k tokens.
# Source: platform.claude.com/docs/en/models/haiku-5-5/overview (checked 2026-12-12).
MODEL_PRICES_PER_MTOK: dict[str, tuple[float, float]] = {
    "claude-haiku-5-5": (0.10, 0.50),
}


def calculate_cost(model: str, input_tokens: int, output_tokens: int) -> dict[str, float] | None:
    """USD cost breakdown, or None if the model has no known price."""
    prices = MODEL_PRICES_PER_MTOK.get(model)
    if prices is None:
        return None
    input_cost = input_tokens * prices[0] / 1_000_000
    output_cost = output_tokens * prices[1] / 1_000_000
    return {"input": input_cost, "output": output_cost, "total": input_cost + output_cost}


def create_langfuse(settings: Settings) -> Langfuse:
    return Langfuse(
        public_key=settings.langfuse_public_key.get_secret_value(),
        secret_key=settings.langfuse_secret_key.get_secret_value(),
        base_url=settings.langfuse_host,  # not `host=`: a LANGFUSE_BASE_URL env var would silently override it
    )


# Span timings of the current request, for the UI waterfall: (request start, steps). One value per async context.
_waterfall: ContextVar[tuple[float, list[dict]] | None] = ContextVar("waterfall", default=None)


def _add_step(name: str, start: float, duration_ms: float) -> None:
    current = _waterfall.get()
    if current is not None:
        request_start, steps = current
        steps.append(
            {"name": name, "start_ms": round((start - request_start) * 1000, 3), "duration_ms": round(duration_ms, 3)}
        )


@contextmanager
def _timed(span: Any, step_name: str | None = None) -> Iterator[Any]:
    """Record latency_ms on the span (and in the waterfall) and mark it as ERROR if the body raises."""
    start = time.perf_counter()
    try:
        yield span
    except Exception as exc:
        span.update(level="ERROR", status_message=str(exc))
        raise
    finally:
        duration_ms = (time.perf_counter() - start) * 1000
        span.update(metadata={"latency_ms": round(duration_ms, 3)})
        if step_name:
            _add_step(step_name, start, duration_ms)


class Tracer:
    def __init__(self, langfuse: Langfuse) -> None:
        self.langfuse = langfuse

    @contextmanager
    def request(self, session_id: str, message: str) -> Iterator[Any]:
        """Root trace for one chat request. Set cache hit/miss with `span.update(metadata=...)`."""
        with self.langfuse.start_as_current_observation(
            as_type="span", name=ROOT_NAME, input={"message": message}
        ) as root:
            with propagate_attributes(session_id=session_id, trace_name=ROOT_NAME):
                token = _waterfall.set((time.perf_counter(), []))
                try:
                    with _timed(root):
                        yield root
                finally:
                    _waterfall.reset(token)

    @staticmethod
    def add_step(name: str, start: float, duration_ms: float) -> None:
        """Add a waterfall step that has no span of its own. `start` is a time.perf_counter() value."""
        _add_step(name, start, duration_ms)

    @staticmethod
    def waterfall() -> list[dict]:
        """Finished steps of the current request, in start order (the longer, enclosing step first on a tie)."""
        current = _waterfall.get()
        return sorted(current[1], key=lambda step: (step["start_ms"], -step["duration_ms"])) if current else []

    @contextmanager
    def cache_lookup(self, query: str) -> Iterator[Any]:
        """Child span; record hit/miss and similarity with `span.update(...)`."""
        with self.langfuse.start_as_current_observation(
            as_type="span", name=CACHE_SPAN, input={"query": query}
        ) as span:
            with _timed(span, CACHE_SPAN):
                yield span

    @contextmanager
    def generation(self, model: str, messages: Any) -> Iterator[Any]:
        """Child generation; call `record_generation` with the token usage."""
        with self.langfuse.start_as_current_observation(
            as_type="generation", name=LLM_SPAN, model=model, input=messages
        ) as span:
            with _timed(span, LLM_SPAN):
                yield span

    @contextmanager
    def tool_execution(self, tool_name: str, arguments: dict) -> Iterator[Any]:
        """Child tool span; set the return payload with `span.update(output=...)`."""
        with self.langfuse.start_as_current_observation(
            as_type="tool",
            name=TOOL_SPAN,
            input={"tool": tool_name, "arguments": arguments},
            metadata={"tool_name": tool_name},
        ) as span:
            with _timed(span, TOOL_SPAN):
                yield span

    @staticmethod
    def record_generation(span: Any, model: str, input_tokens: int, output_tokens: int, output: Any) -> float:
        """Attach output, token usage and USD cost to a generation span. Returns total cost (0.0 if unknown)."""
        cost = calculate_cost(model, input_tokens, output_tokens)
        span.update(
            output=output,
            usage_details={"input": input_tokens, "output": output_tokens, "total": input_tokens + output_tokens},
            cost_details=cost,
        )
        return cost["total"] if cost else 0.0

    def current_trace_id(self) -> str | None:
        return self.langfuse.get_current_trace_id()

    def trace_url(self, trace_id: str) -> str | None:
        return self.langfuse.get_trace_url(trace_id=trace_id)

    def shutdown(self) -> None:
        """Flush pending spans; call on application shutdown."""
        self.langfuse.shutdown()
