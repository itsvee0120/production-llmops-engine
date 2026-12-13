"""Agent backend: semantic cache check, then Claude with tool dispatch, all inside one Langfuse trace."""

import asyncio
import json
import time
from dataclasses import dataclass, field

from anthropic import AsyncAnthropic

from src.agent.tools import TOOLS, execute_tool
from src.cache.semantic_cache import SemanticCache
from src.telemetry.tracing import Tracer

MAX_TOOL_ROUNDS = 5
MAX_TOKENS = 16_000

SYSTEM_PROMPT = """You are an internal operations assistant for engineers. Answer concisely.

Answer policy and how-to questions from these policies, without tools:
- Staging Kubernetes access: open an OPS ticket titled "Staging cluster access request", get approval from your team lead, then run `ops-cli kube login --env staging`. Access expires after 30 days.
- Production access: break-glass only, requires an incident ID and on-call approval.
- Password reset: use the SSO portal's "Forgot password" link; MFA is required.
- Deployments: merge to main triggers staging deploys; production deploys need a release tag and change approval.

Use tools only for live data: current service status, who is on call, or a specific ticket's state.
If a question is outside these topics, say you don't know."""


@dataclass
class ChatResult:
    response: str
    cached: bool
    bypassed: bool = False
    bypass_reason: str | None = None
    similarity: float | None = None
    input_tokens: int = 0
    output_tokens: int = 0
    cost_usd: float = 0.0
    tokens_saved: int = 0
    cost_saved_usd: float = 0.0  # on a hit: cost of the original model call
    latency_saved_ms: float = 0.0  # on a hit: original call latency minus this hit's latency
    stored_in_cache: bool = False
    cacheable: bool = True  # False for tool-dependent answers, refusals and incomplete runs
    tools_used: list[str] = field(default_factory=list)
    latency_ms: float = 0.0
    trace_id: str | None = None
    spans: list[dict] = field(default_factory=list)  # waterfall steps: name, start_ms, duration_ms


def _text_of(content) -> str:
    return "".join(block.text for block in content if block.type == "text").strip()


class AgentBackend:
    def __init__(self, client: AsyncAnthropic, cache: SemanticCache, tracer: Tracer, model: str) -> None:
        self.client = client
        self.cache = cache
        self.tracer = tracer
        self.model = model

    async def chat(self, message: str, session_id: str, force_refresh: bool = False) -> ChatResult:
        start = time.perf_counter()
        with self.tracer.request(session_id, message) as root:
            trace_id = self.tracer.current_trace_id()

            with self.tracer.cache_lookup(message) as span:
                # Blocking Redis/embedding call off the event loop; asyncio.to_thread copies the trace context.
                lookup_start = time.perf_counter()
                lookup = await asyncio.to_thread(self.cache.get, message, force_refresh)
                if "embedding_ms" in lookup:  # embedding is the first part of the lookup
                    self.tracer.add_step("Embedding Generation", lookup_start, lookup["embedding_ms"])
                span.update(
                    output={"cached": lookup["cached"]},
                    metadata={
                        "cache_hit": lookup["cached"],
                        "similarity": lookup["similarity"],
                        "bypass_reason": lookup.get("bypass_reason"),
                    },
                )

            if lookup["cached"]:
                result = ChatResult(
                    response=lookup["response"],
                    cached=True,
                    similarity=lookup["similarity"],
                    tokens_saved=lookup["tokens_saved"],
                    cost_saved_usd=lookup["cost_saved_usd"],
                )
            else:
                result = await self._run_agent(message)
                result.bypassed = lookup["bypassed"]
                result.bypass_reason = lookup.get("bypass_reason")
                result.similarity = lookup["similarity"]
                # Never cache bypassed queries or tool-dependent (live data) answers.
                if not result.bypassed and result.cacheable and result.response:
                    result.stored_in_cache = await asyncio.to_thread(
                        self.cache.set,
                        message,
                        result.response,
                        result.input_tokens + result.output_tokens,
                        cost_usd=result.cost_usd,
                        latency_ms=(time.perf_counter() - start) * 1000,
                    )

            result.trace_id = trace_id
            result.latency_ms = round((time.perf_counter() - start) * 1000, 3)
            if result.cached:
                result.latency_saved_ms = round(max(lookup["original_latency_ms"] - result.latency_ms, 0.0), 3)
            result.spans = self.tracer.waterfall()
            root.update(
                output=result.response,
                metadata={
                    "cache_hit": result.cached,
                    "similarity": result.similarity,
                    "bypass_reason": result.bypass_reason,
                    "tools_used": result.tools_used,
                    "cost_usd": result.cost_usd,
                    "cost_saved_usd": result.cost_saved_usd,
                    "latency_saved_ms": result.latency_saved_ms,
                },
            )
            return result

    async def _run_agent(self, message: str) -> ChatResult:
        """Manual tool loop: one "LLM Generation" span per model call, one "Tool Execution" span per tool."""
        messages: list[dict] = [{"role": "user", "content": message}]
        result = ChatResult(response="", cached=False)

        for _ in range(MAX_TOOL_ROUNDS + 1):
            with self.tracer.generation(self.model, messages) as gen:
                response = await self.client.messages.create(
                    model=self.model,
                    max_tokens=MAX_TOKENS,
                    system=SYSTEM_PROMPT,
                    tools=TOOLS,
                    messages=messages,
                    output_config={"effort": "low"},
                )
                tool_calls = [b for b in response.content if b.type == "tool_use"]
                result.input_tokens += response.usage.input_tokens
                result.output_tokens += response.usage.output_tokens
                result.cost_usd += Tracer.record_generation(
                    gen,
                    self.model,
                    response.usage.input_tokens,
                    response.usage.output_tokens,
                    output=_text_of(response.content) or [{"tool": b.name, "input": b.input} for b in tool_calls],
                )
                gen.update(metadata={"stop_reason": response.stop_reason})

            if response.stop_reason == "refusal":
                result.response = "Sorry, I can't help with that request."
                result.cacheable = False
                return result
            if response.stop_reason != "tool_use":
                result.response = _text_of(response.content)
                if response.stop_reason != "end_turn":  # e.g. max_tokens: the answer is cut off
                    result.cacheable = False
                return result

            # Pass the assistant turn back unchanged (thinking + tool_use blocks), then all results in one user turn.
            messages.append({"role": "assistant", "content": response.content})
            tool_results = []
            result.cacheable = False  # answer depends on live tool data
            for call in tool_calls:
                result.tools_used.append(call.name)
                with self.tracer.tool_execution(call.name, call.input) as tool_span:
                    try:
                        output = execute_tool(call.name, call.input)
                        tool_results.append(
                            {"type": "tool_result", "tool_use_id": call.id, "content": json.dumps(output)}
                        )
                    except Exception as exc:  # report the failure to the model instead of crashing the request
                        output = {"error": str(exc)}
                        tool_results.append(
                            {"type": "tool_result", "tool_use_id": call.id, "content": json.dumps(output), "is_error": True}
                        )
                    tool_span.update(output=output)
            messages.append({"role": "user", "content": tool_results})

        result.response = "Sorry, I couldn't finish that request (too many tool calls)."
        result.cacheable = False
        return result
