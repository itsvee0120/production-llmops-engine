"""FastAPI entrypoint: POST /api/chat, GET /health, GET /metrics."""

import asyncio
import logging
from contextlib import asynccontextmanager

import anthropic
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from redis import Redis
from redis.exceptions import RedisError

from src.agent.backend import AgentBackend, ChatResult
from src.cache.semantic_cache import SemanticCache, embed
from src.config import get_settings
from src.telemetry.tracing import Tracer, create_langfuse

logger = logging.getLogger("llmops")


class ChatRequest(BaseModel):
    message: str = Field(min_length=1, max_length=4000)
    session_id: str = Field(default="default", min_length=1, max_length=200)
    force_refresh: bool = False


class ChatResponse(BaseModel):
    response: str
    cached: bool
    bypassed: bool
    bypass_reason: str | None
    similarity: float | None
    input_tokens: int
    output_tokens: int
    cost_usd: float
    tokens_saved: int
    cost_saved_usd: float
    latency_saved_ms: float
    stored_in_cache: bool
    tools_used: list[str]
    latency_ms: float
    trace_id: str | None
    trace_url: str | None
    spans: list[dict]


class Metrics:
    """In-process counters for the operations cockpit (reset on restart)."""

    def __init__(self) -> None:
        self.total_queries = 0
        self.cache_hits = 0
        self.total_cost_usd = 0.0
        self.latency_saved_ms = 0.0
        self.cost_saved_usd = 0.0

    def record(self, result: ChatResult) -> None:
        # Savings come from the original model call stored with each cache entry.
        self.total_queries += 1
        self.cache_hits += int(result.cached)
        self.total_cost_usd += result.cost_usd
        self.latency_saved_ms += result.latency_saved_ms
        self.cost_saved_usd += result.cost_saved_usd

    def snapshot(self) -> dict:
        return {
            "total_queries": self.total_queries,
            "cache_hits": self.cache_hits,
            "cache_hit_rate_pct": round(100 * self.cache_hits / self.total_queries, 2) if self.total_queries else 0.0,
            "latency_saved_seconds": round(self.latency_saved_ms / 1000, 3),
            "cost_saved_usd": round(self.cost_saved_usd, 6),
            "total_cost_usd": round(self.total_cost_usd, 6),
        }


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings = get_settings()  # fails fast on missing/invalid configuration
    redis_client = Redis.from_url(
        settings.redis_url, decode_responses=True, socket_connect_timeout=2, socket_timeout=2
    )
    cache = SemanticCache(redis_client, threshold=settings.semantic_cache_threshold)
    tracer = Tracer(create_langfuse(settings))
    llm = anthropic.AsyncAnthropic(api_key=settings.anthropic_api_key.get_secret_value())

    try:
        await asyncio.to_thread(cache.ensure_index)
    except RedisError as exc:  # /health reports 503 until Redis is reachable
        logger.warning("Redis unavailable at startup, index not created yet: %s", exc)
    await asyncio.to_thread(embed, "warm-up")  # load the embedding model before the first request
    app.state.trace_url_prefix = None
    asyncio.get_running_loop().run_in_executor(None, _resolve_trace_url_prefix, app, tracer)

    app.state.redis = redis_client
    app.state.cache = cache
    app.state.tracer = tracer
    app.state.backend = AgentBackend(llm, cache, tracer, settings.anthropic_model)
    app.state.metrics = Metrics()
    try:
        yield
    finally:
        tracer.shutdown()  # flush pending spans
        await llm.close()
        redis_client.close()


_PLACEHOLDER_TRACE_ID = "0" * 32


def _resolve_trace_url_prefix(app: FastAPI, tracer: Tracer) -> None:
    """Background, once at startup: resolve the Langfuse project id (one network call) into a URL prefix,
    so building trace links never blocks a request."""
    try:
        url = tracer.trace_url(_PLACEHOLDER_TRACE_ID)
    except Exception as exc:
        logger.warning("Could not resolve Langfuse project id; trace links disabled: %s", exc)
        return
    if url and url.endswith(_PLACEHOLDER_TRACE_ID):
        app.state.trace_url_prefix = url[: -len(_PLACEHOLDER_TRACE_ID)]


def _trace_url(prefix: str | None, trace_id: str | None) -> str | None:
    return f"{prefix}{trace_id}" if prefix and trace_id else None


app = FastAPI(title="production-llmops-engine", lifespan=lifespan)


@app.post("/api/chat", response_model=ChatResponse)
async def chat(body: ChatRequest, request: Request) -> ChatResponse:
    state = request.app.state
    try:
        await asyncio.to_thread(state.cache.ensure_index)  # no-op once the index exists
        result = await state.backend.chat(body.message, body.session_id, body.force_refresh)
    except RedisError as exc:
        raise HTTPException(status_code=503, detail="Cache backend unavailable") from exc
    except anthropic.APIStatusError as exc:
        raise HTTPException(status_code=502, detail=f"LLM provider error ({exc.status_code})") from exc
    except anthropic.APIConnectionError as exc:
        raise HTTPException(status_code=502, detail="LLM provider unreachable") from exc

    state.metrics.record(result)
    return ChatResponse(
        response=result.response,
        cached=result.cached,
        bypassed=result.bypassed,
        bypass_reason=result.bypass_reason,
        similarity=result.similarity,
        input_tokens=result.input_tokens,
        output_tokens=result.output_tokens,
        cost_usd=result.cost_usd,
        tokens_saved=result.tokens_saved,
        cost_saved_usd=result.cost_saved_usd,
        latency_saved_ms=result.latency_saved_ms,
        stored_in_cache=result.stored_in_cache,
        tools_used=result.tools_used,
        latency_ms=result.latency_ms,
        trace_id=result.trace_id,
        trace_url=_trace_url(state.trace_url_prefix, result.trace_id),
        spans=result.spans,
    )


@app.get("/health")
async def health(request: Request) -> JSONResponse:
    try:
        await asyncio.to_thread(request.app.state.redis.ping)
    except RedisError:
        return JSONResponse(status_code=503, content={"status": "unhealthy", "redis": "unreachable"})
    return JSONResponse(status_code=200, content={"status": "ok", "redis": "connected"})


@app.get("/metrics")
async def metrics(request: Request) -> dict:
    return request.app.state.metrics.snapshot()
